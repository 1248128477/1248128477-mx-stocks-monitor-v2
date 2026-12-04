"""
妙想选股 - 盘中累计观察池监控脚本（自包含 + 自带授权，可跨机器拷贝）
================================================================
依赖: 仅 httpx（可选 qrcode 用于生成授权二维码）
不依赖任何外部技能目录；首次运行会自动引导扫码授权，之后免授权。

家用电脑部署步骤（极简）:
  1) 把本文件拷到家里电脑任意目录
  2) 装依赖:  pip install httpx qrcode
  3) 运行一次:  python screener_monitor.py --force
       -> 首次会打印/生成授权二维码，手机扫码授权
  4) 再运行一次:  python screener_monitor.py --force   (此时已授权，开始工作)
  5) 建一个同样的定时任务（工作日每2分钟，脚本自动守卫交易时段）

用法:
  python screener_monitor.py            # 仅交易时段执行，命中即累计合并到观察池
  python screener_monitor.py --force    # 忽略交易时段守卫（用于手动建池/测试/首次授权）
"""
import argparse
import asyncio
import csv
import json
import os
import stat
import sys
import uuid
import re
from datetime import datetime, timezone, timedelta
from pathlib import Path

import httpx  # pip install httpx

# WORKSPACE 跟随脚本自身位置，clone 到任何目录/机器都能用
WORKSPACE = Path(__file__).resolve().parent
OUTPUT_DIR = WORKSPACE / "mx_stocks_screener"
TMP_DIR = OUTPUT_DIR / "_tmp"
MASTER_CSV = OUTPUT_DIR / "观察池_累计.csv"

MCP_URL = "https://ai-saas.eastmoney.com/proxy/b/mcp/tool/selectSecurity"
AUTH_BASE = os.environ.get("EM_AUTH_BASE", "https://ai-saas.eastmoney.com").rstrip("/")
CLIENT_ID = "mx-stocks-screener"
API_KEY_PAGE_URL = "https://ai.eastmoney.com/mxClaw"
DEFAULT_EXPIRES_IN = 30 * 24 * 60 * 60

# 自定义异常：用于区分「云端缺密钥」与「key 过期」两类失败，便于上层精准告警
class MissingSecret(RuntimeError):
    """云端运行却拿不到 EM_API_KEY（仓库未配置 Secret）。"""


class KeyExpired(RuntimeError):
    """EM_API_KEY 已失效（HTTP 401 或业务码 401）。"""


# 本地 --no-push 开关：置 True 时 git_sync_after 只 pull、不 commit/push，
# 避免本地与云端（唯一写入方）抢同一份 CSV。
_NO_PUSH = False


# ---------------- 自带授权（无需外部技能） ----------------
def _mx_dir() -> Path:
    return Path.home() / ".mx-skills"


def _key_path() -> Path:
    return _mx_dir() / "em_api_key"


def _pending_path() -> Path:
    return _mx_dir() / "pending_auth.json"


def _has_valid_key() -> bool:
    if (os.environ.get("EM_API_KEY") or "").strip():
        return True
    p = _key_path()
    return p.exists() and bool(p.read_text(encoding="utf-8").strip())


def _load_api_key() -> str:
    v = (os.environ.get("EM_API_KEY") or "").strip()
    if v:
        return v
    p = _key_path()
    if p.exists():
        return p.read_text(encoding="utf-8").strip()
    return ""


def _write_api_key(api_key: str) -> None:
    p = _key_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(api_key.strip() + "\n", encoding="utf-8")
    try:
        os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
    except (OSError, NotImplementedError):
        pass


def _read_pending():
    p = _pending_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        _clear_pending()
        return None
    if not isinstance(data, dict) or not data.get("token"):
        _clear_pending()
        return None
    if int(data.get("expiresAt", 0)) <= int(__import__("time").time()):
        _clear_pending()
        return None
    return data


def _write_pending(token, auth_url, api_key_url, expires_in):
    p = _pending_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "token": token, "authUrl": auth_url, "apiKeyUrl": api_key_url,
        "expiresAt": int(__import__("time").time()) + int(expires_in) - 5,
    }, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(p, stat.S_IRUSR | stat.S_IWUSR)
    except (OSError, NotImplementedError):
        pass


def _clear_pending() -> None:
    p = _pending_path()
    if p.exists():
        try:
            p.unlink()
        except OSError:
            pass


def _api_create():
    r = httpx.post(f"{AUTH_BASE}/api/auth/token/create", json={"clientId": CLIENT_ID}, timeout=30.0)
    r.raise_for_status()
    d = r.json()
    if d.get("code") not in (0, "0", 200, "200", None):
        raise RuntimeError(d.get("message") or d.get("msg") or "create 业务错误")
    data = d.get("data")
    if not data or not data.get("token") or not data.get("authUrl"):
        raise RuntimeError(f"create 未返回 token/authUrl: {data}")
    return data["token"], data["authUrl"], data.get("apiKeyUrl") or API_KEY_PAGE_URL, int(data.get("expiresIn", DEFAULT_EXPIRES_IN))


def _api_result(token):
    r = httpx.post(f"{AUTH_BASE}/api/auth/token/result", json={"token": token}, timeout=30.0)
    r.raise_for_status()
    d = r.json()
    if d.get("code") not in (0, "0", 200, "200", None):
        raise RuntimeError(d.get("message") or d.get("msg") or "result 业务错误")
    data = d.get("data") or {}
    return data.get("state") or "invalid", data.get("apiKey")


def _print_auth(auth_url, api_key_url):
    print("=" * 56)
    print("首次使用需要授权（扫码一次即可，之后免授权）:")
    print(f"  扫码授权链接: {auth_url}")
    print(f"  或手动复制 apikey: {api_key_url}")
    try:
        import qrcode
        qr = qrcode.QRCode(version=1, box_size=10, border=4)
        qr.add_data(auth_url)
        qr.make(fit=True)
        out = Path("auth_qr.png")
        qr.make_image(fill_color="black", back_color="white").save(out)
        print(f"  二维码已生成: {out.resolve()}  (用手机扫码)")
    except Exception:
        print("  (未安装 qrcode，可直接打开上面的链接扫码)")
    print("扫码完成后，重新运行一次本脚本即可开始监控。")
    print("=" * 56)


def ensure_api_key() -> str:
    """返回可用 key；若无则引导授权并退出，下次运行自动落盘。"""
    if _has_valid_key():
        return _load_api_key()
    # 云端（无头）环境拿不到本地 key 文件、也没有 EM_API_KEY 环境变量：
    # 必须显式失败（红色 ✗），绝不能 sys.exit(0) 制造「成功」假象。
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise MissingSecret(
            "云端缺少 EM_API_KEY：请在仓库 Settings → Secrets and variables → Actions "
            "新建 Secret（Name=EM_API_KEY，Value=本地 ~/.mx-skills/em_api_key 的内容，去掉换行）。"
        )
    pending = _read_pending()
    if pending is not None:
        try:
            state, api_key = _api_result(pending["token"])
        except Exception:
            _clear_pending()
            pending = None
        if pending is not None:
            if state == "done" and api_key:
                _write_api_key(api_key)
                _clear_pending()
                return api_key
            if state == "pending":
                _print_auth(pending.get("authUrl") or pending.get("qrUrl"), pending.get("apiKeyUrl") or API_KEY_PAGE_URL)
                sys.exit(0)
            _clear_pending()
    token, auth_url, api_key_url, exp = _api_create()
    _write_pending(token, auth_url, api_key_url, exp)
    _print_auth(auth_url, api_key_url)
    sys.exit(0)


# ---------------- 续期 / 过期告警 ----------------
def _notify_key_expired():
    """key 失效时通知：云端开一个去重 Issue；本地打印醒目提示。"""
    if os.environ.get("GITHUB_ACTIONS") == "true":
        _create_expiry_issue()
    else:
        print("=" * 56)
        print("⚠️  EM_API_KEY 已失效！选股已暂停。")
        print("请在本机运行一次续期（约 30 秒扫码）：")
        print("    python screener_monitor.py --renew")
        print("续期后脚本会自动把新 key 推送到仓库 Secret，云端下个周期自动恢复。")
        print("=" * 56)


def _dedupe_issue_title() -> str:
    return "🔑 EM_API_KEY 已过期 — 请本地运行 --renew 续期"


def _create_expiry_issue():
    """在云端仓库开一个去重的续期提醒 Issue（优先用 gh，回退 REST）。"""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        print("[告警] 无法获取 GITHUB_REPOSITORY，跳过创建续期 Issue")
        return
    title = _dedupe_issue_title()
    body = (
        "东方财富 API key 已失效（HTTP 401），选股已暂停。\n\n"
        "请在本机执行：\n"
        "    python screener_monitor.py --renew\n"
        "扫码授权后，脚本会自动把新 key 推送到仓库 Secret（EM_API_KEY），"
        "云端下个触发周期会自动用上新 key，无需其他操作。"
    )
    try:
        import subprocess
        # Windows 下抑制子进程控制台窗口（gh.exe 弹窗同样烦人）
        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NO_WINDOW
        # 去重：先看是否已有未关闭的同名 Issue
        r = subprocess.run(
            ["gh", "issue", "list", "--repo", repo, "--state", "open",
             "--label", "key-expiry", "--json", "title"],
            capture_output=True, text=True, timeout=30, creationflags=creationflags)
        if r.returncode == 0:
            import json as _j
            for it in _j.loads(r.stdout or "[]"):
                if title in (it.get("title") or ""):
                    print("[告警] 已存在未关闭的续期 Issue，跳过重复创建")
                    return
        r2 = subprocess.run(
            ["gh", "issue", "create", "--repo", repo, "--title", title,
             "--body", body, "--label", "key-expiry"],
            capture_output=True, text=True, timeout=30, creationflags=creationflags)
        if r2.returncode == 0:
            print(f"[告警] 已创建续期 Issue: {r2.stdout.strip()}")
            return
        print(f"[告警] gh issue create 失败: {r2.stderr.strip()[:200]}")
    except Exception as e:
        print(f"[告警] 创建 Issue 异常: {type(e).__name__}: {e}")
    # 回退：REST API（需要 GITHUB_TOKEN，Actions 已注入）
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return
    try:
        headers = {"Authorization": f"Bearer {token}",
                   "Accept": "application/vnd.github+json"}
        rr = httpx.get(
            f"https://api.github.com/repos/{repo}/issues",
            params={"state": "open", "labels": "key-expiry", "per_page": 20},
            headers=headers, timeout=20)
        if rr.status_code == 200:
            for it in rr.json():
                if title in (it.get("title") or ""):
                    print("[告警] 已存在未关闭的续期 Issue，跳过")
                    return
        cr = httpx.post(
            f"https://api.github.com/repos/{repo}/issues", headers=headers,
            json={"title": title, "body": body, "labels": ["key-expiry"]}, timeout=20)
        print(f"[告警] REST 创建 Issue 状态: {cr.status_code}")
    except Exception as e:
        print(f"[告警] REST 创建 Issue 异常: {type(e).__name__}: {e}")


def _push_secret(api_key: str):
    """把新 key 推送到仓库 Secret EM_API_KEY（需本地有 gh 且已登录 / 能推断仓库）。"""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        try:
            import subprocess
            r = subprocess.run(["git", "config", "--get", "remote.origin.url"],
                               cwd=str(WORKSPACE), capture_output=True,
                               text=True, timeout=20)
            url = (r.stdout or "").strip()
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+)", url)
            if m:
                repo = m.group(1)
        except Exception:
            pass
    if not repo:
        print("[续期] 未能确定仓库，请手动在仓库 Settings→Secrets 添加 EM_API_KEY。")
        return
    try:
        import subprocess
        r = subprocess.run(
            ["gh", "secret", "set", "EM_API_KEY", "--repo", repo, "--body", api_key.strip()],
            capture_output=True, text=True, timeout=60)
        if r.returncode == 0:
            print(f"[续期] 已自动推送新 key 到仓库 {repo} 的 Secret EM_API_KEY，"
                  f"云端下个周期自动恢复。")
        else:
            print(f"[续期] 自动推送失败({r.stderr.strip()[:200]})，"
                  f"请手动在仓库 Settings→Secrets 添加 EM_API_KEY。")
    except FileNotFoundError:
        print("[续期] 本机未安装 gh，请手动在仓库 Settings→Secrets 添加 EM_API_KEY"
              f"（值为新 key，去换行）。")
    except Exception as e:
        print(f"[续期] 推送异常: {type(e).__name__}: {e}")


def cmd_renew():
    """本地续期命令：测试当前 key → 失效则打印二维码轮询 → 写入并推送新 key。"""
    print("=== 续期 EM_API_KEY ===")
    cur = _load_api_key()
    if cur:
        try:
            asyncio.run(mcp_call(QUERY, "A股", cur))
            print("[续期] 当前 key 仍有效，无需续期。")
            return
        except KeyExpired:
            print("[续期] 当前 key 已失效，开始续期流程 ...")
        except Exception as e:
            print(f"[续期] 当前 key 测试异常({type(e).__name__})，为稳妥起见仍执行续期 ...")
    # 续期流程：复用 pending（若有未完成授权）或新建 token
    pending = _read_pending()
    if pending is None:
        token, auth_url, api_key_url, exp = _api_create()
        _write_pending(token, auth_url, api_key_url, exp)
    else:
        token = pending["token"]
        auth_url = pending.get("authUrl")
        api_key_url = pending.get("apiKeyUrl") or API_KEY_PAGE_URL
    _print_auth(auth_url, api_key_url)
    # 轮询授权结果（最多等 10 分钟，给人扫码时间）
    import time as _t
    deadline = _t.monotonic() + 600
    new_key = None
    while _t.monotonic() < deadline:
        try:
            state, api_key = _api_result(token)
        except Exception as e:
            print(f"[续期] 查询失败: {e}")
            _t.sleep(5)
            continue
        if state == "done" and api_key:
            new_key = api_key
            break
        print(f"[续期] 等待扫码授权 ... (state={state})")
        _t.sleep(5)
    if not new_key:
        print("[续期] 超时未授权，请扫码后再次运行 --renew。")
        sys.exit(1)
    _write_api_key(new_key)
    _clear_pending()
    print("[续期] 新 key 已写入本地 ~/.mx-skills/em_api_key")
    _push_secret(new_key)


# ---------------- 选股与累计逻辑 ----------------
QUERY = (
    "A股，剔除北交所、科创板、创业板，剔除ST股和退市股，"
    "涨跌幅在2.5%到5%之间，量比大于1.2，换手率在5%到10%之间，"
    "总市值在50亿到200000亿之间，"
    "MACD大于0且动能转强，15分钟MACD大于0且动能转强"
)
# 说明：
#  - 「当前股价高于基准价」不写入本 QUERY，而由代码层在每个检测时点用实时价与基准价
#    动态对比实现（见 _fetch_baseline / _process_one_checkpoint）：上午与下午5分钟档基准
#    为当日开盘价（9:25竞价价），下午15分钟档基准为13:00价。支持多时点分别记录。
#  - 新条件未包含「剔除净利润为负 / 负债率>70%」等基本面过滤，故关闭基本面二次校验，
#    避免与用户口径不一致导致误杀。如需恢复，把 FUNDAMENTAL_GATE_ENABLED 改为 True。
FUNDAMENTAL_GATE_ENABLED = False

# 注：「最新价(元)」「涨跌幅(%)」仅用于首次入选时生成冻结快照（入选价/入选时涨跌幅），
# 本身不写入 CSV 输出列——避免「实时价」与「冻结基准」并存造成混淆（用户只需入选快照）。
_LIVE_ONLY = {"最新价(元)", "涨跌幅(%)"}

MAPPING = [
    ("代码", "代码"),
    ("名称", "名称"),
    ("上市板块", "上市板块"),
    ("最新价(元)", "最新价(元)"),   # 仅内部：首次入选时用于生成 入选价(元)
    ("涨跌幅(%)", "涨跌幅(%)"),       # 仅内部：首次入选时用于生成 入选时涨跌幅(%)
    ("量比", "量比"),
    ("换手率(%)", "换手率(%)"),
    ("总市值", "总市值(元)"),
    ("涨停次数(近20日)", "涨停次数(次)"),
    ("ST股票", "ST股票"),
    ("退市股", "退市股"),
    ("戴帽预期(新规)", "戴帽预期(新规)"),
    # 技术面快照（新选股条件用到；妙想未在结果中返回该列时留空，不影响主流程）
    ("MACD", "MACD"),
    ("15分钟MACD", "15分钟MACD"),
]
T1_COLS = [
    "次日_跟踪状态", "次日_跟踪日期",
    "次日_开盘涨跌幅", "次日_午间涨跌幅", "次日_收盘涨跌幅", "次日_当前涨跌幅",
    "次日_最高涨跌幅", "次日_最低涨跌幅", "次日_形态",
    # 策略口径收益：以「入选价」为买入基准（信号出现时价格），而非昨收
    "策略收益_次日收盘(%)", "策略收益_次日最高(%)", "策略收益_次日最低(%)",
]
# 输出列 = MAPPING 中除「仅内部」字段外的所有列 + 冻结快照 + T1 跟踪
MASTER_COLS = [m[0] for m in MAPPING if m[0] not in _LIVE_ONLY] + [
    "首次入选日期", "首次入选时间", "入选价(元)", "入选时涨跌幅(%)",
    "入选次数", "入选扫描时间点"
] + T1_COLS

# ---------------- 盘中时点对比记录（用户自定义策略） ----------------
# 检测规则（交易日实际时段）：
#   · 上午 09:35–11:30 每 5 分钟：当前价 > 当日开盘价（9:25竞价价，qt字段[5]）
#   · 上午 09:45–11:30 每 15 分钟：当前价 > 当日开盘价
#   · 下午 13:05–15:00 每 5 分钟：当前价 > 当日开盘价
#   · 下午 13:15–15:00 每 15 分钟：当前价 > 13:00 价格（分时接口 1300 点）
# 基准价两种：open=开盘价（全天通用）；p1300=13:00价（仅下午15分钟档）。
# 记录按"代码+日期"聚合为入选池：同一只票一天一行，累计入选次数 + 全部命中时点。
# 每个 (日期, 档位, 时点) 只处理一次（状态文件去重），命中即推飞书（名称+涨幅一行一只）。

def _gen_times(start, end, step):
    """生成 [start, end] 内每 step 分钟的 "HH:MM" 时点列表。"""
    h, m = start
    eh, em = end
    out = []
    cur = h * 60 + m
    stop = eh * 60 + em
    while cur <= stop:
        out.append(f"{cur // 60:02d}:{cur % 60:02d}")
        cur += step
    return out

# 5 分钟档：上午 09:35–11:30 + 下午 13:05–15:00，基准统一为开盘价
CHECKPOINTS_5MIN = _gen_times((9, 35), (11, 30), 5) + _gen_times((13, 5), (15, 0), 5)
# 15 分钟档：上午 09:45–11:30 基准=开盘价；下午 13:15–15:00 基准=13:00价
CHECKPOINTS_15MIN_AM = _gen_times((9, 45), (11, 30), 15)   # 基准 open
CHECKPOINTS_15MIN_PM = _gen_times((13, 15), (15, 0), 15)   # 基准 p1300
CHECKPOINTS_15MIN = CHECKPOINTS_15MIN_AM + CHECKPOINTS_15MIN_PM
# 时点 -> 基准类型 / 档位
CHECKPOINT_META = {}
for _t in CHECKPOINTS_5MIN:
    CHECKPOINT_META[_t] = ("开盘价", "5分钟档")
for _t in CHECKPOINTS_15MIN_AM:
    CHECKPOINT_META[_t] = ("开盘价", "15分钟档")
for _t in CHECKPOINTS_15MIN_PM:
    CHECKPOINT_META[_t] = ("13:00价", "15分钟档")
CHECKPOINTS = sorted(CHECKPOINT_META.keys())
# cron 延迟容忍窗口（分钟）
CHECKPOINT_WINDOW_MIN = 6

RECORD_CSV = OUTPUT_DIR / "盘中对比记录_累计.csv"       # 入选池（代码+日期聚合）
DETAIL_CSV = OUTPUT_DIR / "盘中命中明细_流水.csv"  # 每次命中的流水（含基准价/时点）
RECORD_HTML = OUTPUT_DIR / "盘中对比记录.html"
HTML_15MIN = OUTPUT_DIR / "15分钟入选.html"              # 15分钟档入选专页
DETAIL_15MIN_CSV = OUTPUT_DIR / "15分钟入选_流水.csv"      # 15分钟档命中流水（派生）
CHECKPOINT_STATE = OUTPUT_DIR / "盘中检测时点_状态.csv"  # 已处理时点去重（持久化）

# 记录表列：按"判断为什么强"的重要度排序
# 1 基础识别 → 2 入选统计 → 3 价格对比 → 4 量能 → 5 弹性 → 6 趋势 → 7 估值
RECORD_COLS = [
    # 1 基础识别
    "代码", "名称", "上市板块", "记录日期",
    # 2 入选统计（核心）
    "入选次数", "首次入选时间", "最近入选时间", "入选时点明细",
    # 3 价格对比（策略核心）
    "当前价(元)", "当日涨幅(%)", "对比基准", "基准价(元)", "高于基准(%)",
    # 4 量能（重要度：高——放量是强势的直接证据）
    "量比", "换手率(%)", "成交额(万)",
    # 5 弹性（重要度：中——日内动能/波幅）
    "振幅(%)", "涨速(%)",
    # 6 资金（重要度：高——主力真金白银，解释"为什么强"）
    "主力净流入(万)", "主力净占比(%)",
    # 7 趋势（重要度：中——技术面确认）
    "MACD", "15分钟MACD",
    # 8 题材（重要度：中——是否板块共振）
    "所属行业", "概念题材",
    # 9 估值（重要度：低——背景参考）
    "市盈率TTM", "市净率", "流通市值(亿)", "总市值(亿)",
]
# 命中流水列（每次命中一条，便于追溯每次时点的基准价与价格）
DETAIL_COLS = [
    "记录日期", "触发时间", "检测档位", "对比基准", "基准价(元)",
    "代码", "名称", "当日涨幅(%)", "当前价(元)", "高于基准(%)",
]


def now_shanghai() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Shanghai"))
    except Exception:
        return (datetime.now(timezone.utc) + timedelta(hours=8)).replace(tzinfo=None)


def is_trading_day(d) -> bool:
    """A 股交易日判定：周一~周五 且 非法定节假日。

    不可用 chinese_calendar.is_workday()——它把「周末调休上班日」也算作工作日
    （2026-09-20 周日、2026-10-10 周六均为国庆调休上班日），但交易所周末一律不开市。
    曾因此把 2026-09-18(周五) 入选股的 T+1 误算成 09-20(周日)：当天既无行情、云端 cron
    也不运行，6 只个股的次日跟踪被判「已过期」，涨跌幅字段永久留空。"""
    if d.weekday() >= 5:            # 周末（含调休上班日）一律不是交易日
        return False
    try:
        import chinese_calendar as cn
        return not cn.is_holiday(d)
    except Exception:
        # 日历库未安装 / 该年份超出库数据范围 → 退化为「周一~周五」
        return True


def in_trading_hours(dt: datetime) -> bool:
    # 先判交易日：周末（含调休上班日）与法定节假日均不开市
    if not is_trading_day(dt.date()):
        return False
    t = dt.time()
    morning = datetime.strptime("09:30", "%H:%M").time() <= t <= datetime.strptime("11:30", "%H:%M").time()
    afternoon = datetime.strptime("13:00", "%H:%M").time() <= t <= datetime.strptime("15:00", "%H:%M").time()
    return morning or afternoon


async def mcp_call(query: str, select_type: str, api_key: str) -> dict:
    meta = {
        "query": query,
        "selectType": select_type,
        "toolContext": {
            "callId": f"call_{uuid.uuid4().hex[:8]}",
            "userInfo": {"userId": f"user_{uuid.uuid4().hex[:8]}"},
        },
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        r = await client.post(
            MCP_URL, json=meta,
            headers={
                "Content-Type": "application/json",
                "em_api_key": api_key,
                "x-open-id-vendor": "tencent",
                "x-open-id-app": "workbuddy",
            },
        )
        if r.status_code == 401:
            raise KeyExpired("EM_API_KEY 失效 (HTTP 401)，需重新授权")
        try:
            payload = r.json()
        except Exception as e:
            raise RuntimeError(f"响应 JSON 解析失败: {e}") from e
        if isinstance(payload, dict):
            code = payload.get("code")
            status = payload.get("status")
            if code in (401, "401") or status in (401, "401"):
                raise KeyExpired("EM_API_KEY 失效 (业务码 401)，需重新授权")
            data = payload.get("data") or {}
            if isinstance(data, dict) and data:
                return data
        raise RuntimeError("MCP 返回为空或非预期结构")


def parse_rows(data: dict):
    result_node = (data.get("allResults") or {}).get("result") or {}
    data_list = result_node.get("dataList") or []
    columns = result_node.get("columns") or []
    if not data_list:
        return []
    col_map, order = {}, []
    for c in columns:
        if not isinstance(c, dict):
            continue
        en = c.get("field") or c.get("name") or c.get("key")
        cn = c.get("displayName") or c.get("title") or c.get("label") or en
        if c.get("dateMsg"):
            cn = f"{cn} {c['dateMsg']}"
        if en is not None and cn is not None:
            col_map[str(en)] = str(cn)
            order.append(str(en))
    rows = []
    for row in data_list:
        if not isinstance(row, dict):
            continue
        cn_row = {}
        for en in order:
            if en in row:
                v = row[en]
                cn_row[col_map[en]] = "" if v is None else (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v))
        rows.append(cn_row)
    return rows


def find_col(headers, key):
    for h in headers:
        if h == key or h.startswith(key):
            return h
    return None


def run_screener() -> list:
    api_key = ensure_api_key()
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    data = asyncio.run(mcp_call(QUERY, "A股", api_key))
    rows = parse_rows(data)
    if not rows:
        return []
    headers = list(rows[0].keys())
    src_cols = {m[1]: find_col(headers, m[1]) for m in MAPPING}
    out = []
    for r in rows:
        code = (r.get(src_cols["代码"]) or "").strip()
        if not code:
            continue
        m = {}
        for mcol, key in MAPPING:
            col = src_cols[key]
            m[mcol] = (r.get(col) or "").strip() if col else ""
        out.append(m)
    return out


# ---------------- 基本面二次校验（排雷，不依赖妙想"自觉"） ----------------
# 妙想 QUERY 里写了"剔除亏损/高负债"，但 AI 接口未必严格执行、且结果不可审计。
# 这里在代码层对候选做硬校验：TTM 归母净利润 < 0 或 资产负债率 > 70% 直接拦截。
# 数据源：东财 F10 主财务指标（datacenter.eastmoney.com，无鉴权、字段稳定）。
# 口径：净利润用 TTM（拉 5 期滚动计算；算不出时降级最新一期累计）；
#       负债率用最新报告期（ZCFZL 字段，直接给 %）。
# 失败策略：接口异常 → 放行（best-effort，避免误杀，保持监控连续性），打日志。

_FUND_MAX_DEBT_RATIO = 70.0      # 资产负债率阈值 %
_FUND_CACHE = {}                 # code -> (日期, ttm净利, 负债率, 报告期)


def _secid(code: str) -> str:
    """6 开头→SH，其余→SZ（本项目 QUERY 已剔除科创板/创业板/北交所）。"""
    code = (code or "").strip()
    return f"{code}.SH" if code.startswith("6") else f"{code}.SZ"


def _fetch_fundamental(code: str):
    """拉取最新 5 期财务，返回 (ttm_netprofit, debt_ratio, report_date)；失败返回 None。"""
    # 缓存日界统一用北京时间（与全局口径一致），避免 UTC runner 上日界错位 8 小时
    today = now_shanghai().strftime("%Y-%m-%d")
    cached = _FUND_CACHE.get(code)
    if cached and cached[0] == today:
        return cached[1], cached[2], cached[3]
    secid = _secid(code)
    url = ("https://datacenter.eastmoney.com/securities/api/data/v1/get"
           "?reportName=RPT_F10_FINANCE_MAINFINADATA"
           "&columns=SECUCODE,REPORT_DATE,PARENTNETPROFIT,ZCFZL"
           f"&filter=(SECUCODE%3D%22{secid}%22)"
           "&pageNumber=1&pageSize=5&sortTypes=-1&sortColumns=REPORT_DATE")
    try:
        r = httpx.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
        rows = ((r.json().get("result") or {}).get("data")) or []
    except Exception as e:
        print(f"[基本面] {code} 数据获取失败({type(e).__name__})，放行")
        return None
    if not rows:
        print(f"[基本面] {code} 无财务数据，放行")
        return None

    # 解析各期 (year, month, 净利, 负债率)
    periods = []
    for row in rows:
        rd = (row.get("REPORT_DATE") or "")[:10]
        try:
            year, month = int(rd[:4]), int(rd[5:7])
        except (ValueError, TypeError):
            continue
        np_ = row.get("PARENTNETPROFIT")
        debt = row.get("ZCFZL")
        if np_ is None:
            continue
        periods.append((year, month, float(np_), float(debt) if debt is not None else None))

    if not periods:
        print(f"[基本面] {code} 财务数据不可解析，放行")
        return None
    periods.sort(key=lambda x: (x[0], x[1]))  # 时间升序

    p0 = periods[-1]                     # 最新一期
    y0, m0, np0, debt0 = p0
    # TTM：最新期累计 + 最近年报 - 去年同期累计；若最新期即年报或期数不足 → 降级最新一期
    ttm = np0
    if m0 != 12:
        annual = next((p for p in reversed(periods)
                       if p[1] == 12 and (p[0], p[1]) < (y0, m0)), None)
        same_last = next((p for p in periods if p[1] == m0 and p[0] < y0), None)
        if annual and same_last:
            ttm = np0 + annual[2] - same_last[2]
    _FUND_CACHE[code] = (today, ttm, debt0, f"{y0}-{m0:02d}")
    return ttm, debt0, f"{y0}-{m0:02d}"


def _fundamental_gate(rows):
    """对候选 rows（list[dict]，含"代码"列）做基本面硬校验，返回过滤后的列表。"""
    if not rows:
        return rows
    kept, blocked = [], []
    for m in rows:
        code = (m.get("代码") or "").strip()
        if not code:
            kept.append(m)
            continue
        fd = _fetch_fundamental(code)
        if fd is None:
            kept.append(m)  # 数据拿不到 → 放行
            continue
        ttm, debt, rep = fd
        reasons = []
        if ttm is not None and ttm < 0:
            reasons.append(f"TTM净利润 {ttm/1e4:.0f} 万")
        if debt is not None and debt > _FUND_MAX_DEBT_RATIO:
            reasons.append(f"负债率 {debt:.1f}%")
        if reasons:
            blocked.append((code, m.get("名称"), "; ".join(reasons), rep))
            print(f"[基本面][拦截] {code} {m.get('名称')}（{rep}）：{'；'.join(reasons)}")
        else:
            kept.append(m)
    if blocked:
        print(f"[基本面] 拦截 {len(blocked)} 只: {[b[0] for b in blocked]} | 放行 {len(kept)} 只")
    return kept


def load_master() -> dict:
    pool = {}
    if MASTER_CSV.exists():
        # 注意：CSV 可能带 UTF-8 BOM（Excel 另存为会加 ef bb bf），
        # 必须用 utf-8-sig 打开，否则首列名变成 '\ufeff代码' 导致所有行被跳过、观察池被清空。
        with MASTER_CSV.open(encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                code = (r.get("代码") or "").strip()
                if not code:
                    continue
                # 防御：跳过历史遗留的日期分隔标记行（#===== 2026-08-05 =====）。
                # 当前 CSV 已不再写此类行（会破坏列一致性、导致 GitHub 表格视图消失），
                # 此处仅兼容旧文件，新数据不会触发。
                if code.startswith("#"):
                    continue
                # 防 git 冲突标记固化：pull/merge 冲突残留的 <<<<<<< HEAD / ======= / >>>>>>> 行
                # 会被 DictReader 解析成"代码"字段，若不拦截会被 _write_pool 原样写回并 commit 入库。
                if code.startswith(("<<<<<<<", "=======", ">>>>>>>")):
                    print(f"[严重] 检测到 git 冲突标记行，已跳过（{code[:30]}...）。"
                          f"工作区可能残留未解决的合并冲突，请检查。")
                    continue
                # 复合键 = 代码 + 首次入选日期：同一只票跨日期重新入选时各自成行（按批次独立跟踪 T+1）。
                fd = (r.get("首次入选日期") or "").strip()
                pool[f"{code}|{fd}" if fd else code] = r
    return pool


def _git(args):
    """best-effort git 调用，失败仅提示，不中断监控。"""
    try:
        import subprocess
        # Windows 下抑制子进程控制台窗口（避免每 3 分钟弹一次 git.exe 黑窗）
        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NO_WINDOW
        r = subprocess.run(["git"] + args, cwd=str(WORKSPACE),
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60,
                           creationflags=creationflags)
        if r.returncode != 0:
            msg = (r.stderr or r.stdout).strip().replace("\n", " ")
            print(f"[git] 跳过: {' '.join(args)} -> {msg[:160]}")
        return r.returncode == 0
    except Exception as e:
        print(f"[git] 跳过: {type(e).__name__}: {e}")
        return False


def _git_out(args):
    """执行 git 命令并返回 (ok, stdout)。用于需要读取输出的场景（如 git show 取远端 CSV）。"""
    try:
        import subprocess
        creationflags = 0
        if os.name == "nt":
            creationflags = subprocess.CREATE_NO_WINDOW
        r = subprocess.run(["git"] + args, cwd=str(WORKSPACE),
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=60,
                           creationflags=creationflags)
        return r.returncode == 0, (r.stdout or "")
    except Exception:
        return False, ""


def _remote_covers_local():
    """fetch 远端后比较：远端最新 CSV 与本地是否完全一致。

    解决「同分钟双写」：本地任务与云端 Actions 恰好同分钟各自提交一份相同数据，
    导致 push 被拒 → pull --rebase 撞 CSV 冲突 → rebase 卡死、后续多轮 git pull 失败。
    若远端 CSV 与本地【逐字节一致】，说明本轮是重复写入 → 放弃本地提交、直接对齐远端。

    ⚠️ 必须比较完整内容而非仅批次集合：交易时段 T+1 盘中数据（次日_当前涨跌幅等）
    随时在变，若只比较「代码+首次入选日期」集合，T+1 更新会被误判为重复双写而
    被 git reset --hard 丢弃 → 远端/网站永远停在旧数据。内容一致才算重复。
    返回 True 表示「应放弃本地提交」。
    """
    if not _git(["fetch", "origin"]):
        return False  # fetch 失败（网络？）→ 保守走原逻辑
    # 逐个比较所有数据文件；任一个本地与远端不一致，就说明本地有独有增量，不能放弃提交。
    # 尤其盘中记录/去重状态文件：它们变化而 CSV 不变时，绝不能被误判为重复双写而 reset 丢失。
    for p in [MASTER_CSV, RECORD_CSV, DETAIL_CSV, CHECKPOINT_STATE]:
        rel = p.relative_to(WORKSPACE).as_posix()
        if not p.exists():
            continue
        ok, text = _git_out(["show", f"origin/main:{rel}"])
        if not ok:
            # 远端没有该文件（新文件）→ 本地是新增，不能放弃
            return False
        try:
            remote_text = text.lstrip("\ufeff").strip()
            local_text = p.read_text(encoding="utf-8-sig").lstrip("\ufeff").strip()
        except Exception:
            return False
        if local_text and local_text != remote_text:
            return False  # 该文件有独有变化 → 保留本地提交
    return True


def git_sync_before() -> bool:
    """拉取远端最新观察池。失败返回 False——调用方必须跳过本轮（不扫描、不写盘），
    否则会基于旧数据扫描，且 pull 冲突残留的标记可能被 load_master 读入并固化。
    用 pull --rebase（而非 merge）与 git_sync_after 保持同一套冲突处理语义。"""
    return _git(["pull", "--rebase", "--no-edit"])


def _has_data_changes():
    """CSV 相对 HEAD 是否有实际内容变化（内容比较，文件时间戳不算）。

    修复「收盘后空转刷屏」：render_html 每次运行都会写入当前时间戳，
    导致 HTML 永远变化、每 3 分钟 commit/push 一次。只有 CSV 数据真正
    变化（新增/更新/T+1 字段变更）才值得渲染与提交。
    """
    # 纳入所有"数据"文件（含盘中对比记录与其去重状态），任一有变化都需提交。
    # 注意：untracked 的新文件 git diff 看不到，这里对不存在于 HEAD 的文件用 exists 判断。
    data_files = [MASTER_CSV, RECORD_CSV, DETAIL_CSV, CHECKPOINT_STATE]
    for p in data_files:
        if not p.exists():
            continue
        rel = p.relative_to(WORKSPACE).as_posix()
        ok, _ = _git_out(["cat-file", "-e", f"HEAD:{rel}"])
        tracked = ok  # HEAD 里存在该文件
        if not tracked:
            return True  # 新文件 → 视为有变化
        if not _git(["diff", "--quiet", "HEAD", "--", str(p)]):
            return True  # 内容有变化
    return False


def git_sync_after():
    """推送本次增量到远端。push 失败 → pull --rebase → 重推一次；仍失败则 abort rebase 并留本地。"""
    if _NO_PUSH:
        # 本地镜像模式：绝不 commit/push，避免与云端（唯一写入方）抢同一份 CSV
        print("[git] --no-push：跳过 commit/push，仅保留本地镜像（数据以云端为准）")
        return True
    if not _has_data_changes():
        # CSV 无实际变化（收盘后 T+1 已全部跟踪完、无新入选）→ 不提交不推送
        print("[git] 观察池数据无变化，跳过 commit/push（仅 HTML 时间戳更新不构成提交理由）")
        return True
    if _remote_covers_local():
        # 同分钟双写：云端已在同一分钟推送了相同批次集合（本地无独有数据）→
        # 放弃本地提交、直接对齐远端，从根上避免 push 被拒 → rebase 冲突卡死。
        print("[git] 远端已包含本地全部批次（同分钟双写），放弃本地提交，对齐远端")
        _git(["reset", "--hard", "origin/main"])
        return True
    _git(["add", str(MASTER_CSV)])
    if MASTER_HTML.exists():
        _git(["add", str(MASTER_HTML)])
    # 盘中对比记录：数据 + 去重状态 + 记录页
    for p in (RECORD_CSV, DETAIL_CSV, CHECKPOINT_STATE, RECORD_HTML, HTML_15MIN,
              DETAIL_15MIN_CSV, OUTPUT_DIR / "次日追踪.html"):
        if p.exists():
            _git(["add", str(p)])
    if not _git(["commit", "-m", f"local: 更新观察池/盘中记录 {now_shanghai():%Y-%m-%d %H:%M}"]):
        # nothing to commit 也算成功
        return True
    if _git(["push"]):
        return True
    # push 被拒：远端有新的 commit（如云端同期推送）。先 pull --rebase 解冲突，再重推
    print("[git] push 被拒，尝试 pull --rebase 合并远端增量后重推 ...")
    if _git(["pull", "--rebase", "--no-edit"]) and _git(["push"]):
        print("[git] push-rebase-push 成功：本地增量已叠加到远端最新状态之上")
        return True
    # rebase 仍冲突 / push 仍失败：abort rebase 保住本地工作区，留待下次运行重试
    print("[git] rebase+push 持续失败，abort rebase 保住本地增量（本次未推送，不会丢数据）")
    _git(["rebase", "--abort"])
    return False


def _merge_rows(pool, rows, now):
    """把本次命中合并进 pool（in-memory），返回 (added, updated) 代码列表。
    语义：同一只票「同一日」多次命中 → 合并到当日行（刷新行情 + 计数 + 追加时间点）；
    跨日期再次命中（如 8.5 入选后 8.7 又入选）→ 按「代码+入选日期」新开一行，各自独立跟踪 T+1。
    历史行（之前日期的批次）保持冻结，仅由 track_followups 更新其 T+1 表现字段。"""
    ts = now.strftime("%Y-%m-%d %H:%M")
    date = now.strftime("%Y-%m-%d")
    time = now.strftime("%H:%M")
    added, updated = [], []
    for m in rows:
        code = m["代码"]
        today_key = f"{code}|{date}"
        if today_key not in pool:
            # 今天首次命中（含跨日期重新入选）：新开一行，冻结今日入选快照
            snap_price, snap_pct = _snapshot_for_new(m)
            new = dict(m)
            new.update({
                "首次入选日期": date, "首次入选时间": time,
                # 冻结本批次入选快照：以腾讯实时价（信号出现时）为基准，本行后续命中不再覆盖；
                # 腾讯不可达时回退妙想最新价（见 _snapshot_for_new）。
                # 注意：仅「入选价/入选时涨跌幅/首次入选日期+时间」冻结，
                # 其余行情字段（量比/换手率/总市值等）当日重复命中会刷新。
                "入选价(元)": snap_price, "入选时涨跌幅(%)": snap_pct,
                "入选次数": "1", "入选扫描时间点": ts,
            })
            pool[today_key] = new
            added.append(code)
        else:
            # 今日已命中过：仅刷新当日行的行情快照字段（MAPPING 列出的量比/换手率等），
            # 不触碰本行冻结的入选时间、入选价；历史日期行（旧批次）不更新。
            ex = pool[today_key]
            ex.update(m)
            ex["入选次数"] = str(int(ex.get("入选次数", "0") or 0) + 1)
            pts = [p for p in (ex.get("入选扫描时间点") or "").split(";") if p]
            pts.append(ts)
            ex["入选扫描时间点"] = ";".join(pts)
            updated.append(code)
    return added, updated


def _write_pool(pool):
    # 防御性写盘：内存池为空但磁盘已有数据 → 拒绝清空，避免 BOM/解析失败把观察池抹掉
    if not pool:
        existing_rows = 0
        if MASTER_CSV.exists():
            try:
                with MASTER_CSV.open(encoding="utf-8-sig") as _f:
                    # 跳过空行/标记行（日期分隔），只统计真实数据行
                    existing_rows = sum(1 for _r in csv.DictReader(_f)
                                        if (_r.get("代码") or "").strip()
                                        and not (_r.get("代码") or "").lstrip().startswith("#"))
            except Exception:
                existing_rows = 0
        if existing_rows > 0:
            print(f"[严重][拒绝写盘] 内存观察池为空，但磁盘 {MASTER_CSV.name} 现有 {existing_rows} 只。"
                  f"疑似 CSV 解析失败(BOM/编码)，已跳过写盘以防数据清空。请检查文件后重试。")
            return
    # 防冲突标记固化（双保险，与 load_master 的过滤配合）：pool 中任何"代码"字段
    # 以 git 冲突标记开头 → 判定为脏数据，拒绝写盘，防止把 <<<<<<< HEAD 等行 commit 入库。
    for _r in pool.values():
        _c = (_r.get("代码") or "").strip()
        if _c.startswith(("<<<<<<<", "=======", ">>>>>>>")):
            print(f"[严重][拒绝写盘] 观察池含 git 冲突标记行（{_c[:30]}...），"
                  f"疑似脏数据，已跳过写盘。请先 git reset/解决冲突后重试。")
            return
    MASTER_CSV.parent.mkdir(parents=True, exist_ok=True)
    with MASTER_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=MASTER_COLS, extrasaction="ignore")
        w.writeheader()
        # 按「首次入选日期 + 首次入选时间」排序：不同日期批次按日期分组，
        # 同日内按首次入选时间（早的在前）；时间相同再按代码保证稳定顺序。
        # 注意：CSV 内不再写分隔行——任何非 28 列的行都会让 GitHub 拒绝按表格渲染
        # （Table tab 消失、退化成纯文本）。日期分组改由同目录的 .md 副本按天呈现。
        for r in sorted(pool.values(),
                        key=lambda x: (x.get("首次入选日期") or "",
                                       x.get("首次入选时间") or "",
                                       x.get("代码") or "")):
            w.writerow(r)


# ---------------- Markdown 副本（GitHub 网页友好） ----------------
# CSV 在 GitHub 上只要行数不一致就会退化成纯文本（Table tab 消失）。
# 为兼顾「Excel 打开 CSV 按列对齐」与「GitHub 网页按天分组 + 列对齐」，
# 额外生成一份 .md：按「首次入选日期」分组，每天一个二级标题 + 表格，
# 列对齐由 Markdown 渲染保证，与 CSV 列数无关。
MASTER_HTML = OUTPUT_DIR / "观察池_累计.html"

# HTML 表格的列：与 CSV 完全一致（全部保留）。
# 日期分组用「单独整行」呈现（跨列 + 加粗 + 浅色底），
# 列本身与 CSV 相同，GitHub 网页点开即渲染，与 csv 内容一一对应。
HTML_COLS = MASTER_COLS


def _esc(v):
    """HTML 转义 + 超长单元格截断，防注入/防表格爆炸。"""
    import html as _html
    # 注意：不能用 `v or ""`，否则 float 0.0 会被当作 falsy 吞成空字符串。
    s = str(v) if v is not None else ""
    s = _html.escape(s)
    if len(s) > 60:
        s = s[:60] + "…"
    return s


def _quote_link(code, name):
    """按代码前缀判断交易所，生成东方财富个股行情页链接。

    规则：6/9 开头 → 沪市(sh)；0/2/3 开头 → 深市(sz)。返回 (href, text)；
    无法判断（空/异常代码）时返回 (None, 原样文本)，由调用方降级为纯文本。
    """
    code = (code or "").strip()
    name = (name or "").strip()
    if not code or not code.isdigit():
        return None, name
    if code[0] in ("6", "9"):
        pre = "sh"
    elif code[0] in ("0", "2", "3"):
        pre = "sz"
    else:
        return None, name
    return f"https://quote.eastmoney.com/{pre}{code}.html", (name or code)


def _nav_html(active):
    """全站统一导航：每个页面都能跳到对应页面（active 为当前页高亮）。"""
    items = [
        ("home", "观察池_累计.html", "📋 总记录"),
        ("record", "盘中对比记录.html", "🏆 入选池"),
        ("15min", "15分钟入选.html", "⏱ 15分钟"),
        ("t1", "次日追踪.html", "📅 次日追踪"),
    ]
    parts = []
    for key, href, label in items:
        parts.append(f'<a href="{href}"' + (' class="on"' if key == active else '')
                     + f'>{label}</a>')
    parts.append('<a class="alt" href="盘中命中明细_流水.csv">📄 命中流水</a>')
    return "".join(parts)


# 标的链接按访问设备跳对应端：手机→东方财富统一移动行情页，电脑→东方财富PC行情页。
# 页面里原有的 href 保持 PC 链接作为兜底，本脚本在浏览器打开时按 UA 自动改写。
SMART_LINK_JS = r"""
<script>
(function () {
  var mobile = /Android|iPhone|iPad|iPod|Mobile|Windows Phone|BlackBerry/i.test(navigator.userAgent || '');
  document.querySelectorAll('a[href*="eastmoney.com"]').forEach(function (a) {
    var m = (a.getAttribute('href') || '').match(/quote\.eastmoney\.com\/(sh|sz)(\d{6})\.html/);
    if (!m) return;
    var code = m[1] + m[2];
    a.href = mobile
      ? 'https://quote.eastmoney.com/unify/r/' + (m[1] === 'sh' ? '1' : '0') + '.' + m[2]
      : 'https://quote.eastmoney.com/' + code + '.html';
    a.title = mobile ? '东方财富手机行情' : '东方财富电脑行情';
  });
})();
</script>
"""


def render_html(pool):
    """把内存池渲染成按日期分组的自包含 HTML 表格，写盘到 MASTER_HTML。

    GitHub 网页对 .html 文件会完整渲染（含内联 CSS），不受 markdown 表格
    的「列头竖排」限制，也不像 .xlsx 那样完全无法预览。
    日期分组用单独整行：跨全列 + 加粗 + 浅色背景，一眼分清哪天是哪天。
    """
    if not pool:
        return
    rows = sorted(pool.values(),
                  key=lambda x: (x.get("首次入选日期") or "",
                                 x.get("首次入选时间") or "",
                                 x.get("代码") or ""))
    # 全量展示所有交易日，用翻页浏览（不再截断为最近 6 天）
    if not rows:
        return
    MASTER_HTML.parent.mkdir(parents=True, exist_ok=True)
    n = len(HTML_COLS)
    _disp = lambda c: "ST标志" if c == "ST股票" else c
    header_cells = "".join(f"<th>{_esc(_disp(c))}</th>" for c in HTML_COLS)

    body_rows = []
    prev_date = None
    for r in rows:
        d = (r.get("首次入选日期") or "").strip() or "未知日期"
        if d != prev_date:
            body_rows.append(
                f'<tr class="date-row"><td colspan="{n}">📅 {_esc(d)}</td></tr>'
            )
            body_rows.append(f"<tr class=\"head-row\">{header_cells}</tr>")
            prev_date = d
        cells = []
        for c in HTML_COLS:
            # 注意：不能用 `r.get(c) or ""`，否则 float 0.0（如最低价=昨收时
            # 涨跌幅=0.0）会被当作 falsy 吞成空字符串，HTML 显示为空。
            _v = r.get(c)
            raw = "" if _v is None else str(_v)
            if c == "名称":
                href, text = _quote_link(r.get("代码"), raw)
                cells.append(
                    f'<td><a href="{href}" target="_blank" rel="noopener">{_esc(text)}</a></td>'
                    if href else f"<td>{_esc(text)}</td>"
                )
            else:
                cells.append(f"<td>{_esc(raw)}</td>")
        body_rows.append(f'<tr class="data-row" data-date="{_esc(d)}">{"".join(cells)}</tr>')

    # 日期回看按钮（与其他页面同款）
    _all_dates = sorted({(r.get("首次入选日期") or "").strip() or "未知日期" for r in rows}, reverse=True)
    date_btns = '<button class="dbtn active" data-d="all">全部</button>' + "".join(
        f'<button class="dbtn" data-d="{_esc(d)}">{_esc(d)}</button>' for d in _all_dates)

    # 点击行选中/取消选中的交互脚本（普通字符串，避免 f-string 转义大括号）
    _row_select_js = """
<script>
document.querySelector('.wrap table').addEventListener('click', function (e) {
  var tr = e.target.closest('tr');
  if (!tr || tr.classList.contains('date-row') || tr.classList.contains('head-row')) return;
  var was = tr.classList.contains('selected');
  document.querySelectorAll('tr.selected').forEach(function (r) {
    r.classList.remove('selected');
  });
  if (!was) tr.classList.add('selected');
});
</script>"""

    # 首页翻页脚本（与其他页同一套视觉与交互，含日期分组行联动）
    _pager_js = """
<script>
var q=document.getElementById('q'), tbl=document.getElementById('tbl');
var activeDate='all', curPage=1, PAGE_SIZE=12;
function renderPager(total){
  var box=document.getElementById('pager');
  if(total<=1){box.innerHTML='';return;}
  var h='<button class="pbtn" onclick="goPage(curPage-1)"'+(curPage<=1?' disabled':'')+'>‹ 上一页</button>';
  h+='<span class="pinfo">第 '+curPage+' / '+total+' 页</span>';
  h+='<button class="pbtn" onclick="goPage(curPage+1)"'+(curPage>=total?' disabled':'')+'>下一页 ›</button>';
  box.innerHTML=h;
}
function goPage(p){curPage=p;applyFilter();window.scrollTo(0,document.querySelector('.wrap').offsetTop-70);}
function applyFilter(){
  var v=q.value.trim().toLowerCase();
  var all=Array.prototype.slice.call(tbl.querySelectorAll('tbody tr'));
  all.forEach(function(tr){tr.style.display='none';});
  var shown=[];
  all.forEach(function(tr){
    if(!tr.classList.contains('data-row')) return;
    var okDate=activeDate==='all'||tr.getAttribute('data-date')===activeDate;
    var okText=!v||tr.textContent.toLowerCase().indexOf(v)>-1;
    if(okDate&&okText) shown.push(tr);
  });
  var total=Math.max(1,Math.ceil(shown.length/PAGE_SIZE));
  if(curPage>total)curPage=total; if(curPage<1)curPage=1;
  var slice=shown.slice((curPage-1)*PAGE_SIZE,curPage*PAGE_SIZE);
  slice.forEach(function(tr){tr.style.display='';});
  slice.forEach(function(tr){
    var k=all.indexOf(tr);
    for(var j=k;j>=0;j--){
      var c=all[j];
      if(c.classList.contains('date-row')||c.classList.contains('head-row')){
        if(c.style.display==='none') c.style.display='';
        if(c.classList.contains('date-row')) break;
      }
    }
  });
  renderPager(total);
}
q.addEventListener('input',function(){curPage=1;applyFilter();});
document.querySelectorAll('.dbtn').forEach(function(b){
  b.addEventListener('click',function(){
    document.querySelectorAll('.dbtn').forEach(function(x){x.classList.remove('active');});
    b.classList.add('active'); activeDate=b.getAttribute('data-d'); curPage=1; applyFilter();
  });
});
applyFilter();
</script>"""

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>盘中累计观察池</title>
<style>
:root {{ --red:#d1242f; --green:#1a7f37; --ink:#1f2328; --sub:#656d76;
         --line:#d8dee4; --card:#fff; --accent:#0969da; }}
* {{ box-sizing:border-box; }}
body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;
       margin:0; color:var(--ink); background:linear-gradient(180deg,#f0f4f9 0,#f6f8fa 220px); }}
.header {{ padding:22px 20px 6px; max-width:1600px; margin:0 auto; }}
.header h1 {{ font-size:23px; margin:0 0 6px; letter-spacing:.3px; }}
.header .rule {{ color:var(--sub); font-size:12.5px; line-height:1.7; }}
.nav {{ position:fixed; top:16px; right:18px; z-index:20; display:flex; gap:8px; flex-wrap:wrap; justify-content:flex-end; }}
.nav a {{ background:#fff; color:var(--accent); border:1px solid var(--accent);
          text-decoration:none; padding:8px 12px; border-radius:8px; font-size:12.5px;
          font-weight:600; box-shadow:0 1px 4px rgba(0,0,0,.08); }}
.nav a.on {{ background:var(--accent); color:#fff; }}
.nav a.alt {{ color:var(--red); border-color:var(--red); }}
.toolbar {{ max-width:1600px; margin:0 auto 10px; padding:0 20px; display:flex; gap:10px; flex-wrap:wrap; align-items:center; }}
.toolbar input {{ flex:1; min-width:200px; padding:9px 12px; border:1px solid var(--line);
                  border-radius:8px; font-size:13px; }}
.dates {{ max-width:1600px; margin:0 auto 10px; padding:0 20px; display:flex; gap:6px; flex-wrap:wrap; align-items:center; }}
.dates .lbl {{ color:var(--sub); font-size:12.5px; margin-right:4px; }}
.dbtn {{ background:#fff; border:1px solid var(--line); color:#424a53; padding:5px 11px;
         border-radius:16px; font-size:12px; cursor:pointer; }}
.dbtn:hover {{ border-color:var(--accent); color:var(--accent); }}
.dbtn.active {{ background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }}
.wrap {{ max-width:1600px; margin:0 auto; padding:0 20px 30px; overflow-x:auto; }}
table {{ border-collapse:separate; border-spacing:0; white-space:nowrap; font-size:12.5px;
         background:var(--card); border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
th,td {{ border-bottom:1px solid var(--line); border-right:1px solid #eef1f4; padding:7px 10px; text-align:left; }}
th {{ font-weight:600; background:#f6f8fa; }}
.date-row td {{ background:#fff8e6; font-weight:700; font-size:14px; color:#9a6700; }}
tbody tr.data-row:nth-child(even) {{ background:#fafbfc; }}
tbody tr.data-row:hover td {{ background:#d0e7ff; }}
tr.data-row {{ cursor:pointer; }}
tr.selected td {{ background:#0969da; color:#fff; font-weight:600; }}
tr.selected td a {{ color:#fff; }}
td a {{ color:var(--accent); text-decoration:none; font-weight:600; }}
td a:hover {{ text-decoration:underline; }}
.pager {{ display:flex; gap:10px; justify-content:center; align-items:center; padding:14px 20px 0; flex-wrap:wrap; }}
.pbtn {{ background:#fff; border:1px solid var(--line); border-radius:8px; padding:7px 14px; font-size:13px; cursor:pointer; color:var(--accent); }}
.pbtn:disabled {{ opacity:.45; cursor:default; }}
.pinfo {{ font-size:13px; color:var(--sub); }}
.foot {{ max-width:1600px; margin:0 auto; padding:0 20px 30px; color:var(--sub); font-size:12px; line-height:1.8; }}
.foot a {{ color:var(--accent); text-decoration:none; }}
@media(max-width:640px){{ .header h1{{font-size:19px;}} .nav{{position:static;justify-content:flex-start;padding:10px 16px 0;}} }}
</style>
</head>
<body>
<div class="nav">{_nav_html("home")}</div>
<div class="header">
  <h1>📋 总记录 · 盘中累计观察池</h1>
  <div class="rule">自动生成，最新更新 {now_shanghai():%Y-%m-%d %H:%M} · 全部交易日均可搜索 / 回看 / 翻页，
  完整历史见 <a href="观察池_累计.csv">观察池_累计.csv</a>（Excel 打开按列对齐）或入选池页。</div>
</div>
<div class="toolbar"><input id="q" placeholder="🔍 搜索代码 / 名称…"></div>
<div class="dates"><span class="lbl">日期回看：</span>{date_btns}</div>
<div class="wrap"><table id="tbl">
{chr(10).join(body_rows)}
</table></div>
<div class="pager" id="pager"></div>
<div class="foot">数据由 GitHub Actions 自动生成 ·
<a href="盘中对比记录.html">入选池</a> · <a href="15分钟入选.html">15分钟入选</a> ·
<a href="次日追踪.html">次日追踪</a> · <a href="盘中命中明细_流水.csv">命中流水</a></div>
{_row_select_js}
{_pager_js}
{SMART_LINK_JS}
</body>
</html>
"""
    MASTER_HTML.write_text(html, encoding="utf-8")



def _scan_once(pool, force):
    """单次扫描：选股 → 合并观察池 → 命中检测时点时做盘中对比记录+飞书推送。
    返回是否有命中。"""
    now = now_shanghai()
    if not force and not in_trading_hours(now):
        print(f"[跳过] {now:%Y-%m-%d %H:%M} 非交易时段")
        return False
    print(f"[执行] {now:%Y-%m-%d %H:%M} 拉取妙想选股 ...")
    rows = run_screener()
    print(f"[结果] 本次命中 {len(rows)} 只")
    if not rows:
        return False
    # 基本面二次校验（默认关闭：新策略未含基本面过滤条件，避免误杀）
    if FUNDAMENTAL_GATE_ENABLED:
        rows = _fundamental_gate(rows)
        if not rows:
            print("[基本面] 候选全部被拦截，本轮无新增")
            return False
    added, updated = _merge_rows(pool, rows, now)
    print(f"[累计] 本次新增 {len(added)}: {added} | 刷新 {len(updated)}: {updated}")
    # 盘中时点对比记录（核心新功能）：命中检测时点时，对比 9:30 基准价并记录+推送
    try:
        record_checkpoint(rows, now, force)
    except Exception as e:
        print(f"[盘中记录] 本轮记录失败（不影响选股）: {type(e).__name__}: {e}")
    return True


# ============ 盘中时点对比记录：核心实现 ============
def match_checkpoint(now):
    """判定当前时刻归属哪些检测时点（5 分钟档与 15 分钟档各自独立匹配）。

    返回 [(checkpoint, baseline_type, grade, trigger_time), ...] 或 []。
    · 对 5 分钟时点集、15 分钟时点集分别找"最近且未超过窗口"的那个时点。
    · 同一时刻通常同时命中两档（如 09:45），两档各自独立处理、独立去重。
    · 窗口外的时刻返回空（例如 09:46~09:49 不在任何时点窗口内则跳过）。
    """
    cur = now.hour * 60 + now.minute
    trigger = now.strftime("%Y-%m-%d %H:%M:%S")
    matched = []
    # 5 分钟档：基准统一开盘价
    best5 = None
    for cp in CHECKPOINTS_5MIN:
        diff = cur - (int(cp[:2]) * 60 + int(cp[3:]))
        if 0 <= diff <= CHECKPOINT_WINDOW_MIN:
            best5 = cp
    if best5:
        matched.append((best5, "开盘价", "5分钟档", trigger))
    # 15 分钟档：上午基准开盘价、下午基准13:00价
    for pool, base in ((CHECKPOINTS_15MIN_AM, "开盘价"),
                       (CHECKPOINTS_15MIN_PM, "13:00价")):
        best = None
        for cp in pool:
            diff = cur - (int(cp[:2]) * 60 + int(cp[3:]))
            if 0 <= diff <= CHECKPOINT_WINDOW_MIN:
                best = cp
        if best:
            matched.append((best, base, "15分钟档", trigger))
    return matched


def _load_checkpoint_state():
    """读取已处理的 (日期|档位|时点) 集合，避免重复检测/重复推送。
    同一时刻可能同时属于 5 分钟档和 15 分钟档（如 09:45、10:00），
    故去重键含档位，两档各自独立处理一次。"""
    done = set()
    if CHECKPOINT_STATE.exists():
        try:
            with CHECKPOINT_STATE.open(encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    key = f"{r.get('日期','')}|{r.get('档位','')}|{r.get('时点','')}"
                    if r.get("日期") and r.get("时点"):
                        done.add(key)
        except Exception as e:
            print(f"[盘中记录] 读取状态文件失败: {e}")
    return done


def _mark_checkpoint_done(date, checkpoint, grade, trigger, hit_count):
    """把已处理的时点追加到状态文件（持久化，跨云端 run 去重）。"""
    CHECKPOINT_STATE.parent.mkdir(parents=True, exist_ok=True)
    write_header = not CHECKPOINT_STATE.exists() or CHECKPOINT_STATE.stat().st_size == 0
    with CHECKPOINT_STATE.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["日期", "档位", "时点", "触发时间", "命中数"])
        if write_header:
            w.writeheader()
        w.writerow({"日期": date, "档位": grade, "时点": checkpoint,
                    "触发时间": trigger, "命中数": hit_count})


def _fetch_p1300_price(code, plate, date_str):
    """取个股当日 13:00 分时价（元）——下午 15 分钟档的基准。"""
    pre = _tx_prefix(code, plate)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={pre}{code}"
    d = _http_get_json(url)
    if not d:
        return None
    node = d.get("data", {}).get(f"{pre}{code}", {}).get("data")
    if not isinstance(node, dict) or str(node.get("date")) != date_str.replace("-", ""):
        return None
    for row in (node.get("data") or []):
        parts = str(row).split()
        if len(parts) >= 2 and parts[0] == "1300":
            return _num(parts[1])
    return None


def _fetch_rich(code, plate):
    """腾讯 qt 实时接口全量字段：现价/开盘价/涨幅/量比/换手/成交额/振幅/涨速/PE/PB/市值等。
    返回 dict；失败返回 None。字段索引见调研（qt.gtimg.cn）。"""
    pre = _tx_prefix(code, plate)
    text = _http_get_text(f"https://qt.gtimg.cn/q={pre}{code}")
    if not text:
        return None
    m = re.search(r'"([^"]*)"', text)
    if not m:
        return None
    f = m.group(1).split("~")
    if len(f) < 50:
        return None
    return {
        "name": f[1], "price": _num(f[3]), "prev_close": _num(f[4]),
        "open": _num(f[5]),                       # 开盘价（9:25竞价）→ 上午/下午5分钟档基准
        "pct": _num(f[32]), "high": _num(f[33]), "low": _num(f[34]),
        "amount_wan": _num(f[37]),                # 成交额(万)
        "turnover": _num(f[38]),                  # 换手率(%)
        "pe_ttm": _num(f[39]),                    # 市盈率TTM
        "amplitude": _num(f[43]),                 # 振幅(%)
        "float_mv": _num(f[44]),                  # 流通市值(亿)
        "total_mv": _num(f[45]),                  # 总市值(亿)
        "pb": _num(f[46]),                        # 市净率
        "vol_ratio": _num(f[49]),                 # 量比
        "speed": _num(f[56]),                     # 涨速(%)
    }


def _em_secid(code, plate):
    """东财 secid：沪市 1.xxxxxx，深市 0.xxxxxx。"""
    p = plate or ""
    if ("上交所" in p) or ("沪" in p) or ("科创" in p):
        return f"1.{code}"
    return f"0.{code}"


def _fetch_em_extra(code, plate):
    """东方财富扩展数据：主力净流入(元)/净占比/行业/概念题材。
    三个公开接口，任一失败仅对应字段留空，绝不影响主流程。
      · 资金流 ulist.np：f62 主力净流入(元)、f184 主力净占比(%)
      · 行业   stock/get：f127 行业、f128 地域
      · 概念   slist/get：所属板块列表，取"概念"类（剔除地域/指数/风格标签）
    返回 dict：{'main_in':..,'main_pct':..,'industry':..,'concepts':..}
    """
    out = {"main_in": "", "main_pct": "", "industry": "", "concepts": ""}
    secid = _em_secid(code, plate)
    # 1) 资金流
    try:
        d = _http_get_json(
            "https://push2.eastmoney.com/api/qt/ulist.np/get",
            params={"fltt": 2, "secids": secid,
                    "fields": "f12,f14,f62,f184,f66,f69,f72,f75,f78,f81,f84,f87"},
            timeout=5.0, retries=1)
        diff = ((d or {}).get("data") or {}).get("diff") or []
        if diff:
            x = diff[0]
            mi = _num(x.get("f62"))
            if mi is not None:
                out["main_in"] = round(mi / 10000, 0)  # 元→万元
            mp = _num(x.get("f184"))
            if mp is not None:
                out["main_pct"] = mp
    except Exception as e:
        print(f"[东财] {code} 资金流获取失败: {type(e).__name__}")
    # 2) 行业 + 地域
    try:
        d = _http_get_json(
            "https://push2.eastmoney.com/api/qt/stock/get",
            params={"secid": secid, "fields": "f43,f57,f58,f127,f128", "fltt": 2},
            timeout=5.0, retries=1)
        data = (d or {}).get("data") or {}
        out["industry"] = data.get("f127") or ""
        region = data.get("f128") or ""
    except Exception as e:
        region = ""
        print(f"[东财] {code} 行业获取失败: {type(e).__name__}")
    # 3) 概念题材：取所属板块，剔除地域/指数/风格类
    try:
        d = _http_get_json(
            "https://push2.eastmoney.com/api/qt/slist/get",
            params={"spt": 3, "fltt": 2, "invt": 2,
                    "fields": "f12,f13,f14,f3", "secid": secid,
                    "pn": 1, "np": 1, "pz": 50},
            timeout=5.0, retries=1)
        diff = ((d or {}).get("data") or {}).get("diff") or []
        skip_kw = ("板块", "特区", "自贸", "地区", "股通", "指数", "R", "HS300", "MSCI",
                   "富时", "标普", "重仓", "融资融券", "机构", "基金", "保险", "价值股",
                   "大盘", "低市净率", "低市盈率", "破净", "长期", "风险提示", "风格", "股东户数")
        concepts = []
        for b in diff:
            nm = b.get("f14") or ""
            if not nm or nm == out.get("industry") or nm == region:
                continue
            if any(k in nm for k in skip_kw):
                continue
            concepts.append(nm)
        out["concepts"] = "/".join(concepts[:4])  # 最多4个，避免过长
    except Exception as e:
        print(f"[东财] {code} 概念获取失败: {type(e).__name__}")
    return out


def _fetch_baseline(baseline_type, rich, code, plate, date_str):
    """按基准类型返回 (基准价, 基准来源说明)。"""
    if baseline_type == "开盘价":
        return (rich or {}).get("open"), "开盘价"
    if baseline_type == "13:00价":
        return _fetch_p1300_price(code, plate, date_str), "13:00价"
    return None, baseline_type


def _hit_tag(checkpoint, grade):
    """入选时点明细标签：'09:45(5分)' / '10:00(15分)'。"""
    return f"{checkpoint}({'5分' if grade == '5分钟档' else '15分'})"


def _process_one_checkpoint(rows, now, checkpoint, baseline_type, grade, trigger):
    """处理单个检测时点：对比基准价 → 聚合进入选池 + 写流水 + 标记去重。
    返回 (hits_count, details)。"""
    date_str = now.strftime("%Y-%m-%d")
    done = _load_checkpoint_state()
    key = f"{date_str}|{grade}|{checkpoint}"
    if key in done:
        print(f"[盘中记录] {date_str} {grade} {checkpoint} 本时点已处理，跳过（去重）")
        return 0, []

    pool = load_records()  # list[dict]
    pool_idx = {f"{r.get('代码')}|{r.get('记录日期')}": r for r in pool}
    details = []
    hits = []
    for m in rows:
        code = (m.get("代码") or "").strip()
        if not code:
            continue
        plate = m.get("上市板块", "")
        rich = None
        try:
            rich = _fetch_rich(code, plate)
        except Exception as e:
            print(f"[盘中记录] {code} 实时行情获取失败: {e}")
        em = _fetch_em_extra(code, plate)   # 主力净流入/行业/题材（失败留空，不影响主流程）
        base, base_src = _fetch_baseline(baseline_type, rich, code, plate, date_str)
        cur = (rich or {}).get("price")
        if not base or base <= 0 or not cur or cur <= 0 or cur <= base:
            continue  # 核心条件：当前价必须高于基准价
        higher_pct = round((cur - base) / base * 100, 2)
        pct = (rich or {}).get("pct")
        pct = pct if pct is not None else m.get("涨跌幅(%)", "")
        tag = _hit_tag(checkpoint, grade)
        hits.append((code, m, plate, rich, em, base, base_src, cur, higher_pct, pct, tag))
        details.append({
            "记录日期": date_str, "触发时间": trigger, "检测档位": grade,
            "对比基准": base_src, "基准价(元)": base,
            "代码": code, "名称": m.get("名称", ""),
            "当日涨幅(%)": pct, "当前价(元)": cur, "高于基准(%)": higher_pct,
        })

    # 聚合进入选池（代码+日期 唯一）
    for code, m, plate, rich, em, base, base_src, cur, higher_pct, pct, tag in hits:
        idx = f"{code}|{date_str}"
        r = pool_idx.get(idx)
        if r is None:
            r = {
                "代码": code, "名称": m.get("名称", ""), "上市板块": plate,
                "记录日期": date_str, "入选次数": "0", "入选时点明细": "",
                "首次入选时间": trigger, "最近入选时间": trigger,
            }
            pool_idx[idx] = r
        r["入选次数"] = str(int(r.get("入选次数", "0") or 0) + 1)
        pts = [p for p in (r.get("入选时点明细") or "").split(";") if p]
        pts.append(tag)
        r["入选时点明细"] = ";".join(pts)
        r["最近入选时间"] = trigger
        # 刷新行情快照 + 分类字段（按重要度排序的列）
        r["当前价(元)"] = cur
        r["当日涨幅(%)"] = pct
        r["对比基准"] = base_src
        r["基准价(元)"] = base
        r["高于基准(%)"] = higher_pct
        r["量比"] = (rich or {}).get("vol_ratio") if (rich or {}).get("vol_ratio") is not None else m.get("量比", "")
        r["换手率(%)"] = (rich or {}).get("turnover") if (rich or {}).get("turnover") is not None else m.get("换手率(%)", "")
        r["成交额(万)"] = (rich or {}).get("amount_wan", "")
        r["振幅(%)"] = (rich or {}).get("amplitude", "")
        r["涨速(%)"] = (rich or {}).get("speed", "")
        r["主力净流入(万)"] = em.get("main_in", "")
        r["主力净占比(%)"] = em.get("main_pct", "")
        r["所属行业"] = em.get("industry", "")
        r["概念题材"] = em.get("concepts", "")
        r["MACD"] = m.get("MACD", "")
        r["15分钟MACD"] = m.get("15分钟MACD", "")
        r["市盈率TTM"] = (rich or {}).get("pe_ttm", "")
        r["市净率"] = (rich or {}).get("pb", "")
        r["流通市值(亿)"] = (rich or {}).get("float_mv", "")
        r["总市值(亿)"] = (rich or {}).get("total_mv", "")

    if hits:
        _write_records(list(pool_idx.values()))
        _append_details(details)
    _mark_checkpoint_done(date_str, checkpoint, grade, trigger, len(hits))
    print(f"[盘中记录] {date_str} {grade} {checkpoint} 命中 {len(hits)} 只，已聚合入选池")
    return len(hits), details


def record_checkpoint(rows, now, force=False):
    """在每个检测时点对比基准价，命中则聚合进"入选池"并推送飞书。

    · 同一时刻若同时命中 5 分钟档与 15 分钟档，分别处理、分别去重、分别推送。
    · 入选池按 (代码+日期) 聚合：次数累计、时点明细追加、字段刷新。
    """
    matched = match_checkpoint(now)
    if not matched:
        return
    date_str = now.strftime("%Y-%m-%d")
    all_details = []
    for checkpoint, baseline_type, grade, trigger in matched:
        cnt, details = _process_one_checkpoint(
            rows, now, checkpoint, baseline_type, grade, trigger)
        all_details.extend(details)
        if details:
            push_feishu_records(details, date_str, checkpoint, grade)


def _write_records(records):
    """整表覆盖写入入选池 RECORD_CSV（按日期+代码排序）。"""
    RECORD_CSV.parent.mkdir(parents=True, exist_ok=True)
    with RECORD_CSV.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=RECORD_COLS, extrasaction="ignore")
        w.writeheader()
        for r in sorted(records, key=lambda x: (x.get("记录日期", ""), x.get("代码", ""))):
            w.writerow(r)


def _append_details(details):
    """追加命中流水明细到 DETAIL_CSV。"""
    DETAIL_CSV.parent.mkdir(parents=True, exist_ok=True)
    write_header = not DETAIL_CSV.exists() or DETAIL_CSV.stat().st_size == 0
    with DETAIL_CSV.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=DETAIL_COLS, extrasaction="ignore")
        if write_header:
            w.writeheader()
        for r in details:
            w.writerow(r)


def load_records():
    """读取入选池（旧->新）。"""
    out = []
    if RECORD_CSV.exists():
        try:
            with RECORD_CSV.open(encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    if r.get("代码"):
                        out.append(r)
        except Exception as e:
            print(f"[盘中记录] 读取记录文件失败: {e}")
    return out


def push_feishu_records(records, date_str, checkpoint, grade):
    """把本时点的命中记录推送到飞书：msg_type=text，一行一只（名称+涨幅），不折叠。

    走环境变量 FEISHU_WEBHOOK；若配置了 FEISHU_SECRET 则带 HMAC 签名。
    即使 0 命中也发一条"本时点无命中"的简短播报，便于确认监控在跑。
    """
    import base64 as _b64
    import hashlib as _hl
    import hmac as _hm
    import time as _t
    import urllib.request as _ur

    webhook = (os.environ.get("FEISHU_WEBHOOK") or "").strip()
    if not webhook:
        print("[飞书] 未配置 FEISHU_WEBHOOK，跳过推送")
        return
    # 组装纯文本：标题 + 每行一只"名称 +涨幅"，不折叠
    base_label = records[0].get("对比基准", "基准") if records else "基准"
    lines = [f"【盘中对比记录】{date_str} {checkpoint}（{grade}·高于{base_label}）"]
    if records:
        lines.append(f"入选 {len(records)} 只：")
        for r in records:
            name = r.get("名称") or r.get("代码", "")
            pct = r.get("当日涨幅(%)", "")
            pct_s = f"+{pct}%" if (pct not in (None, "", "-") and not str(pct).startswith("-")) \
                    else (f"{pct}%" if pct not in (None, "", "-") else "—")
            lines.append(f"{name}  {pct_s}")
    else:
        lines.append("本时点无符合条件的标的。")
    text = "\n".join(lines)
    payload = {"msg_type": "text", "content": {"text": text}}
    secret = (os.environ.get("FEISHU_SECRET") or "").strip()
    if secret:
        ts = str(int(_t.time()))
        sign = _b64.b64encode(
            _hm.new(f"{ts}\n{secret}".encode(), b"", _hl.sha256).digest()
        ).decode()
        payload["timestamp"] = ts
        payload["sign"] = sign
    try:
        req = _ur.Request(
            webhook,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with _ur.urlopen(req, timeout=15) as resp:
            result = resp.read().decode("utf-8", "replace")
        print(f"[飞书] 已推送 {date_str} {checkpoint}: {result[:120]}")
    except Exception as e:
        print(f"[飞书] 推送失败: {type(e).__name__}: {e}")


def _load_t1_map():
    """从观察池 CSV 读取 T+1 表现，返回 {(代码, 首次入选日期): 行dict}。
    用于把次日表现关联到入选池记录页展示（不影响 RECORD_CSV 结构）。"""
    t1 = {}
    try:
        if MASTER_CSV.exists():
            with MASTER_CSV.open(encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    code = (r.get("代码") or "").strip()
                    d = (r.get("首次入选日期") or "").strip()
                    if code and d:
                        t1[(code, d)] = r
    except Exception as e:
        print(f"[记录页] 读取 T+1 数据失败: {e}")
    return t1


# 页面列分组：类别按判断重要度排序；浅色底 + 深色字（避免白字看不清）
PAGE_GROUPS = [
    ("基础", ["代码", "名称", "上市板块", "记录日期"], "pg-base"),
    ("入选统计", ["入选次数", "首次入选时间", "最近入选时间", "入选时点明细"], "pg-stat"),
    ("价格对比", ["现价(元)", "当日涨幅(%)", "对比基准", "基准价(元)", "高于基准(%)"], "pg-price"),
    ("次日表现", ["次日收盘(%)", "次日收盘价(元)", "次日最高(%)", "策略收益(%)", "跟踪状态"], "pg-t1"),
    ("资金", ["主力净流入(万)", "主力净占比(%)"], "pg-money"),
    ("量能", ["量比", "换手率(%)", "成交额(万)"], "pg-vol"),
    ("弹性", ["振幅(%)", "涨速(%)"], "pg-elas"),
    ("趋势", ["MACD", "15分钟MACD"], "pg-trend"),
    ("题材", ["所属行业", "概念题材"], "pg-theme"),
    ("估值", ["市盈率TTM", "市净率", "流通市值(亿)", "总市值(亿)"], "pg-val"),
]
# 页面展示名映射（CSV 列名 -> 友好的页面列名）
HEADER_LABEL = {"当前价(元)": "现价(元)"}


def _page_value(r, col, t1row):
    """取单元格显示值：普通列取记录，T+1 列从关联行取。"""
    if col == "现价(元)":
        return r.get("当前价(元)", "")
    if col == "次日收盘(%)":
        return (t1row or {}).get("次日_收盘涨跌幅", "")
    if col == "次日收盘价(元)":
        pct = _num((t1row or {}).get("次日_收盘涨跌幅"))
        base = _num((t1row or {}).get("入选价(元)"))
        if pct is not None and base is not None:
            return round(base * (1 + pct / 100), 2)
        return (t1row or {}).get("次日_收盘价", "")
    if col == "次日最高(%)":
        return (t1row or {}).get("次日_最高涨跌幅", "")
    if col == "策略收益(%)":
        return (t1row or {}).get("策略收益_次日收盘(%)", "")
    if col == "跟踪状态":
        return (t1row or {}).get("次日_跟踪状态", "")
    return r.get(col, "")


def render_record_html():
    """入选池主页面：统计卡片 + 日期追踪切换器 + 分类表格。
    每只标的一天一行，累计入选次数、记录全部命中时点；关联展示 T+1 次日表现。
    修复白字对比度、去掉敏感字样、页面互跳、现价每次检测刷新。"""
    records = load_records()
    if not records:
        return
    t1_map = _load_t1_map()

    by_date = {}
    for r in records:
        by_date.setdefault(r.get("记录日期", "未知日期"), []).append(r)

    total = len({f"{r.get('代码')}|{r.get('记录日期')}" for r in records})
    total_hits = 0
    for r in records:
        try:
            total_hits += int(r.get("入选次数", "0") or 0)
        except (ValueError, TypeError):
            pass
    dates = sorted(by_date.keys(), reverse=True)
    latest_date = dates[0] if dates else "-"
    latest_rows = by_date.get(latest_date, [])

    def _f(v):
        try:
            return float(str(v).replace("%", ""))
        except (ValueError, TypeError):
            return -1e9

    top = sorted(latest_rows, key=lambda x: _f(x.get("当日涨幅(%)")), reverse=True)
    top_name = top[0].get("名称", "-") if top else "-"
    top_pct = top[0].get("当日涨幅(%)", "-") if top else "-"

    # 表头分组行 + 子列行
    n = sum(len(cols) for _, cols, _ in PAGE_GROUPS)
    grp_header_html = "".join(
        f'<th colspan="{len(cols)}" class="{cls}">{gname}</th>'
        for gname, cols, cls in PAGE_GROUPS)
    sub_header_html = "".join(
        f'<th class="{cls}">{_esc(HEADER_LABEL.get(c, c))}</th>'
        for _, cols, cls in PAGE_GROUPS for c in cols)

    body = []
    for d in dates:
        grp = sorted(by_date[d],
                     key=lambda x: (x.get("最近入选时间", ""), x.get("代码", "")),
                     reverse=True)
        day_hits = sum(int(r.get("入选次数", "0") or 0)
                       for r in grp if str(r.get("入选次数", "")).isdigit())
        t1_done = sum(1 for r in grp
                      if (t1_map.get((r.get("代码"), d)) or {}).get("次日_跟踪状态")
                      in ("已跟踪", "已补抓"))
        body.append(
            f'<tr class="date-row" data-date="{_esc(d)}"><td colspan="{n}">'
            f'<span class="cal">📅</span> {_esc(d)}'
            f'<span class="day-stat">{len(grp)} 个 · 入选 {day_hits} 次 · '
            f'次日已跟踪 {t1_done}</span></td></tr>')
        for r in grp:
            t1row = t1_map.get((r.get("代码"), d), {})
            cells = []
            for _, cols, cls in PAGE_GROUPS:
                for c in cols:
                    raw = "" if _page_value(r, c, t1row) is None else str(_page_value(r, c, t1row))
                    # 入选时间只显示时分秒（去掉日期）
                    if c in ("首次入选时间", "最近入选时间") and len(raw) >= 8:
                        raw = raw[-8:]
                    if c == "名称":
                        href, text = _quote_link(r.get("代码"), raw)
                        cells.append(
                            f'<td><a href="{href}" target="_blank" rel="noopener">{_esc(text)}</a></td>'
                            if href else f"<td>{_esc(text)}</td>")
                    elif c == "入选次数":
                        cells.append(f'<td><span class="badge">{_esc(raw)}</span></td>')
                    elif c in ("高于基准(%)", "当日涨幅(%)", "涨速(%)", "振幅(%)",
                               "次日收盘(%)", "次日最高(%)", "策略收益(%)"):
                        cls2 = "up" if raw and not raw.startswith("-") else "down"
                        cells.append(f'<td class="{cls2}">{_esc(raw)}</td>')
                    elif c == "入选时点明细":
                        tags = "".join(f'<span class="tp">{_esc(t)}</span>'
                                       for t in raw.split(";") if t)
                        cells.append(f'<td class="tp-cell">{tags}</td>')
                    elif c == "跟踪状态":
                        st = {"已跟踪": "st-done", "已补抓": "st-done", "跟踪中": "st-ing",
                              "T+1停牌": "st-stop", "已过期": "st-exp"}.get(raw, "")
                        cells.append(f'<td><span class="status {st}">{_esc(raw)}</span></td>' if st
                                     else f"<td>{_esc(raw)}</td>")
                    else:
                        cells.append(f"<td>{_esc(raw)}</td>")
            body.append(f'<tr class="data-row" data-date="{_esc(d)}">{"".join(cells)}</tr>')

    date_btns = "".join(
        f'<button class="dbtn" data-d="{_esc(d)}">{_esc(d)}</button>'
        for d in dates)
    date_btns = f'<button class="dbtn active" data-d="all">全部</button>' + date_btns

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>盘中对比记录 · 入选池</title>
<style>
:root {{
  --red:#d1242f; --green:#1a7f37; --ink:#1f2328; --sub:#656d76;
  --line:#d8dee4; --card:#fff; --accent:#0969da;
}}
* {{ box-sizing:border-box; }}
body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;
       margin:0; color:var(--ink); background:linear-gradient(180deg,#f0f4f9 0,#f6f8fa 220px); }}
.header {{ padding:22px 20px 6px; max-width:1600px; margin:0 auto; }}
.header h1 {{ font-size:23px; margin:0 0 6px; letter-spacing:.3px; }}
.header .rule {{ color:var(--sub); font-size:12.5px; line-height:1.7; }}
.cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr));
          gap:12px; max-width:1600px; margin:16px auto; padding:0 20px; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
         padding:14px 16px; box-shadow:0 1px 3px rgba(27,31,36,.06); }}
.card .k {{ color:var(--sub); font-size:12px; }}
.card .v {{ font-size:24px; font-weight:700; margin-top:4px; }}
.card.hl .v {{ color:var(--red); }}
.nav {{ position:fixed; top:16px; right:18px; z-index:20; display:flex; gap:8px; flex-wrap:wrap; justify-content:flex-end; }}
.nav a {{ background:#fff; color:var(--accent); border:1px solid var(--accent);
          text-decoration:none; padding:8px 12px; border-radius:8px; font-size:12.5px;
          font-weight:600; box-shadow:0 1px 4px rgba(0,0,0,.08); }}
.nav a.on {{ background:var(--accent); color:#fff; }}
.nav a.alt {{ color:var(--red); border-color:var(--red); }}
.toolbar {{ max-width:1600px; margin:0 auto 10px; padding:0 20px; display:flex; gap:10px; flex-wrap:wrap; align-items:center; }}
.toolbar input {{ flex:1; min-width:200px; padding:9px 12px; border:1px solid var(--line);
                  border-radius:8px; font-size:13px; }}
.dates {{ max-width:1600px; margin:0 auto 10px; padding:0 20px; display:flex; gap:6px; flex-wrap:wrap; align-items:center; }}
.dates .lbl {{ color:var(--sub); font-size:12.5px; margin-right:4px; }}
.dbtn {{ background:#fff; border:1px solid var(--line); color:#424a53; padding:5px 11px;
         border-radius:16px; font-size:12px; cursor:pointer; }}
.dbtn:hover {{ border-color:var(--accent); color:var(--accent); }}
.dbtn.active {{ background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }}
.wrap {{ max-width:1600px; margin:0 auto; padding:0 20px 40px; overflow-x:auto; }}
table {{ border-collapse:separate; border-spacing:0; white-space:nowrap; font-size:12.5px;
         background:var(--card); border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
th,td {{ border-bottom:1px solid var(--line); border-right:1px solid #eef1f4;
         padding:7px 10px; text-align:left; }}
th {{ font-weight:600; }}
.group-row th {{ text-align:center; font-size:12px; letter-spacing:1px; padding:8px 10px; }}
.head-row th {{ background:#f6f8fa; font-size:11px; color:#424a53; padding:6px 10px; }}
/* 浅色底 + 深色字，杜绝白字看不清 */
.pg-base {{ background:#eaeef2; color:#24292f; }}
.pg-stat {{ background:#efe6ff; color:#6639ba; }}
.pg-price {{ background:#ddf0ff; color:#0550ae; }}
.pg-t1 {{ background:#ffe8d6; color:#9a4b00; }}
.pg-money {{ background:#f3d9f0; color:#8c1a6e; }}
.pg-vol {{ background:#daf3dd; color:#116329; }}
.pg-elas {{ background:#fff1c9; color:#7a5600; }}
.pg-trend {{ background:#ffe0e3; color:#a40e26; }}
.pg-theme {{ background:#e0e9ff; color:#2a4a9e; }}
.pg-val {{ background:#e7eaee; color:#424a53; }}
.date-row td {{ background:#fff8e6; font-weight:700; font-size:14px; color:#9a6700; }}
.cal {{ margin-right:4px; }}
.day-stat {{ float:right; font-weight:500; font-size:12px; color:#b08800; }}
tbody tr.data-row:nth-child(even) {{ background:#fafbfc; }}
tbody tr.data-row:hover td {{ background:#d0e7ff; }}
td.up {{ color:var(--red); font-weight:600; }}
td.down {{ color:var(--green); font-weight:600; }}
.badge {{ display:inline-block; min-width:22px; text-align:center; background:#efe6ff; color:#6639ba;
          border-radius:10px; padding:1px 7px; font-size:11px; font-weight:700; }}
.status {{ display:inline-block; border-radius:5px; padding:1px 6px; font-size:11px; }}
.st-done {{ background:#daf3dd; color:#116329; }}
.st-ing {{ background:#ddf0ff; color:#0550ae; }}
.st-stop {{ background:#fff1c9; color:#7a5600; }}
.st-exp {{ background:#eaeef2; color:#57606a; }}
.tp-cell {{ min-width:360px; max-width:640px; white-space:normal; line-height:1.5; }}
.tp {{ display:inline-block; background:#eef4ff; color:#0550ae; border:1px solid #d0e7ff;
       border-radius:5px; padding:0 5px; margin:1px 2px 1px 0; font-size:10.5px; }}
td a {{ color:var(--accent); text-decoration:none; font-weight:600; }}
td a:hover {{ text-decoration:underline; }}
.pager {{ display:flex; gap:10px; justify-content:center; align-items:center; padding:14px 20px 0; flex-wrap:wrap; }}
.pbtn {{ background:#fff; border:1px solid var(--line); border-radius:8px; padding:7px 14px; font-size:13px; cursor:pointer; color:var(--accent); }}
.pbtn:disabled {{ opacity:.45; cursor:default; }}
.pinfo {{ font-size:13px; color:var(--sub); }}
.foot {{ max-width:1600px; margin:0 auto; padding:0 20px 30px; color:var(--sub); font-size:12px; line-height:1.8; }}
.foot a {{ color:var(--accent); text-decoration:none; }}
@media(max-width:640px){{ .header h1{{font-size:19px;}} .card .v{{font-size:20px;}} .nav{{position:static;justify-content:flex-start;padding:10px 16px 0;}} }}
</style></head><body>
<div class="nav">{_nav_html("record")}</div>
<div class="header">
  <h1>📈 盘中对比记录 · 入选池</h1>
  <div class="rule">规则：涨幅2.5–5% · 量比&gt;1.2 · 换手5–10% · 市值50–200000亿 · MACD&gt;0且动能转强 ·
  15分钟MACD&gt;0且动能转强 · 剔除ST/退市/科创/创业/北交。<br>
  检测：上午 09:35–11:30 每5分钟、09:45–11:30 每15分钟（基准=开盘价）；
  下午 13:05–15:00 每5分钟（基准=开盘价）、13:15–15:00 每15分钟（基准=13:00价）。
  现价高于基准即入选，现价与涨幅每次检测自动刷新；累计次数记录全部命中时点。</div>
</div>
<div class="toolbar"><input id="q" placeholder="🔍 搜索代码 / 名称 / 板块…"></div>
<div class="dates"><span class="lbl">日期回看：</span>{date_btns}</div>
<div class="wrap"><table id="tbl">
<thead>
<tr class="group-row">{grp_header_html}</tr>
<tr class="head-row">{sub_header_html}</tr>
</thead>
<tbody>
{chr(10).join(body)}
</tbody></table></div>
<div class="pager" id="pager"></div>
<div class="foot">数据由 GitHub Actions 自动生成，现价每 5 分钟刷新 · 完整数据见
<a href="盘中对比记录_累计.csv">入选池数据</a> ·
<a href="盘中命中明细_流水.csv">命中流水</a> ·
<a href="观察池_累计.csv">总记录</a>（Excel 打开按列对齐）</div>
<script>
var q=document.getElementById('q'), tbl=document.getElementById('tbl');
var activeDate='all', curPage=1, PAGE_SIZE=12;
function renderPager(total){{
  var box=document.getElementById('pager');
  if(total<=1){{box.innerHTML='';return;}}
  var h='<button class="pbtn" onclick="goPage(curPage-1)"'+(curPage<=1?' disabled':'')+'>‹ 上一页</button>';
  h+='<span class="pinfo">第 '+curPage+' / '+total+' 页</span>';
  h+='<button class="pbtn" onclick="goPage(curPage+1)"'+(curPage>=total?' disabled':'')+'>下一页 ›</button>';
  box.innerHTML=h;
}}
function goPage(p){{ curPage=p; applyFilter(); window.scrollTo(0, document.querySelector('.wrap').offsetTop-70); }}
function applyFilter(){{
  var v=q.value.trim().toLowerCase();
  var all=tbl.querySelectorAll('tbody tr');
  all.forEach(function(tr){{tr.style.display='none';}});
  var shown=[];
  all.forEach(function(tr){{
    if(!tr.classList.contains('data-row')) return;
    var okDate=activeDate==='all'||tr.getAttribute('data-date')===activeDate;
    var okText=!v||tr.textContent.toLowerCase().indexOf(v)>-1;
    if(okDate&&okText) shown.push(tr);
  }});
  var total=Math.max(1,Math.ceil(shown.length/PAGE_SIZE));
  if(curPage>total) curPage=total; if(curPage<1) curPage=1;
  shown.slice((curPage-1)*PAGE_SIZE,curPage*PAGE_SIZE).forEach(function(tr){{tr.style.display='';}});
  var last=null;
  all.forEach(function(tr){{
    if(tr.classList.contains('date-row')) last=tr;
    else if(tr.classList.contains('data-row')&&tr.style.display!=='none'&&last) last.style.display='';
  }});
  renderPager(total);
}}
q.addEventListener('input',function(){{curPage=1;applyFilter();}});
document.querySelectorAll('.dbtn').forEach(function(b){{
  b.addEventListener('click',function(){{
    document.querySelectorAll('.dbtn').forEach(function(x){{x.classList.remove('active');}});
    b.classList.add('active'); activeDate=b.getAttribute('data-d'); curPage=1; applyFilter();
  }});
}});
applyFilter();
</script>
{SMART_LINK_JS}
</body></html>"""
    RECORD_HTML.write_text(html, encoding="utf-8")
    print(f"[记录页] 已生成 {RECORD_HTML.name}（{len(records)} 个标的，{len(dates)} 个交易日）")


def render_15min_html():
    """15分钟档入选专页：从命中流水筛出15分钟档，按「代码+日期」聚合，
    展示方式与入选池一致（日期回看、搜索、分页、分类表头、双端跳转）。"""
    details = []
    if DETAIL_CSV.exists():
        try:
            with DETAIL_CSV.open(encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    if (r.get("检测档位") or "").strip() == "15分钟档":
                        details.append(r)
        except Exception as e:
            print(f"[15分页] 读取命中流水失败: {e}")
    if not details:
        return

    # 派生纯15分钟流水 CSV（Excel 可直接看每一次触发）
    try:
        DETAIL_15MIN_CSV.parent.mkdir(parents=True, exist_ok=True)
        with DETAIL_15MIN_CSV.open("w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=DETAIL_COLS, extrasaction="ignore")
            w.writeheader()
            for r in details:
                w.writerow(r)
    except Exception as e:
        print(f"[15分页] 写流水CSV失败: {e}")

    # 按 (代码, 记录日期) 聚合
    agg = {}
    for r in details:
        code = (r.get("代码") or "").strip()
        day = (r.get("记录日期") or "").strip() or "未知日期"
        key = (code, day)
        it = agg.get(key)
        if it is None:
            it = {
                "代码": code, "名称": r.get("名称", ""), "记录日期": day,
                "入选次数": 0, "时点": [], "最近入选时间": "", "基准集合": [],
            }
            agg[key] = it
        it["入选次数"] += 1
        tm = (r.get("触发时间") or "")[-8:]
        it["时点"].append(tm[:5])  # 时点标签只保留时分，避免撑高行
        it["最近入选时间"] = tm
        bsrc = r.get("对比基准", "")
        if bsrc and bsrc not in it["基准集合"]:
            it["基准集合"].append(bsrc)
        it["基准价(元)"] = r.get("基准价(元)", "")
        it["现价(元)"] = r.get("当前价(元)", "")
        it["当日涨幅(%)"] = r.get("当日涨幅(%)", "")
        it["高于基准(%)"] = r.get("高于基准(%)", "")

    # 从入选池关联题材（有则显示，无则留空）
    theme = {}
    if RECORD_CSV.exists():
        try:
            with RECORD_CSV.open(encoding="utf-8-sig") as f:
                for r in csv.DictReader(f):
                    theme[((r.get("代码") or "").strip(),
                           (r.get("记录日期") or "").strip())] = r
        except Exception:
            pass

    groups = [
        ("基础", ["代码", "名称", "记录日期"], "pg-base"),
        ("15分统计", ["入选次数", "入选时点明细", "最近入选时间"], "pg-stat"),
        ("价格对比", ["现价(元)", "当日涨幅(%)", "对比基准", "基准价(元)", "高于基准(%)"], "pg-price"),
        ("题材", ["所属行业", "概念题材"], "pg-theme"),
    ]
    n = sum(len(cols) for _, cols, _ in groups)
    grp_head = "".join(f'<th colspan="{len(cols)}" class="{cls}">{gname}</th>'
                       for gname, cols, cls in groups)
    sub_head = "".join(f'<th class="{cls}">{c}</th>'
                       for _, cols, cls in groups for c in cols)

    by_date = {}
    for (code, day), it in agg.items():
        by_date.setdefault(day, []).append(it)
    dates = sorted(by_date.keys(), reverse=True)

    body = []
    for d in dates:
        grp = sorted(by_date[d], key=lambda x: (x.get("最近入选时间", ""),
                                               x.get("代码", "")), reverse=True)
        day_hits = sum(x["入选次数"] for x in grp)
        body.append(
            f'<tr class="date-row" data-date="{_esc(d)}"><td colspan="{n}">'
            f'<span class="cal">📅</span> {_esc(d)}'
            f'<span class="day-stat">{len(grp)} 个 · 15分入选 {day_hits} 次</span></td></tr>')
        for it in grp:
            trow = theme.get((it["代码"], d), {})
            cells = []
            for _, cols, cls in groups:
                for c in cols:
                    if c == "入选时点明细":
                        tags = "".join(f'<span class="tp">{_esc(t)}</span>' for t in it["时点"])
                        cells.append(f'<td class="tp-cell">{tags}</td>')
                        continue
                    if c == "对比基准":
                        raw = ";".join(it["基准集合"])
                    else:
                        raw = trow.get(c, "") if c in ("所属行业", "概念题材") else it.get(c, "")
                    if c == "名称":
                        href, text = _quote_link(it["代码"], raw)
                        cells.append(
                            f'<td><a href="{href}" target="_blank" rel="noopener">{_esc(text)}</a></td>'
                            if href else f"<td>{_esc(text)}</td>")
                    elif c == "入选次数":
                        cells.append(f'<td><span class="badge">{_esc(raw)}</span></td>')
                    elif c in ("高于基准(%)", "当日涨幅(%)"):
                        cls2 = "up" if raw and not str(raw).startswith("-") else "down"
                        cells.append(f'<td class="{cls2}">{_esc(raw)}</td>')
                    else:
                        cells.append(f"<td>{_esc(raw)}</td>")
            body.append(f'<tr class="data-row" data-date="{_esc(d)}">{"".join(cells)}</tr>')

    date_btns = '<button class="dbtn active" data-d="all">全部</button>' + "".join(
        f'<button class="dbtn" data-d="{_esc(d)}">{_esc(d)}</button>' for d in dates)

    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>15分钟入选 · 专页</title>
<style>
:root {{
  --red:#d1242f; --green:#1a7f37; --ink:#1f2328; --sub:#656d76;
  --line:#d8dee4; --card:#fff; --accent:#0969da;
}}
* {{ box-sizing:border-box; }}
body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;
       margin:0; color:var(--ink); background:linear-gradient(180deg,#f0f4f9 0,#f6f8fa 220px); }}
.header {{ padding:22px 20px 6px; max-width:1600px; margin:0 auto; }}
.header h1 {{ font-size:23px; margin:0 0 6px; letter-spacing:.3px; }}
.header .rule {{ color:var(--sub); font-size:12.5px; line-height:1.7; }}
.nav {{ position:fixed; top:16px; right:18px; z-index:20; display:flex; gap:8px; flex-wrap:wrap; justify-content:flex-end; }}
.nav a {{ background:#fff; color:var(--accent); border:1px solid var(--accent);
          text-decoration:none; padding:8px 12px; border-radius:8px; font-size:12.5px;
          font-weight:600; box-shadow:0 1px 4px rgba(0,0,0,.08); }}
.nav a.on {{ background:var(--accent); color:#fff; }}
.nav a.alt {{ color:var(--red); border-color:var(--red); }}
.toolbar {{ max-width:1600px; margin:0 auto 10px; padding:0 20px; display:flex; gap:10px; flex-wrap:wrap; align-items:center; }}
.toolbar input {{ flex:1; min-width:200px; padding:9px 12px; border:1px solid var(--line);
                  border-radius:8px; font-size:13px; }}
.dates {{ max-width:1600px; margin:0 auto 10px; padding:0 20px; display:flex; gap:6px; flex-wrap:wrap; align-items:center; }}
.dates .lbl {{ color:var(--sub); font-size:12.5px; margin-right:4px; }}
.dbtn {{ background:#fff; border:1px solid var(--line); color:#424a53; padding:5px 11px;
         border-radius:16px; font-size:12px; cursor:pointer; }}
.dbtn:hover {{ border-color:var(--accent); color:var(--accent); }}
.dbtn.active {{ background:var(--accent); border-color:var(--accent); color:#fff; font-weight:600; }}
.wrap {{ max-width:1600px; margin:0 auto; padding:0 20px 40px; overflow-x:auto; }}
table {{ border-collapse:separate; border-spacing:0; white-space:nowrap; font-size:12.5px;
         background:var(--card); border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
th,td {{ border-bottom:1px solid var(--line); border-right:1px solid #eef1f4; padding:7px 10px; text-align:left; }}
th {{ font-weight:600; }}
.group-row th {{ text-align:center; font-size:12px; letter-spacing:1px; padding:8px 10px; }}
.head-row th {{ background:#f6f8fa; font-size:11px; color:#424a53; padding:6px 10px; }}
.pg-base {{ background:#eaeef2; color:#24292f; }}
.pg-stat {{ background:#efe6ff; color:#6639ba; }}
.pg-price {{ background:#ddf0ff; color:#0550ae; }}
.pg-theme {{ background:#e0e9ff; color:#2a4a9e; }}
.date-row td {{ background:#fff8e6; font-weight:700; font-size:14px; color:#9a6700; }}
.cal {{ margin-right:4px; }}
.day-stat {{ float:right; font-weight:500; font-size:12px; color:#b08800; }}
tbody tr.data-row:nth-child(even) {{ background:#fafbfc; }}
tbody tr.data-row:hover td {{ background:#d0e7ff; }}
td.up {{ color:var(--red); font-weight:600; }}
td.down {{ color:var(--green); font-weight:600; }}
.badge {{ display:inline-block; min-width:22px; text-align:center; background:#efe6ff; color:#6639ba;
          border-radius:10px; padding:1px 7px; font-size:11px; font-weight:700; }}
.tp-cell {{ min-width:360px; max-width:640px; white-space:normal; line-height:1.5; }}
.tp {{ display:inline-block; background:#eef4ff; color:#0550ae; border:1px solid #d0e7ff;
       border-radius:5px; padding:0 5px; margin:1px 2px 1px 0; font-size:10.5px; }}
td a {{ color:var(--accent); text-decoration:none; font-weight:600; }}
td a:hover {{ text-decoration:underline; }}
.pager {{ display:flex; gap:10px; justify-content:center; align-items:center; padding:14px 20px 0; flex-wrap:wrap; }}
.pbtn {{ background:#fff; border:1px solid var(--line); border-radius:8px; padding:7px 14px; font-size:13px; cursor:pointer; color:var(--accent); }}
.pbtn:disabled {{ opacity:.45; cursor:default; }}
.pinfo {{ font-size:13px; color:var(--sub); }}
.foot {{ max-width:1600px; margin:0 auto; padding:0 20px 30px; color:var(--sub); font-size:12px; line-height:1.8; }}
.foot a {{ color:var(--accent); text-decoration:none; }}
@media(max-width:640px){{ .header h1{{font-size:19px;}} .nav{{position:static;justify-content:flex-start;padding:10px 16px 0;}} }}
</style></head><body>
<div class="nav">{_nav_html("15min")}</div>
<div class="header">
  <h1>⏱ 15分钟档 · 入选记录</h1>
  <div class="rule">上午 09:45–11:30 每15分钟（基准=开盘价）；下午 13:15–15:00 每15分钟（基准=13:00价）。
  现价高于基准即入选。同一标的同一天按 15 分钟档命中次数累计，时点明细列出每次触发时间。<br>
  想看每一次触发的原始流水，点右上角「命中流水」或页面底部「15分钟流水」。</div>
</div>
<div class="toolbar"><input id="q" placeholder="🔍 搜索代码 / 名称 / 题材…"></div>
<div class="dates"><span class="lbl">日期回看：</span>{date_btns}</div>
<div class="wrap"><table id="tbl">
<thead>
<tr class="group-row">{grp_head}</tr>
<tr class="head-row">{sub_head}</tr>
</thead>
<tbody>
{chr(10).join(body)}
</tbody></table></div>
<div class="pager" id="pager"></div>
<div class="foot">数据由 GitHub Actions 自动生成 · 来源：命中流水（仅15分钟档） ·
<a href="15分钟入选_流水.csv">15分钟流水</a> ·
<a href="盘中命中明细_流水.csv">完整命中流水</a> ·
<a href="盘中对比记录.html">入选池（5分钟+15分钟）</a></div>
<script>
var q=document.getElementById('q'), tbl=document.getElementById('tbl');
var activeDate='all', curPage=1, PAGE_SIZE=12;
function renderPager(total){{
  var box=document.getElementById('pager');
  if(total<=1){{box.innerHTML='';return;}}
  var h='<button class="pbtn" onclick="goPage(curPage-1)"'+(curPage<=1?' disabled':'')+'>‹ 上一页</button>';
  h+='<span class="pinfo">第 '+curPage+' / '+total+' 页</span>';
  h+='<button class="pbtn" onclick="goPage(curPage+1)"'+(curPage>=total?' disabled':'')+'>下一页 ›</button>';
  box.innerHTML=h;
}}
function goPage(p){{ curPage=p; applyFilter(); window.scrollTo(0, document.querySelector('.wrap').offsetTop-70); }}
function applyFilter(){{
  var v=q.value.trim().toLowerCase();
  var all=tbl.querySelectorAll('tbody tr');
  all.forEach(function(tr){{tr.style.display='none';}});
  var shown=[];
  all.forEach(function(tr){{
    if(!tr.classList.contains('data-row')) return;
    var okDate=activeDate==='all'||tr.getAttribute('data-date')===activeDate;
    var okText=!v||tr.textContent.toLowerCase().indexOf(v)>-1;
    if(okDate&&okText) shown.push(tr);
  }});
  var total=Math.max(1,Math.ceil(shown.length/PAGE_SIZE));
  if(curPage>total) curPage=total; if(curPage<1) curPage=1;
  shown.slice((curPage-1)*PAGE_SIZE,curPage*PAGE_SIZE).forEach(function(tr){{tr.style.display='';}});
  var last=null;
  all.forEach(function(tr){{
    if(tr.classList.contains('date-row')) last=tr;
    else if(tr.classList.contains('data-row')&&tr.style.display!=='none'&&last) last.style.display='';
  }});
  renderPager(total);
}}
q.addEventListener('input',function(){{curPage=1;applyFilter();}});
document.querySelectorAll('.dbtn').forEach(function(b){{
  b.addEventListener('click',function(){{
    document.querySelectorAll('.dbtn').forEach(function(x){{x.classList.remove('active');}});
    b.classList.add('active'); activeDate=b.getAttribute('data-d'); curPage=1; applyFilter();
  }});
}});
applyFilter();
</script>
{SMART_LINK_JS}
</body></html>"""
    HTML_15MIN.write_text(html, encoding="utf-8")
    print(f"[15分页] 已生成 {HTML_15MIN.name}（{len(agg)} 个标的，{len(dates)} 个交易日，{len(details)} 次命中）")


def render_t1_html():
    """T+1 次日追踪专页：从观察池读取 T+1 表现，按入选日期分组展示。"""
    t1_map = _load_t1_map()
    rows = [r for r in t1_map.values() if (r.get("次日_跟踪状态") or "") and (r.get("首次入选日期") or "")]
    if not rows:
        return
    by_date = {}
    for r in rows:
        by_date.setdefault(r.get("首次入选日期", "未知"), []).append(r)
    dates = sorted(by_date.keys(), reverse=True)

    cols = ["代码", "名称", "入选价(元)", "入选时涨跌幅(%)", "次日_跟踪日期",
            "次日_跟踪状态", "次日_开盘涨跌幅", "次日_午间涨跌幅", "次日_收盘涨跌幅",
            "次日_收盘价(元)", "次日_最高涨跌幅", "次日_最低涨跌幅", "次日_形态",
            "策略收益_次日收盘(%)", "策略收益_次日最高(%)", "策略收益_次日最低(%)"]
    labels = [HEADER_LABEL.get(c, c.replace("次日_", "")) for c in cols]
    head = "".join(f"<th>{_esc(x)}</th>" for x in labels)

    def _f(v):
        try:
            return float(str(v).replace("%", ""))
        except (ValueError, TypeError):
            return -1e9

    done = [r for r in rows if (r.get("次日_跟踪状态") or "") in ("已跟踪", "已补抓")]
    avg_close = sum(_f(r.get("次日_收盘涨跌幅")) for r in done) / len(done) if done else 0
    avg_strat = sum(_f(r.get("策略收益_次日收盘(%)")) for r in done) / len(done) if done else 0
    win = sum(1 for r in done if _f(r.get("策略收益_次日收盘(%)")) > 0)
    win_rate = round(win / len(done) * 100, 1) if done else 0

    body = []
    for d in dates:
        grp = sorted(by_date[d], key=lambda x: x.get("代码", ""))
        body.append(f'<tr class="date-row"><td colspan="{len(cols)}">📅 {_esc(d)}'
                    f'<span class="day-stat">{len(grp)} 个</span></td></tr>')
        for r in grp:
            cells = []
            for c in cols:
                if c == "次日_收盘价(元)":
                    pct = _num(r.get("次日_收盘涨跌幅"))
                    base = _num(r.get("入选价(元)"))
                    raw = "" if (pct is None or base is None) else str(round(base * (1 + pct / 100), 2))
                else:
                    raw = "" if r.get(c) is None else str(r.get(c))
                href, text = _quote_link(r.get("代码"), raw) if c == "名称" else ("", raw)
                if c == "名称" and href:
                    cells.append(f'<td><a href="{href}" target="_blank" rel="noopener">{_esc(text)}</a></td>')
                elif any(k in c for k in ("涨跌幅", "收益")):
                    cls = "up" if raw and not raw.startswith("-") else "down"
                    cells.append(f'<td class="{cls}">{_esc(raw)}</td>')
                else:
                    cells.append(f"<td>{_esc(raw)}</td>")
            body.append(f'<tr class="data-row">{"".join(cells)}</tr>')

    out = OUTPUT_DIR / "次日追踪.html"
    html = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>次日追踪 · T+1</title><style>
:root{{{{
  --red:#d1242f; --green:#1a7f37; --ink:#1f2328; --sub:#656d76;
  --line:#d8dee4; --card:#fff; --accent:#0969da;
}}}}
* {{ box-sizing:border-box; }}
body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;
       margin:0; color:var(--ink); background:linear-gradient(180deg,#f0f4f9 0,#f6f8fa 220px); }}
.header {{ padding:22px 20px 6px; max-width:1600px; margin:0 auto; }}
.header h1 {{ font-size:23px; margin:0 0 6px; letter-spacing:.3px; }}
.header .rule {{ color:var(--sub); font-size:12.5px; line-height:1.7; }}
.nav {{ position:fixed; top:16px; right:18px; z-index:20; display:flex; gap:8px; flex-wrap:wrap; justify-content:flex-end; }}
.nav a {{ background:#fff; color:var(--accent); border:1px solid var(--accent);
          text-decoration:none; padding:8px 12px; border-radius:8px; font-size:12.5px;
          font-weight:600; box-shadow:0 1px 4px rgba(0,0,0,.08); }}
.nav a.on {{ background:var(--accent); color:#fff; }}
.nav a.alt {{ color:var(--red); border-color:var(--red); }}
.cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr));
          gap:12px; max-width:1600px; margin:16px auto; padding:0 20px; }}
.card {{ background:var(--card); border:1px solid var(--line); border-radius:12px;
         padding:14px 16px; box-shadow:0 1px 3px rgba(27,31,36,.06); }}
.card .k {{ color:var(--sub); font-size:12px; }}
.card .v {{ font-size:24px; font-weight:700; margin-top:4px; }}
.wrap {{ max-width:1600px; margin:0 auto; padding:0 20px 40px; overflow-x:auto; }}
table {{ border-collapse:separate; border-spacing:0; white-space:nowrap; font-size:12.5px;
         background:var(--card); border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
th,td {{ border-bottom:1px solid var(--line); border-right:1px solid #eef1f4; padding:7px 10px; text-align:left; }}
th {{ font-weight:600; background:#f6f8fa; }}
.date-row td {{ background:#fff8e6; font-weight:700; font-size:14px; color:#9a6700; }}
.day-stat {{ float:right; font-weight:500; font-size:12px; color:#b08800; }}
tbody tr.data-row:nth-child(even) {{ background:#fafbfc; }}
tbody tr:hover td {{ background:#d0e7ff; }}
td.up {{ color:var(--red); font-weight:600; }}
td.down {{ color:var(--green); font-weight:600; }}
td a {{ color:var(--accent); text-decoration:none; font-weight:600; }}
td a:hover {{ text-decoration:underline; }}
.pager {{ display:flex; gap:10px; justify-content:center; align-items:center; padding:14px 20px 0; flex-wrap:wrap; }}
.pbtn {{ background:#fff; border:1px solid var(--line); border-radius:8px; padding:7px 14px; font-size:13px; cursor:pointer; color:var(--accent); }}
.pbtn:disabled {{ opacity:.45; cursor:default; }}
.pinfo {{ font-size:13px; color:var(--sub); }}
.foot {{ max-width:1600px; margin:0 auto; padding:0 20px 30px; color:var(--sub); font-size:12px; line-height:1.8; }}
.foot a {{ color:var(--accent); text-decoration:none; }}
@media(max-width:640px){{ .header h1{{font-size:19px;}} .card .v{{font-size:20px;}} .nav{{position:static;justify-content:flex-start;padding:10px 16px 0;}} }}
</style></head><body>
<div class="nav">{_nav_html("t1")}</div>
<div class="header"><h1>📅 次日追踪 · T+1 表现</h1>
<div class="rule">以首次入选日为 T，追踪下一交易日（T+1）的开盘 / 午间 / 收盘 / 最高 / 最低表现，
并以入选价为买入基准计算策略收益。收盘后固化，错过的自动回溯补抓。</div></div>
<div class="cards">
<div class="card"><div class="k">已跟踪</div><div class="v">{len(done)}</div></div>
<div class="card"><div class="k">次日平均涨幅</div><div class="v">{avg_close:+.2f}%</div></div>
<div class="card"><div class="k">策略平均收益</div><div class="v">{avg_strat:+.2f}%</div></div>
<div class="card"><div class="k">策略胜率</div><div class="v">{win_rate}%</div></div>
</div>
<div class="wrap"><table id="t1tbl"><thead><tr>{head}</tr></thead><tbody>{chr(10).join(body)}</tbody></table></div>
<div class="pager" id="pager"></div>
<div class="foot">数据由 GitHub Actions 自动生成 · 来源：观察池累计记录</div>
<script>
var tbl=document.getElementById('t1tbl'), PAGE_SIZE=12, curPage=1;
function renderPager(total){{
  var box=document.getElementById('pager');
  if(total<=1){{box.innerHTML='';return;}}
  var h='<button class="pbtn" onclick="goPage(curPage-1)"'+(curPage<=1?' disabled':'')+'>‹ 上一页</button>';
  h+='<span class="pinfo">第 '+curPage+' / '+total+' 页</span>';
  h+='<button class="pbtn" onclick="goPage(curPage+1)"'+(curPage>=total?' disabled':'')+'>下一页 ›</button>';
  box.innerHTML=h;
}}
function goPage(p){{curPage=p;applyFilter();window.scrollTo(0,document.querySelector('.wrap').offsetTop-70);}}
function applyFilter(){{
  var all=Array.prototype.slice.call(tbl.querySelectorAll('tbody tr'));
  var data=[];
  all.forEach(function(tr){{ if(!tr.classList.contains('date-row')) data.push(tr); }});
  all.forEach(function(tr){{tr.style.display='none';}});
  var total=Math.max(1,Math.ceil(data.length/PAGE_SIZE));
  if(curPage>total)curPage=total; if(curPage<1)curPage=1;
  var slice=data.slice((curPage-1)*PAGE_SIZE,curPage*PAGE_SIZE);
  slice.forEach(function(tr){{tr.style.display='';}});
  // 找到当前页第一行在 all 中的位置，向上找最近的 date-row 显示
  if(slice.length){{
    var firstIdx=all.indexOf(slice[0]);
    for(var j=firstIdx;j>=0;j--){{
      if(all[j].classList.contains('date-row')){{ all[j].style.display=''; break; }}
    }}
    // 若切片跨日期，检查每个可见行前面是否有未显示的 date-row
    slice.forEach(function(tr){{
      var k=all.indexOf(tr);
      for(var j=k;j>=0;j--){{
        if(all[j].classList.contains('date-row')){{ if(all[j].style.display==='none') all[j].style.display=''; break; }}
      }}
    }});
  }}
  renderPager(total);
}}
applyFilter();
</script>
{SMART_LINK_JS}
</body></html>"""
    out.write_text(html, encoding="utf-8")
    print(f"[T+1页] 已生成 {out.name}（{len(rows)} 个标的，{len(dates)} 个交易日）")


# ---------------- T+1 次日表现跟踪 ----------------
# 思路：在股票「首次入选日的下一个交易日（T+1）」收盘后，抓取当天 OHLC + 11:30 午间价，
# 以昨收为基准换算涨跌幅，覆盖"上午涨下午跌"的日内路径（不只看收盘）。
# 数据源：腾讯自选股公开行情接口（qt.gtimg.cn 实时 + web.ifzq.gtimg.cn 分时），
# 全部以「元」为单位，无东方财富 push2 的 ×100 单位错位问题，且沙箱连通性更稳。

def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _http_get_json(url, params=None, timeout=6.0, retries=2):
    import time as _t
    last = None
    for attempt in range(retries):
        try:
            r = httpx.get(url, params=params, timeout=timeout,
                          headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
            r.raise_for_status()
            return r.json()
        except Exception as e:
            last = e
            if attempt < retries - 1:
                _t.sleep(1.5 * (attempt + 1))
    print(f"[跟踪] 请求失败 {url}: {last}")
    return None


def _http_get_text(url, timeout=6.0, retries=2):
    """腾讯 qt.gtimg.cn 返回纯文本（v_xxx="1~..."），需按文本解析。"""
    import time as _t
    last = None
    for attempt in range(retries):
        try:
            r = httpx.get(url, timeout=timeout,
                          headers={"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})
            r.raise_for_status()
            return r.text
        except Exception as e:
            last = e
            if attempt < retries - 1:
                _t.sleep(1.5 * (attempt + 1))
    print(f"[跟踪] 请求失败 {url}: {last}")
    return None


def _tx_prefix(code, plate):
    """腾讯行情代码前缀：上交所/科创板用 sh，深交所/北交所用 sz。"""
    p = plate or ""
    if ("上交所" in p) or ("沪" in p) or ("科创" in p):
        return "sh"
    return "sz"  # 深交所、北交所及默认


def _next_trading_day(d):
    """返回 d 之后的第一个交易日（排除周末与法定节假日）。"""
    nd = d
    while True:
        nd = nd + timedelta(days=1)
        if is_trading_day(nd):
            return nd


def _fetch_live(code, plate):
    """腾讯实时行情（qt.gtimg.cn）：现价/最高/最低/今开/昨收，单位均为元。
    返回字段：price 现价, high 最高, low 最低, open 今开, prev_close 昨收,
             suspended 是否停牌（现价和今同时未变且成交量极低时判定）。
    停牌判定：现价==昨收==0 较罕见（退市股已被剔除），更常见是现价==昨收（不动）
    且今开==0；综合判断用「今开==0 且现价==昨收 且成交量<手」。"""
    pre = _tx_prefix(code, plate)
    text = _http_get_text(f"https://qt.gtimg.cn/q={pre}{code}")
    if not text:
        return None
    m = re.search(r'"([^"]*)"', text)
    if not m:
        return None
    f = m.group(1).split("~")
    if len(f) < 35:
        return None
    price = _num(f[3])        # 现价
    prev_close = _num(f[4])   # 昨收（作为 T+1 涨跌幅基准）
    open_p = _num(f[5])        # 今开
    high = _num(f[33])         # 最高
    low = _num(f[34])          # 最低
    volume = _num(f[6])        # 成交量(手)
    # 停牌典型特征：今开==0 且现价==昨收（无交易）
    suspended = (open_p == 0 and price is not None and price == prev_close
                  and (volume is None or volume == 0))
    return {
        "price": price,
        "prev_close": prev_close,
        "open": open_p,
        "high": high if not suspended else prev_close,  # 停牌时无日内波幅，取昨收
        "low": low if not suspended else prev_close,
        "suspended": suspended,
    }


def _snapshot_for_new(m):
    """新股首次入选：优先用腾讯实时价作买入基准（单位可靠、与 T+1/回填同源），
    腾讯不可达时回退妙想最新价（仅兜底，可能略偏）。返回 (入选价, 入选时涨跌幅%)。"""
    code = m.get("代码", "")
    plate = m.get("上市板块", "")
    live = None
    try:
        live = _fetch_live(code, plate)
    except Exception as e:  # 网络等异常，兜底妙想
        print(f"[快照] {code} 腾讯取价异常({type(e).__name__})，回退妙想")
    if live and live.get("price") and live.get("prev_close"):
        price = live["price"]
        prev = live["prev_close"]
        pct = round((price - prev) / prev * 100, 2) if prev else ""
        return price, pct
    # 兜底：妙想最新价（可能略偏，但保证有基准）
    print(f"[快照] {code} 腾讯取价失败，回退妙想最新价")
    return m.get("最新价(元)"), m.get("涨跌幅(%)")


def _fetch_mid_price(code, plate, target):
    """取目标日 11:30 的「原始价格（元）」，涨跌幅在调用处用同一 prev_close 计算，
    从源头避免单位错位。返回价格或 None。
    腾讯分时接口（web.ifzq.gtimg.cn）只返回最近一个交易日的数据；
    本函数仅用于 target == today 的收盘后跟踪，故天然命中目标日。"""
    pre = _tx_prefix(code, plate)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/minute/query?code={pre}{code}"
    d = _http_get_json(url)
    if not d:
        return None
    node = d.get("data", {}).get(f"{pre}{code}", {}).get("data")
    if not isinstance(node, dict):
        return None
    # 交易日校验：仅当接口返回日 == 目标日才采信（防止跨日脏数据）
    if str(node.get("date")) != target.strftime("%Y%m%d"):
        return None
    rows = node.get("data") or []
    best = None
    for row in rows:
        parts = str(row).split()
        if len(parts) < 2:
            continue
        t = parts[0]              # "HHMM"（无冒号）
        if t <= "1130":
            best = _num(parts[1])
    if best is None:
        # 兜底：取 11:30 之后第一条（部分标的午间无独立点）
        for row in rows:
            parts = str(row).split()
            if len(parts) >= 2 and parts[0] >= "1130":
                return _num(parts[1])
        return None
    return best


def _classify_shape(open_p, mid_p, close_p, high_p, low_p):
    try:
        o = float(open_p); c = float(close_p)
        h = float(high_p) if high_p not in (None, "") else None
        l = float(low_p) if low_p not in (None, "") else None
    except (TypeError, ValueError):
        return "数据不足"
    m = None
    try:
        if mid_p not in (None, ""):
            m = float(mid_p)
    except (TypeError, ValueError):
        m = None
    # 上午涨、下午跌（用户核心场景），需要午间数据
    if m is not None and m > 0 and c < m - 0.5:
        return "冲高回落" if (h is not None and h > max(m, c) + 1) else "上午涨下午跌"
    if o > 0.5 and c > o:
        return "高开高走"
    if o > 0.5 and c < o:
        return "高开低走"
    if o < -0.5 and c > o:
        return "低开高走"
    if o < -0.5 and c < o:
        return "低开低走"
    return "震荡收涨" if c >= 0 else "震荡收跌"


def _fetch_day_minutes(code, plate, target):
    """用 day/query 回溯目标日（最近 ~5 交易日）的分时，返回原始价(元)字典：
    open/high/low/close/mid + prev_close(目标日昨收，取前一交易日收盘)。
    分时接口只能取最近几天，故仅对近期错过的 T+1 可补抓；返回 None 表示超窗口/无数据。"""
    pre = _tx_prefix(code, plate)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/day/query?code={pre}{code}"
    d = _http_get_json(url)
    if not d:
        return None
    days = d.get("data", {}).get(f"{pre}{code}", {}).get("data") or []
    if not isinstance(days, list):
        return None
    tgt_s = target.strftime("%Y%m%d")
    for i, day in enumerate(days):
        if not isinstance(day, dict) or day.get("date") != tgt_s:
            continue
        rows = day.get("data") or []
        prices = []
        for row in rows:
            parts = str(row).split()
            if len(parts) < 2:
                continue
            p = _num(parts[1])
            if p is not None:
                prices.append((parts[0], p))
        if not prices:
            return None
        open_p = prices[0][1]
        close_p = prices[-1][1]
        high_p = max(p for _, p in prices)
        low_p = min(p for _, p in prices)
        mid = None
        for t, p in prices:
            if t <= "1130":
                mid = p
        prev_close = None
        if i + 1 < len(days):           # 列表按日期降序，下一项即前一交易日
            nxt = days[i + 1]
            if isinstance(nxt, dict):
                nrows = nxt.get("data") or []
                if nrows:
                    last = str(nrows[-1]).split()
                    if len(last) >= 2:
                        prev_close = _num(last[1])
        return {"open": open_p, "high": high_p, "low": low_p, "close": close_p,
                "mid": mid, "prev_close": prev_close}
    return None


def _apply_t1(ex, target, prev, o, h, l, c, m, status):
    """用统一 prev_close 把原始价换算为涨跌幅并写入 T1 字段，返回形态。"""
    def _pct(v):
        return round((float(v) - prev) / prev * 100, 2) if v is not None else ""
    open_p = _pct(o)
    high_p = _pct(h)
    low_p = _pct(l)
    close_p = _pct(c)
    mid_p = _pct(m)
    shape = _classify_shape(open_p, mid_p, close_p, high_p, low_p)
    ex["次日_跟踪状态"] = status
    ex["次日_跟踪日期"] = target.strftime("%Y-%m-%d")
    ex["次日_开盘涨跌幅"] = open_p
    ex["次日_午间涨跌幅"] = mid_p if mid_p is not None else ""
    ex["次日_收盘涨跌幅"] = close_p
    ex["次日_最高涨跌幅"] = high_p
    ex["次日_最低涨跌幅"] = low_p
    ex["次日_形态"] = shape
    # 策略口径收益：以「入选价」(信号出现时价格) 为买入基准，衡量跟信号买的真实盈亏
    # 而非个股相对昨收的日内表现。c/h/l 为 T+1 日原始价(元)，与入选价同单位。
    entry = _num(ex.get("入选价(元)"))
    if entry:
        def _strat(v):
            return round((float(v) - entry) / entry * 100, 2) if v is not None else ""
        ex["策略收益_次日收盘(%)"] = _strat(c)
        ex["策略收益_次日最高(%)"] = _strat(h)   # 次日盘中最高卖出的最佳情形
        ex["策略收益_次日最低(%)"] = _strat(l)   # 次日盘中最低卖出的回撤情形
    else:
        # 改版前入选的老样本无入选价，留空（不参与策略收益统计）
        ex["策略收益_次日收盘(%)"] = ""
        ex["策略收益_次日最高(%)"] = ""
        ex["策略收益_次日最低(%)"] = ""
    return shape


# 本次运行内 T+1 当天应抓但取数失败的股票（用于 CI ::error:: 告警，避免静默丢失）
T1_FETCH_FAILURES = []

def track_followups(pool, force):
    """对池中每只股票，在其 T+1 日记录次日表现；返回是否有变更。
    - 次日_当前涨跌幅：每次运行实时刷新（仅当 T+1==今天，盘中观察用）。
    - 次日_收盘涨跌幅等收盘字段：仅 T+1 日收盘后(after_close)抓取，标"已跟踪"后冻结；
      --force 不再提前触发（避免盘中实时价被误存为"收盘"）。
    - 错过的 T+1：用 day/query 回溯补抓(最近~5交易日)，标"已补抓"；超窗口才标"已过期"。
    取数失败记入 T1_FETCH_FAILURES 并打印 ::error::，使 CI 运行变红可见。"""
    global T1_FETCH_FAILURES
    T1_FETCH_FAILURES = []
    now = now_shanghai()
    today = now.date()
    after_close = now.time() >= datetime.strptime("15:00", "%H:%M").time()
    changed = False
    # 总时长预算：海外 runner 访问腾讯接口可能很慢，20+ 只股票逐只抓取
    # 若不加总预算，单次 track_followups 可拖 10+ 分钟（15s×3重试×20只=900s），
    # 超过 loop 的 deadline 保护，导致云端运行超长/卡死。预算内尽力抓，超时下轮再补。
    import time as _t
    budget = _t.monotonic() + float(os.environ.get("T1_FETCH_BUDGET", "75"))
    total = len(pool)
    processed = 0
    for key, ex in pool.items():
        processed += 1
        if _t.monotonic() > budget:
            print(f"[跟踪] 已达本轮 T+1 抓取预算，剩余 {total - processed + 1} 只留待下轮补抓")
            break
        # key 为「代码|入选日期」复合键；取数/打印一律用行内的真实代码
        code = ex.get("代码") or (key.split("|")[0] if key else "")
        first_s = (ex.get("首次入选日期") or "").strip()
        if not first_s:
            continue
        try:
            first_d = datetime.strptime(first_s, "%Y-%m-%d").date()
        except Exception:
            continue
        plate = ex.get("上市板块") or ""
        target = _next_trading_day(first_d)
        if target > today:
            continue                      # 还没到 T+1
        # T+1==今天：盘中即可得的字段立即抓取，不必等收盘。
        # 仅「收盘涨跌幅 + 形态」留到收盘后(after_close)固化，避免把盘中实时价误存为"收盘"。
        # 可盘中获取：当前/开盘/最高/最低(实时极值)、午间(11:30后)、跟踪日期、跟踪状态(跟踪中)。
        if target == today:
            if not (ex.get("次日_跟踪日期") or ""):
                ex["次日_跟踪日期"] = target.strftime("%Y-%m-%d")
                changed = True
            live0 = _fetch_live(code, plate)
            if live0 and live0.get("prev_close"):
                prev = live0["prev_close"]
                # 停牌判定仅在开盘后(>=9:30)有效：盘前(9:30前)无成交会被误判为停牌，
                # 此时不应标记为停牌，应跳过、等开盘后再识别真实停牌。
                if live0.get("suspended") and now.time() >= datetime.strptime("09:30", "%H:%M").time():
                    ex["次日_跟踪状态"] = "T+1停牌"
                    ex["次日_形态"] = "停牌无交易"
                    print(f"[停牌] {code} T+1 停牌，已标记（入选日 {first_s}，T+1 {target}）")
                    changed = True
                    continue
                price = live0.get("price")
                o = live0.get("open"); h = live0.get("high"); l = live0.get("low")

                def _p(v):
                    return round((float(v) - prev) / prev * 100, 2) if v is not None else ""
                # 当前涨跌幅：每次刷新（实时）；仅开盘后(>=9:30)抓取，盘前无真实现价不写
                if price and price > 0 and now.time() >= datetime.strptime("09:30", "%H:%M").time():
                    ex["次日_当前涨跌幅"] = _p(price); changed = True
                # 开/高/低同「当前涨跌幅」一样仅开盘后(>=9:30)才写：盘前（云端 cron 9:00
                # 即开跑，早于 9:15 集合竞价）腾讯接口「昨收」已滚到 T 日收盘，但「今开」
                # 仍挂 T 日旧值、「最高/最低」已等于昨收，此时写入会把 T 日数据误标成 T+1
                # （曾出现：开盘=1.29 为 T 日旧开盘、最高/最低恰为 0.0 的污染数据）。
                if now.time() >= datetime.strptime("09:30", "%H:%M").time():
                    # 开盘涨跌幅：9:25 竞价撮合后即固定；「跟踪中」状态每次覆写以自愈
                    # 盘前误写值，已跟踪/已补抓/T+1停牌后冻结（由收盘分支最终固化）
                    if o and o > 0 and (not ex.get("次日_开盘涨跌幅")
                                        or (ex.get("次日_跟踪状态") or "") == "跟踪中"):
                        ex["次日_开盘涨跌幅"] = _p(o); changed = True
                    # 最高/最低涨跌幅：日内实时极值，每次刷新；仅在有效正值时抓
                    if h and h > 0:
                        ex["次日_最高涨跌幅"] = _p(h); changed = True
                    if l and l > 0:
                        ex["次日_最低涨跌幅"] = _p(l); changed = True
                # 午间涨跌幅：11:30 之后可得，抓一次即固化
                if now.time() >= datetime.strptime("11:30", "%H:%M").time() and not ex.get("次日_午间涨跌幅"):
                    m = _fetch_mid_price(code, plate, target)
                    if m is not None:
                        ex["次日_午间涨跌幅"] = _p(m); changed = True
                # 跟踪状态：盘中标记"跟踪中"，收盘后改"已跟踪"（不再空白）
                if (ex.get("次日_跟踪状态") or "") not in ("已跟踪", "已补抓", "T+1停牌"):
                    ex["次日_跟踪状态"] = "跟踪中"; changed = True
        # 已抓过收盘 / 已确认停牌的：不重复处理
        if (ex.get("次日_跟踪状态") or "") in ("已跟踪", "已补抓", "T+1停牌"):
            continue
        if target < today:               # 错过窗口：回溯补抓
            kb = _fetch_day_minutes(code, plate, target)
            if kb and kb.get("prev_close"):
                # 补抓回看也需排除停牌日（分时 OHLC 全部相同 = 无实际成交）
                is_sus_bk = (kb["open"] == kb["close"] == kb["high"] == kb["low"]
                             and kb.get("open") is not None)
                if is_sus_bk:
                    ex["次日_跟踪状态"] = "T+1停牌"
                    ex["次日_跟踪日期"] = target.strftime("%Y-%m-%d")
                    ex["次日_形态"] = "停牌无交易"
                    print(f"[停牌] {code} T+1 停牌(补抓确认)，已标记")
                    changed = True
                    continue
                shape = _apply_t1(ex, target, kb["prev_close"], kb["open"],
                                  kb["high"], kb["low"], kb["close"], kb["mid"], "已补抓")
                ex["次日_当前涨跌幅"] = ex.get("次日_收盘涨跌幅", "")
                changed = True
                print(f"[补抓] {code} T+1 回溯成功: 开{ex['次日_开盘涨跌幅']} 午{ex['次日_午间涨跌幅']} 收{ex['次日_收盘涨跌幅']} 高{ex['次日_最高涨跌幅']} 低{ex['次日_最低涨跌幅']} [{shape}]")
            else:
                if (ex.get("次日_跟踪状态") or "") != "已过期":
                    ex["次日_跟踪状态"] = "已过期"
                    ex["次日_跟踪日期"] = target.strftime("%Y-%m-%d")
                    changed = True
                gap_days = (today - target).days
                hint = "（可能跨长假，day/query 仅保留近 5 个交易日）" if gap_days > 7 else ""
                print(f"::warning::T+1 回溯失败(超回溯窗口): {code} T+1={target} 距今{gap_days}天{hint}")
            continue
        # target == today：仅收盘后(after_close)抓取收盘字段（--force 不再绕过）
        if not after_close:
            continue
        live = _fetch_live(code, plate)
        if live and live.get("suspended"):
            # 停牌日由实时接口确认为停牌，直接标记无需兜底
            ex["次日_跟踪状态"] = "T+1停牌"
            ex["次日_形态"] = "停牌无交易"
            print(f"[停牌] {code} T+1 停牌(收盘后确认)，已标记")
            changed = True
            continue
        if not (live and live.get("prev_close")):
            kb = _fetch_day_minutes(code, plate, target)   # 实时失败，同源兜底
            if kb and kb.get("prev_close"):
                # 兜底成功时检查分时是否停牌（分时无数据或价格无变化）
                is_sus_bk = (kb["open"] == kb["close"] == kb["high"] == kb["low"]
                             and kb.get("open") is not None)
                if is_sus_bk:
                    ex["次日_跟踪状态"] = "T+1停牌"
                    ex["次日_形态"] = "停牌无交易"
                    print(f"[停牌] {code} T+1 停牌(day/query兜底确认)，已标记")
                    changed = True
                    continue
                shape = _apply_t1(ex, target, kb["prev_close"], kb["open"],
                                  kb["high"], kb["low"], kb["close"], kb["mid"], "已跟踪")
                changed = True
                print(f"[跟踪] {code} T+1 已记录(day/query兜底): {ex['次日_开盘涨跌幅']}/{ex['次日_午间涨跌幅']}/{ex['次日_收盘涨跌幅']} [{shape}]")
                continue
            print(f"::error::T+1 取数失败(当日应抓): {code} 取不到昨收/实时行情")
            T1_FETCH_FAILURES.append(code)
            continue
        prev = live["prev_close"]
        mid_price = _fetch_mid_price(code, plate, target)  # 11:30 原始价（元）
        shape = _apply_t1(ex, target, prev, live.get("open"), live.get("high"),
                          live.get("low"), live.get("price"), mid_price, "已跟踪")
        if ex["次日_午间涨跌幅"] == "":
            print(f"::warning::T+1 午间价缺失(其余字段正常): {code}")
        changed = True
        print(f"[跟踪] {code} T+1 已记录: 开{ex['次日_开盘涨跌幅']} 午{ex['次日_午间涨跌幅']} 收{ex['次日_收盘涨跌幅']} 高{ex['次日_最高涨跌幅']} 低{ex['次日_最低涨跌幅']} [{shape}]")
    return changed


def _report_t1_failures():
    """T+1 取数失败的收尾告警：让 CI 运行变红，但不影响已完成的 git 同步。"""
    if T1_FETCH_FAILURES:
        codes = ",".join(T1_FETCH_FAILURES)
        print(f"::error::T+1 跟踪存在 {len(T1_FETCH_FAILURES)} 只当日应抓却取数失败: {codes}")
        sys.exit(1)


def _install_log_tee():
    """把 stdout/stderr 同时写到控制台（若有）与 monitor.log，保证静默运行时仍可查日志。"""
    log_path = WORKSPACE / "monitor.log"
    try:
        # 日志轮转：超过 5MB 时把旧日志改名为 monitor.log.1（仅保留一份备份）
        try:
            if log_path.exists() and log_path.stat().st_size > 5 * 1024 * 1024:
                backup = log_path.with_suffix(".log.1")
                try:
                    if backup.exists():
                        backup.unlink()
                except OSError:
                    pass
                log_path.rename(backup)
        except Exception:
            pass
        _log_f = log_path.open("a", encoding="utf-8")
    except Exception:
        return
    class _Tee:
        def __init__(self, *streams):
            # 静默环境（pythonw / 计划任务）下 sys.stdout/stderr 可能为 None，
            # 过滤掉，保证 tee 只写日志文件也能正常工作。
            self._streams = [s for s in streams if s is not None]
            self.encoding = "utf-8"
            self.errors = "replace"
        def write(self, s):
            for st in self._streams:
                try:
                    st.write(s)
                except Exception:
                    pass
        def flush(self):
            for st in self._streams:
                try:
                    st.flush()
                except Exception:
                    pass
        def isatty(self):
            return False
        def writable(self):
            return True
        def readable(self):
            return False
    sys.stdout = _Tee(sys.stdout, _log_f)
    sys.stderr = _Tee(sys.stderr, _log_f)


def main():
    _install_log_tee()
    print(f"\n--- run {now_shanghai():%Y-%m-%d %H:%M:%S} ---", flush=True)
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="忽略交易时段守卫")
    ap.add_argument("--loop", action="store_true",
                    help="单次运行内循环扫描（云端密集模式，约每2分钟一次）")
    ap.add_argument("--loop-interval", type=int, default=120,
                    help="循环间隔秒（默认120）")
    ap.add_argument("--loop-max-seconds", type=int, default=240,
                    help="单次运行最长持续秒（默认240，须<300避免与下次触发重叠）")
    ap.add_argument("--renew", action="store_true",
                    help="本地续期 EM_API_KEY（扫码一次，自动推送到仓库 Secret）")
    ap.add_argument("--no-push", action="store_true",
                    help="本地镜像模式：云端为主力时，本地只 pull 最新CSV供离线查看，不扫描不推送（避免与云端抢同一文件）")
    args = ap.parse_args()

    global _NO_PUSH
    _NO_PUSH = bool(args.no_push)

    if args.renew:
        cmd_renew()
        return

    if args.no_push:
        # 云端为主力写入时的本地镜像模式：只拉取最新 CSV 供离线查看，
        # 不扫描、不写盘、不推送，彻底避免与云端抢同一文件，也不产生未提交改动卡住 git pull。
        if not git_sync_before():
            print("[跳过] git pull 失败（代理/网络？），本轮镜像同步跳过，下次重试")
        else:
            print("[镜像] 云端为主力，本地仅 git pull 最新观察池，不扫描不推送。")
        return

    if not git_sync_before():
        # 拉取失败直接中止本轮：不 load_master、不扫描、不写盘。
        # 防止「基于旧数据扫描 → _write_pool 把 pull 冲突残留的标记行固化进 CSV」这类污染。
        print("[跳过] git pull 失败，本轮不执行（避免基于旧数据写盘污染观察池），下次运行自动重试")
        return
    pool = load_master()

    if args.loop:
        import time as _time
        interval = max(10, int(args.loop_interval))
        max_sec = min(int(args.loop_max_seconds), 295)
        deadline = _time.monotonic() + max_sec
        iterations = 0
        while _time.monotonic() < deadline:
            try:
                _scan_once(pool, args.force)
                track_followups(pool, args.force)  # 顺带处理 T+1 跟踪（收盘后抓取）
            except (MissingSecret, KeyExpired) as e:
                if isinstance(e, MissingSecret):
                    print(f"[致命] {e}")
                else:
                    _notify_key_expired()
                sys.exit(1)  # 让本次云端运行变红，明确暴露失败
            except Exception as e:
                print(f"[错误] {now_shanghai():%Y-%m-%d %H:%M} 单次迭代失败，跳过: {type(e).__name__}: {e}")
            iterations += 1
            if _time.monotonic() + interval < deadline:
                _time.sleep(interval)
            else:
                break
        _write_pool(pool)
        if _has_data_changes() or args.force:
            render_html(pool)
        else:
            # 收盘后空转：CSV 无实际变化 → 不重渲染 HTML（时间戳不动），工作区干净
            print("[跳过] CSV 数据无变化，HTML 保持原样（避免空转刷屏）")
        render_record_html()  # 入选池页（内容无变化则不会产生 git 提交）
        render_15min_html()   # 15分钟档入选专页
        render_t1_html()      # T+1 次日追踪页
        print(f"[循环结束] 共 {iterations} 次扫描尝试，观察池共 {len(pool)} 只")
        if not git_sync_after():  # 统一 commit+push 一次，与云端互不冲突
            print("::warning::git 同步失败，本次增量保留在本地，下次运行会自动重试")
        _report_t1_failures()
        return

    # 单次模式：先处理 T+1 跟踪（不受交易时段限制，收盘后也可跑），再视情况选股
    track_followups(pool, args.force)
    now = now_shanghai()
    if not args.force and not in_trading_hours(now):
        print(f"[跳过] 当前 {now:%Y-%m-%d %H:%M} 非交易时段，仅处理 T+1 跟踪，不执行选股扫描。")
    else:
        try:
            rows = run_screener()
            print(f"[结果] 本次命中 {len(rows)} 只")
            if rows:
                if FUNDAMENTAL_GATE_ENABLED:
                    rows = _fundamental_gate(rows)
                if rows:
                    _merge_rows(pool, rows, now)
                    # 盘中时点对比记录（与 loop 模式一致）
                    try:
                        record_checkpoint(rows, now, args.force)
                    except Exception as e:
                        print(f"[盘中记录] 本轮记录失败（不影响选股）: {type(e).__name__}: {e}")
        except MissingSecret as e:
            print(f"[致命] {e}")
            sys.exit(1)
        except KeyExpired:
            _notify_key_expired()
            sys.exit(1)
        except Exception as e:
            print(f"[错误] 扫描失败: {type(e).__name__}: {e}")
    _write_pool(pool)
    if _has_data_changes() or args.force:
        render_html(pool)
    else:
        # 收盘后空转：CSV 无实际变化 → 不重渲染 HTML（时间戳不动），工作区干净
        print("[跳过] CSV 数据无变化，HTML 保持原样（避免空转刷屏）")
    render_record_html()  # 入选池页（内容无变化则不会产生 git 提交）
    render_15min_html()   # 15分钟档入选专页
    render_t1_html()      # T+1 次日追踪页
    print(f"[累计] 观察池共 {len(pool)} 只")
    if not git_sync_after():  # 把本地本次扫描合并回仓库，与云端互为补充
        print("::warning::git 同步失败，本次增量保留在本地，下次运行会自动重试")
    _report_t1_failures()


if __name__ == "__main__":
    main()
