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
import random
import stat
import sys
import time as _time
import uuid
import re
from datetime import datetime, timezone, timedelta
from collections import OrderedDict, defaultdict
from pathlib import Path

import httpx  # pip install httpx

# WORKSPACE 跟随脚本自身位置，clone 到任何目录/机器都能用
WORKSPACE = Path(__file__).resolve().parent
OUTPUT_DIR = WORKSPACE / "mx_stocks_screener"
TMP_DIR = OUTPUT_DIR / "_tmp"
MASTER_CSV = OUTPUT_DIR / "观察池_累计.csv"

# ============ 元数据缓存 + 请求节流（防东财风控） ============
# 背景：东财 datacenter(F10) 属非官方网页接口，无 SLA。虽然本项目请求量极小
#   （每刻候选仅 3~4 只、每天 100~150 次，远低于封禁阈值 2000/日），
#   但仍遵守社区安全铁律：串行、随机抖动、完整请求头、Session 复用、缓存降频。
# 持久化：GitHub Actions 每次冷启动内存缓存清空，故把「行业/基本面/MACD」
#   落到仓库内 JSON 文件随 git 提交，跨运行复用，稳态下几乎不再请求东财。
META_CACHE_FILE = OUTPUT_DIR / "_meta_cache.json"

# 模块级共享会话：Keep-Alive 复用连接，避免每次请求新建 TCP/TLS 握手
_HTTP = httpx.Client(
    headers={
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"),
        "Accept": "application/json, text/plain, */*",
    },
    timeout=12.0,
    follow_redirects=True,
)
# 会话级默认头：东财请求需带 Referer（腾讯请求单独覆盖）
_EM_HEADERS = {"Referer": "https://data.eastmoney.com/"}
_TX_HEADERS = {"Referer": "https://gu.qq.com/"}


def _polite_sleep():
    """请求间随机抖动 0.6~1.4s：打散固定间隔，避免被识别为机器人。
    串行调用（无并发）+ 抖动 = 满足东财安全铁律的前两条。"""
    try:
        _time.sleep(0.6 + random.random() * 0.8)
    except Exception:
        pass


def _load_meta_cache():
    """读持久化缓存。结构：{行业:{code:{v,ts}}, 基本面:{code:{ttm,debt,rep,ts}}, MACD:{code:{v,ts}}}"""
    try:
        if META_CACHE_FILE.exists():
            return json.loads(META_CACHE_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[缓存] 读取失败({type(e).__name__})，按空缓存继续")
    return {"行业": {}, "基本面": {}, "MACD": {}}


def _save_meta_cache(cache):
    """写回持久化缓存（随 git 提交，跨 GitHub Actions 运行复用）。best-effort。"""
    try:
        META_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        META_CACHE_FILE.write_text(
            json.dumps(cache, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception as e:
        print(f"[缓存] 写入失败({type(e).__name__})，不影响主流程")


META_CACHE = _load_meta_cache()  # 模块级单例，进程启动时读一次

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
    """key 失效时在仓库开一个去重的续期提醒 Issue。

    云端（有 GITHUB_TOKEN）直接走 REST（内网快、稳定）；本地无 token 才用 gh。
    不依赖任何标签：线上仓库可能没建 key-expiry 标签，带不存在的标签建 Issue 会 422。
    去重纯按标题匹配，避免标签依赖。
    """
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not repo:
        print("[告警] 无法获取 GITHUB_REPOSITORY，跳过创建续期 Issue")
        return
    title = _dedupe_issue_title()
    body = (
        "东方财富 API key 已失效（HTTP 401），选股已暂停。\n\n"
        "请在本机执行：\n"
        "    python screener_monitor.py --renew\n"
        "扫码授权后（约 30 秒），新 key 会自动写入本地并推送到仓库 Secret "
        "（EM_API_KEY），云端下个触发周期自动用上新 key，无需其他操作。"
    )
    token = os.environ.get("GITHUB_TOKEN")
    if token:  # 云端：REST 优先
        headers = {"Authorization": f"Bearer {token}",
                   "Accept": "application/vnd.github+json"}
        try:
            rr = httpx.get(
                f"https://api.github.com/repos/{repo}/issues",
                params={"state": "open", "per_page": 100},
                headers=headers, timeout=20)
            if rr.status_code == 200:
                for it in rr.json():
                    if title in (it.get("title") or ""):
                        print("[告警] 已存在未关闭的续期 Issue，跳过")
                        return
            cr = httpx.post(
                f"https://api.github.com/repos/{repo}/issues", headers=headers,
                json={"title": title, "body": body}, timeout=20)  # 不带标签，避免 422
            if cr.status_code in (200, 201):
                print(f"[告警] REST 创建续期 Issue 成功: {cr.json().get('html_url')}")
            else:
                print(f"[告警] REST 创建 Issue 失败: {cr.status_code} {cr.text[:150]}")
        except Exception as e:
            print(f"[告警] REST 创建 Issue 异常: {type(e).__name__}: {e}")
        return  # 云端有 token 时不落到 gh，避免无谓卡 30 秒
    # 本地兜底：gh（未设 GITHUB_TOKEN 时）
    try:
        import subprocess
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        r = subprocess.run(
            ["gh", "issue", "list", "--repo", repo, "--state", "open", "--json", "title"],
            capture_output=True, text=True, timeout=30, creationflags=creationflags)
        if r.returncode == 0:
            import json as _j
            for it in _j.loads(r.stdout or "[]"):
                if title in (it.get("title") or ""):
                    print("[告警] 已存在未关闭的续期 Issue，跳过重复创建")
                    return
        r2 = subprocess.run(
            ["gh", "issue", "create", "--repo", repo, "--title", title, "--body", body],
            capture_output=True, text=True, timeout=30, creationflags=creationflags)
        if r2.returncode == 0:
            print(f"[告警] 已创建续期 Issue: {r2.stdout.strip()}")
        else:
            print(f"[告警] gh issue create 失败: {r2.stderr.strip()[:200]}")
    except Exception as e:
        print(f"[告警] 创建 Issue 异常: {type(e).__name__}: {e}")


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
    "A股，剔除北交所、科创板、创业板，剔除ST股和退市股，剔除有新规风险的股票，"
    "剔除近三个月有减持计划的股票，剔除未来三个月有解禁的股票，剔除近三个月收到监管函或监管工作函的股票，"
    "剔除最新报告期净利润为负的股票，剔除资产负债率超过70%的股票，"
    "涨跌幅在3%到5%之间，量比大于1.5，换手率在5%到10%之间，总市值在50亿到200亿之间，近20日有涨停"
)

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
]
T1_COLS = [
    "次日_跟踪状态", "次日_跟踪日期",
    "次日_开盘涨跌幅", "次日_午间涨跌幅", "次日_收盘涨跌幅", "次日_当前涨跌幅",
    "次日_最高涨跌幅", "次日_最低涨跌幅", "次日_形态",
    # 策略口径收益：以「入选价」为买入基准（信号出现时价格），而非昨收
    "策略收益_次日收盘(%)", "策略收益_次日最高(%)", "策略收益_次日最低(%)",
]
# 输出列 = MAPPING 中除「仅内部」字段外的所有列 + 冻结快照 + T1 跟踪
# 腾讯批量行情补全列（统一数据源：妙想选股 + 腾讯行情补字段）
_ENRICH_COLS = [
    "基准价(元)", "当前价(元)", "高于基准(%)", "今开(元)", "昨收(元)",
    "最高(元)", "最低(元)", "振幅(%)", "成交额(万)", "涨速(%)",
    "市盈率TTM", "市净率", "流通市值(亿)", "MACD", "所属行业",
]
MASTER_COLS = [m[0] for m in MAPPING if m[0] not in _LIVE_ONLY] + [
    "首次入选日期", "首次入选时间", "入选价(元)", "入选时涨跌幅(%)",
    "入选次数", "入选扫描时间点"
] + T1_COLS + _ENRICH_COLS

# 页面展示名统一映射：CSV 内部列名保持不变（真相源不动），只在表头渲染时映射成统一叫法。
# 目标：同一概念在四个页面叫同一个名字。只改展示层，不碰数据层。
COL_DISPLAY = {
    "当前价(元)": "现价(元)",
    "入选时涨跌幅(%)": "当日涨幅(%)",
    "次日_收盘涨跌幅": "次日收盘(%)",
    "次日_最高涨跌幅": "次日最高(%)",
    "次日_最低涨跌幅": "次日最低(%)",
    "次日_午间涨跌幅": "次日午间(%)",
    "次日_开盘涨跌幅": "次日开盘(%)",
    "次日_当前涨跌幅": "次日当前(%)",
    "次日_收盘价(元)": "次日收盘价(元)",
    "策略收益_次日收盘(%)": "策略收益(%)",
    "策略收益_次日最高(%)": "策略最高(%)",
    "策略收益_次日最低(%)": "策略最低(%)",
    # 时间列统一：首次=入选时刻，全部命中=命中时刻明细
    "首次入选时间": "入选时刻",
    "入选扫描时间点": "命中时刻明细",
    "最近入选时间": "最近时刻",
    "入选时点明细": "命中时刻明细",
    "记录日期": "入选日期",
    "总市值": "总市值(亿)",
    "跟踪日期": "跟踪日期",
}


def disp_col(c):
    """列名 → 统一展示名（未定义映射则原样返回）。"""
    return COL_DISPLAY.get(c, c)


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


# ---------------- 固定 15 分钟快照时刻（18 刻）----------------
# 交易日内的 18 个固定快照时刻：上午 09:30–11:30、下午 13:00–15:00，每 15 分钟一刻。
# 系统只在这些刻抓取；15分钟页面按刻分组展示；飞书每刻推送「本刻命中」。
# 这是整套系统唯一的时刻口径，页面/流水/推送三处共用，避免各行其是。
FIXED_SLOTS = [
    "09:30", "09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
    "13:00", "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00",
]


def floor_to_slot(dt):
    """把任意时刻规整到 <= 它的最近固定刻。
    早于 09:30 → 09:30；午休 11:30–13:00 → 11:30；晚于 15:00 → 15:00。"""
    hm = dt.strftime("%H:%M")
    slot = FIXED_SLOTS[0]
    for s in FIXED_SLOTS:
        if s <= hm:
            slot = s
        else:
            break
    return slot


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
_FUND_CACHE = {}                 # code -> (日期, ttm净利, 负债率, 报告期)  进程内二级缓存

# 财报季度披露窗口（CST）：一季报 4/30、中报 8/31、三季报 10/31、年报 4/30。
# 基本面是季度级慢变量：在下一次披露窗口结束前，同一份报告期数据不会变。
# 缓存命中规则：报告期(rep)未变 → 直接用缓存，不重复请求东财。
_FUND_DISCLOSURE = [(4, 30), (8, 31), (10, 31)]  # 一年内的关键披露截止日


def _fund_epoch(dt):
    """返回当前时间所在的「财报有效报告期序号」：每次披露窗口结束后 +1。
    同一序号内基本面数据视为不变，缓存可放心复用。"""
    y, m, d = dt.year, dt.month, dt.day
    idx = y * 3  # 每年 3 个窗口（把年报并入次年 4/30 处理）
    for mm, dd in _FUND_DISCLOSURE:
        if (m, d) >= (mm, dd):
            idx += 1
    return idx


def _secid(code: str) -> str:
    """6 开头→SH，其余→SZ（本项目 QUERY 已剔除科创板/创业板/北交所）。"""
    code = (code or "").strip()
    return f"{code}.SH" if code.startswith("6") else f"{code}.SZ"


def _fetch_fundamental(code: str):
    """拉取最新 5 期财务，返回 (ttm_netprofit, debt_ratio, report_date)；失败返回 None。
    三级缓存：进程内 _FUND_CACHE → 持久化 META_CACHE（按报告期失效）→ 东财请求。"""
    # 缓存日界统一用北京时间（与全局口径一致），避免 UTC runner 上日界错位 8 小时
    now = now_shanghai()
    today = now.strftime("%Y-%m-%d")
    cached = _FUND_CACHE.get(code)
    if cached and cached[0] == today:
        return cached[1], cached[2], cached[3]

    # 持久化缓存：报告期序号未变即复用（跨 GitHub Actions 运行有效）
    epoch = _fund_epoch(now)
    pf = (META_CACHE.setdefault("基本面", {})).get(code)
    if pf and pf.get("epoch") == epoch and pf.get("rep"):
        val = (pf.get("ttm"), pf.get("debt"), pf["rep"])
        _FUND_CACHE[code] = (today,) + val
        return val

    secid = _secid(code)
    url = ("https://datacenter.eastmoney.com/securities/api/data/v1/get"
           "?reportName=RPT_F10_FINANCE_MAINFINADATA"
           "&columns=SECUCODE,REPORT_DATE,PARENTNETPROFIT,ZCFZL"
           f"&filter=(SECUCODE%3D%22{secid}%22)"
           "&pageNumber=1&pageSize=5&sortTypes=-1&sortColumns=REPORT_DATE")
    _polite_sleep()  # 东财请求前抖动，杜绝突发连击
    try:
        r = _HTTP.get(url, headers=_EM_HEADERS, timeout=12)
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
    rep = f"{y0}-{m0:02d}"
    val = (ttm, debt0, rep)
    _FUND_CACHE[code] = (today,) + val
    META_CACHE.setdefault("基本面", {})[code] = {
        "ttm": ttm, "debt": debt0, "rep": rep, "epoch": epoch, "ts": today,
    }
    return val



# ============ 腾讯批量行情补全（妙想选股 + 腾讯行情）============
TX_FIELDS = {
    "现价(元)": 3, "昨收(元)": 4, "今开(元)": 5, "最高(元)": 33, "最低(元)": 34,
    "成交额(万)": 37, "换手率(%)": 38, "市盈率TTM": 39, "振幅(%)": 43,
    "流通市值(亿)": 44, "总市值(亿)": 45, "市净率": 46, "量比": 49,
    "涨速(%)": 56,  # 腾讯行情字段 56：当日涨速（%）
}

# 写入主 CSV 的新列（腾讯补全）

def tx_tx_prefix(code, plate=""):
    p = plate or ""
    if ("上交所" in p) or ("沪" in p) or ("科创" in p) or str(code).startswith("6"):
        return "sh"
    return "sz"


def tx_fetch_batch(rows, timeout=8.0):
    """一次批量请求补全所有股票行情。返回 {code: {字段: 值}}。
    失败返回空 dict（best-effort，不阻断选股）。"""
    import httpx
    import re
    if not rows:
        return {}
    # 构造批量查询：q=sh600519,sz000001,...
    codes = []
    for r in rows:
        code = str(r.get("代码") or "").strip()
        if not code:
            continue
        c6 = code.zfill(6) if code.isdigit() and len(code) < 6 else code
        codes.append((c6, tx_tx_prefix(c6, r.get("上市板块"))))
    if not codes:
        return {}
    qstr = ",".join(pre + c for c, pre in codes)
    url = f"https://qt.gtimg.cn/q={qstr}"
    try:
        resp = _HTTP.get(url, headers=_TX_HEADERS, timeout=timeout)
        text = resp.text
    except Exception as e:
        print(f"[补全] 腾讯批量请求失败: {type(e).__name__}: {e}")
        return {}
    out = {}
    # 解析每个 v_sh600519="1~贵州茅台~600519~..."
    for m in re.finditer(r'v_(?:sh|sz)(\d{6})="([^"]*)"', text):
        code, payload = m.group(1), m.group(2)
        parts = payload.split("~")
        if len(parts) < 50:
            continue
        d = {}
        for field, idx in TX_FIELDS.items():
            if idx < len(parts):
                d[field] = parts[idx].strip()
        out[code] = d
    print(f"[补全] 腾讯批量返回 {len(out)}/{len(codes)} 只行情")
    return out


def tx_enrich_rows(rows, timeout=8.0):
    """就地补全 rows 的行情字段（妙想池口径）。返回补全只数。"""
    batch = tx_fetch_batch(rows, timeout=timeout)
    n = 0
    for r in rows:
        code = str(r.get("代码") or "").strip()
        c6 = code.zfill(6) if code.isdigit() and len(code) < 6 else code
        d = batch.get(c6)
        if not d:
            continue
        n += 1
        # 只写腾讯独有的补全列；量比/换手/市值等妙想已有字段不覆盖（妙想是选股口径，更权威）
        r["今开(元)"] = d.get("今开(元)", "")
        r["昨收(元)"] = d.get("昨收(元)", "")
        r["最高(元)"] = d.get("最高(元)", "")
        r["最低(元)"] = d.get("最低(元)", "")
        r["振幅(%)"] = d.get("振幅(%)", "")
        r["成交额(万)"] = d.get("成交额(万)", "")
        r["涨速(%)"] = d.get("涨速(%)", "")
        r["市盈率TTM"] = d.get("市盈率TTM", "")
        r["市净率"] = d.get("市净率", "")
        r["流通市值(亿)"] = d.get("流通市值(亿)", "")
        # 高于基准 = (现价 - 今开)/今开 *100
        try:
            price = float(d.get("现价(元)", 0) or 0)
            op = float(d.get("今开(元)", 0) or 0)
            if op > 0:
                r["高于基准(%)"] = f"{(price - op) / op * 100:+.2f}"
                r["基准价(元)"] = f"{op:.2f}"
                r["当前价(元)"] = f"{price:.2f}"
        except (ValueError, TypeError):
            pass
    return n


# ---------------- 补充数据：所属行业 + 日线MACD ----------------
# 数据源：
#   - 所属行业：东财 F10 RPT_F10_BASIC_ORGINFO 的 EM2016 字段（如"食品饮料-饮料-白酒"），
#     无鉴权，与主脚本基本面校验共用 datacenter.eastmoney.com（云端已验证可达）。
#   - 日线MACD：腾讯日K线 web.ifzq.gtimg.cn/.../kline?param=...,day,,,60，
#     自算 EMA12/EMA26 → DIF/DEA → MACD柱（2×(DIF-DEA)），无需鉴权。
# 全部 best-effort：接口异常时留空，不阻断选股；按日缓存避免重复请求。

_INDUSTRY_CACHE = {}   # code -> (日期, 行业字符串)  进程内二级缓存
_MACD_CACHE = {}       # code -> (日期, MACD柱字符串)  进程内二级缓存
_INDUSTRY_TTL_DAYS = 90  # 行业分类年级别稳定，缓存 90 天（远小于分类调整周期）


def _fetch_industry(code):
    """东财 F10 所属行业（EM2016 细分行业）。失败返回 ""。
    三级缓存：进程内 → 持久化(90天) → 东财请求。行业是慢变量，可长期复用。"""
    from datetime import date as _date
    today_dt = now_shanghai().date()
    today = today_dt.strftime("%Y-%m-%d")
    cached = _INDUSTRY_CACHE.get(code)
    if cached and cached[0] == today:
        return cached[1]

    pi = (META_CACHE.setdefault("行业", {})).get(code)
    if pi and pi.get("v") and pi.get("ts"):
        try:
            age = (today_dt - _date.fromisoformat(pi["ts"])).days
            if 0 <= age <= _INDUSTRY_TTL_DAYS:
                _INDUSTRY_CACHE[code] = (today, pi["v"])
                return pi["v"]
        except Exception:
            pass

    secid = _secid(code)
    url = ("https://datacenter.eastmoney.com/securities/api/data/v1/get"
           "?reportName=RPT_F10_BASIC_ORGINFO"
           "&columns=SECUCODE,EM2016"
           f"&filter=(SECUCODE%3D%22{secid}%22)")
    _polite_sleep()  # 东财请求前抖动
    try:
        r = _HTTP.get(url, headers=_EM_HEADERS, timeout=12)
        data = ((r.json().get("result") or {}).get("data")) or []
        ind = (data[0].get("EM2016") or "").strip() if data else ""
    except Exception as e:
        print(f"[行业] {code} 获取失败({type(e).__name__})，留空")
        return ""
    _INDUSTRY_CACHE[code] = (today, ind)
    if ind:
        META_CACHE.setdefault("行业", {})[code] = {"v": ind, "ts": today}
    return ind


def _fetch_macd(code, plate):
    """腾讯日K线自算日线 MACD 柱值。返回带符号字符串（如 '-0.85'），失败返回 ""。"""
    today = now_shanghai().strftime("%Y-%m-%d")
    cached = _MACD_CACHE.get(code)
    if cached and cached[0] == today:
        return cached[1]
    # 持久化缓存：MACD 日线级，同一交易日复用（跨运行有效）
    pm = (META_CACHE.setdefault("MACD", {})).get(code)
    if pm and pm.get("ts") == today and pm.get("v"):
        _MACD_CACHE[code] = (today, pm["v"])
        return pm["v"]

    pre = tx_tx_prefix(code, plate)
    url = f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={pre}{code},day,,,60"
    try:
        r = _HTTP.get(url, headers=_TX_HEADERS, timeout=12)
        day = (((r.json().get("data") or {}).get(f"{pre}{code}") or {}).get("day")) or []
        closes = [float(x[2]) for x in day if len(x) >= 3]
        if len(closes) < 26:
            return ""
        def ema(vals, n):
            k = 2.0 / (n + 1)
            e = vals[0]
            out = [e]
            for v in vals[1:]:
                e = v * k + e * (1 - k)
                out.append(e)
            return out
        dif = [a - b for a, b in zip(ema(closes, 12), ema(closes, 26))]
        dea = ema(dif, 9)
        macd_bar = 2 * (dif[-1] - dea[-1])
        val = f"{macd_bar:+.2f}"
    except Exception as e:
        print(f"[MACD] {code} 计算失败({type(e).__name__})，留空")
        return ""
    _MACD_CACHE[code] = (today, val)
    META_CACHE.setdefault("MACD", {})[code] = {"v": val, "ts": today}
    return val


def enrich_extras(rows):
    """就地为 rows 补全『所属行业』『日线MACD』『涨速』。
    涨速已由 tx_enrich_rows 从腾讯批量行情补齐；本函数负责行业与 MACD。
    best-effort，返回补全行业+MACD 的股票数（用于日志）。"""
    n = 0
    for r in rows:
        code = (r.get("代码") or "").strip()
        if not code:
            continue
        c6 = code.zfill(6) if code.isdigit() and len(code) < 6 else code
        plate = r.get("上市板块", "")
        try:
            ind = _fetch_industry(c6)
            macd = _fetch_macd(c6, plate)
        except Exception as e:
            print(f"[补全] {code} 行业/MACD 异常({type(e).__name__})，跳过")
            continue
        if ind:
            r["所属行业"] = ind
        if macd:
            r["MACD"] = macd
        if ind or macd:
            n += 1
    print(f"[补全] 行业/MACD 补全 {n}/{len(rows)} 只")
    return n


def backfill_extras(pool, force=False):
    """对观察池已有行补填新字段（涨速/所属行业/MACD），供历史数据升级。
    - 默认只补缺失字段的行；force=True 时全部重补。
    - 涨速是实时值，历史行只补一次（首次获得即写入，之后不再刷新，避免污染冻结快照语义）。
    - best-effort，不抛异常。返回补填行数。"""
    rows = list(pool.values())
    targets = [r for r in rows if force or not (r.get("所属行业") or "").strip()
               or not (r.get("MACD") or "").strip() or not (r.get("涨速(%)") or "").strip()]
    if not targets:
        print("[重填] 所有行已有补充字段，无需重填")
        return 0
    print(f"[重填] 开始补填 {len(targets)} 行的 行业/MACD/涨速 ...")
    # 涨速：一次性批量拉腾讯行情（原来逐只请求，10 行=10 次；现在 1 次批量搞定）
    need_speed = [r for r in targets if not (r.get("涨速(%)") or "").strip()]
    speed_map = tx_fetch_batch(need_speed) if need_speed else {}
    n = 0
    for r in targets:
        code = (r.get("代码") or "").strip()
        c6 = code.zfill(6) if code.isdigit() and len(code) < 6 else code
        plate = r.get("上市板块", "")
        changed = False
        try:
            if not (r.get("所属行业") or "").strip():
                ind = _fetch_industry(c6)
                if ind:
                    r["所属行业"] = ind
                    changed = True
            if not (r.get("MACD") or "").strip():
                macd = _fetch_macd(c6, plate)
                if macd:
                    r["MACD"] = macd
                    changed = True
            if not (r.get("涨速(%)") or "").strip():
                spd = speed_map.get(c6, {}).get("涨速(%)", "")
                if spd:
                    r["涨速(%)"] = spd
                    changed = True
        except Exception as e:
            print(f"[重填] {code} 异常({type(e).__name__})，跳过")
            continue
        if changed:
            n += 1
    print(f"[重填] 完成，补填 {n}/{len(targets)} 行")
    return n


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
    # git show 需要仓库相对路径（如 mx_stocks_screener/观察池_累计.csv），不能用文件名
    rel = MASTER_CSV.relative_to(WORKSPACE).as_posix()
    ok, text = _git_out(["show", f"origin/main:{rel}"])
    if not ok or not text:
        return False
    try:
        remote_text = text.lstrip("\ufeff").strip()
        local_text = MASTER_CSV.read_text(encoding="utf-8-sig").lstrip("\ufeff").strip()
    except Exception:
        return False
    if not local_text:
        return False  # 本地空池不放弃（防御）
    return local_text == remote_text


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
    return not _git(["diff", "--quiet", "HEAD", "--", str(MASTER_CSV)])


def _cache_has_changes():
    """缓存文件相对 HEAD 是否有变化（含首次创建的 untracked 文件）。
    用 git status --porcelain 而非 diff —— 后者检测不到未跟踪的新文件。"""
    if not META_CACHE_FILE.exists():
        return False
    rel = META_CACHE_FILE.relative_to(WORKSPACE).as_posix()
    ok, out = _git_out(["status", "--porcelain", "--", rel])
    return ok and bool(out.strip())


def git_sync_after():
    """推送本次增量到远端。push 失败 → pull --rebase → 重推一次；仍失败则 abort rebase 并留本地。"""
    if _NO_PUSH:
        # 本地镜像模式：绝不 commit/push，避免与云端（唯一写入方）抢同一份 CSV
        print("[git] --no-push：跳过 commit/push，仅保留本地镜像（数据以云端为准）")
        return True
    # 元数据缓存先落盘：行业/基本面/MACD 跨 GitHub Actions 冷启动复用，降东财请求频率
    _save_meta_cache(META_CACHE)
    csv_changed = _has_data_changes()
    cache_changed = _cache_has_changes()
    if not csv_changed and not cache_changed:
        # CSV 与缓存均无变化（收盘后 T+1 已跟踪完、无新入选）→ 不提交不推送
        print("[git] 观察池数据与缓存均无变化，跳过 commit/push")
        return True
    if csv_changed and _remote_covers_local():
        # 同分钟双写：云端已在同一分钟推送了相同批次集合（本地无独有数据）→
        # 放弃本地提交、直接对齐远端。仅在 CSV 变化时判断；缓存变化不触发此分支。
        print("[git] 远端已包含本地全部批次（同分钟双写），放弃本地提交，对齐远端")
        _git(["reset", "--hard", "origin/main"])
        return True
    _git(["add", str(MASTER_CSV)])
    # 辅助 CSV（5 份，随主 CSV 一起派生/提交）
    for _n in AUX_CSV_NAMES:
        _p = OUTPUT_DIR / _n
        if _p.exists():
            _git(["add", str(_p)])
    if MASTER_HTML.exists():
        _git(["add", str(MASTER_HTML)])
    # 元数据缓存（行业/基本面/MACD，跨运行复用，降东财请求频率）
    if META_CACHE_FILE.exists():
        _git(["add", str(META_CACHE_FILE)])
    # 3 个辅助页面 HTML
    for _n in ("盘中对比记录.html", "15分钟入选.html", "次日追踪.html"):
        _p = OUTPUT_DIR / _n
        if _p.exists():
            _git(["add", str(_p)])
    if not _git(["commit", "-m", f"local: 更新观察池 {now_shanghai():%Y-%m-%d %H:%M}"]):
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
    # 命中时间点规整到固定 18 刻：无论实际几点触发（cron 可能延迟几分钟），
    # 都归入不晚于它的最近固定刻，保证主 CSV 的时间点只会是 09:30/09:45/…/15:00。
    slot = floor_to_slot(now)
    ts = f"{now.strftime('%Y-%m-%d')} {slot}"
    date = now.strftime("%Y-%m-%d")
    time = slot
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
    MASTER_HTML.parent.mkdir(parents=True, exist_ok=True)
    n = len(HTML_COLS)
    header_cells = "".join(f"<th>{_esc(disp_col(c))}</th>" for c in HTML_COLS)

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
        body_rows.append(f"<tr class='data-row' data-date='{_esc(d)}'>{''.join(cells)}</tr>")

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

    html = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>盘中累计观察池</title>
<style>
:root{{
  --red:#e5352b; --green:#0f9d58; --ink:#1e293b; --sub:#64748b;
  --line:#e5eaf1; --card:#ffffff; --accent:#2563eb; --accent-d:#1d4ed8;
  --bg:#f1f5f9; --nav1:#0b1a33; --nav2:#16294a; --gold:#b45309;
  --shadow:0 1px 2px rgba(15,23,42,.06),0 6px 20px rgba(15,23,42,.05);
  --radius:12px;
}}
*{{box-sizing:border-box}}
html{{-webkit-text-size-adjust:100%}}
body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;
     margin:0;color:var(--ink);background:linear-gradient(180deg,#e8eef6 0,var(--bg) 260px);
     font-size:14px;line-height:1.5;font-variant-numeric:tabular-nums}}
::-webkit-scrollbar{{height:9px;width:9px}}
::-webkit-scrollbar-thumb{{background:#c3cede;border-radius:6px}}
::-webkit-scrollbar-thumb:hover{{background:#9fb0c8}}
::-webkit-scrollbar-track{{background:#eef2f7}}

/* ---------- 顶部导航 ---------- */
.topbar{{position:sticky;top:0;z-index:50;background:linear-gradient(100deg,var(--nav1),var(--nav2));
        box-shadow:0 4px 18px rgba(11,26,51,.28);border-bottom:1px solid rgba(255,255,255,.06)}}
.topbar-in{{max-width:1600px;margin:0 auto;padding:0 20px;display:flex;align-items:center;gap:18px;min-height:56px}}
.brand{{display:flex;align-items:center;gap:9px;color:#fff;font-weight:800;font-size:15px;white-space:nowrap;letter-spacing:.4px}}
.brand .logo{{width:30px;height:30px;border-radius:9px;background:linear-gradient(135deg,#3b82f6,#2563eb);
             display:grid;place-items:center;font-size:15px;box-shadow:0 2px 10px rgba(37,99,235,.55)}}
.brand .tag{{font-size:10px;font-weight:600;color:#93c5fd;background:rgba(147,197,253,.14);
            padding:2px 7px;border-radius:6px;letter-spacing:.5px}}
.nav{{display:flex;gap:6px;flex-wrap:nowrap;overflow-x:auto;margin-right:auto;scrollbar-width:none}}
.nav::-webkit-scrollbar{{display:none}}
.nav a{{display:inline-flex;align-items:center;gap:5px;white-space:nowrap;text-decoration:none;
       color:#cbd8ec;font-size:12.5px;font-weight:600;padding:8px 13px;border-radius:9px;
       border:1px solid transparent;transition:.18s;background:rgba(255,255,255,.05)}}
.nav a:hover{{color:#fff;background:rgba(255,255,255,.13);transform:translateY(-1px)}}
.nav a.on{{color:#fff;background:linear-gradient(135deg,var(--accent),var(--accent-d));
          box-shadow:0 3px 12px rgba(37,99,235,.45)}}
.nav a.alt{{color:#fca5a5;border-color:rgba(229,53,43,.45);background:rgba(229,53,43,.1)}}
.nav a.alt:hover{{color:#fff;background:rgba(229,53,43,.32)}}

/* ---------- 页头 ---------- */
.header{{max-width:1600px;margin:0 auto;padding:22px 20px 4px}}
.header h1{{font-size:23px;margin:0 0 8px;font-weight:800;letter-spacing:.3px}}
.header h1 .em{{color:var(--accent)}}
.header .rule{{color:var(--sub);font-size:12.5px;line-height:1.75;background:var(--card);
              border:1px solid var(--line);border-left:3px solid var(--accent);
              padding:11px 15px;border-radius:0 var(--radius) var(--radius) 0;box-shadow:var(--shadow)}}
.header .rule a{{color:var(--accent);text-decoration:none;font-weight:600}}
.header .rule a:hover{{text-decoration:underline}}

/* ---------- 统计卡片 ---------- */
.cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:14px;
       max-width:1600px;margin:18px auto 4px;padding:0 20px}}
.card{{position:relative;background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
      padding:16px 18px;box-shadow:var(--shadow);overflow:hidden}}
.card::before{{content:"";position:absolute;left:0;top:0;bottom:0;width:4px;
              background:linear-gradient(180deg,#60a5fa,var(--accent))}}
.card:nth-child(2)::before{{background:linear-gradient(180deg,#f87171,var(--red))}}
.card:nth-child(3)::before{{background:linear-gradient(180deg,#34d399,var(--green))}}
.card:nth-child(4)::before{{background:linear-gradient(180deg,#fbbf24,var(--gold))}}
.card .k{{color:var(--sub);font-size:12px;font-weight:600}}
.card .v{{font-size:26px;font-weight:800;margin-top:5px;letter-spacing:-.5px}}
.card.hl .v{{color:var(--red)}}

/* ---------- 工具栏 ---------- */
.toolbar,.dates{{max-width:1600px;margin:0 auto 12px;padding:0 20px;display:flex;gap:10px;flex-wrap:wrap;align-items:center}}
.toolbar{{margin-top:16px}}
.toolbar input{{flex:1;min-width:220px;padding:10px 14px;border:1px solid var(--line);border-radius:10px;
               font-size:13px;background:var(--card);box-shadow:var(--shadow);outline:none;transition:.18s}}
.toolbar input:focus{{border-color:var(--accent);box-shadow:0 0 0 3px rgba(37,99,235,.14)}}
/* ---------- 表格 ---------- */
.wrap{{max-width:1600px;margin:0 auto;padding:0 20px 8px;overflow-x:auto}}
table{{border-collapse:separate;border-spacing:0;white-space:nowrap;font-size:12.5px;
      background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
      overflow:hidden;box-shadow:var(--shadow)}}
th,td{{border-bottom:1px solid var(--line);border-right:1px solid #f0f3f8;padding:8px 11px;text-align:left}}
th{{font-weight:700;background:#f7f9fc;color:#334155}}
thead th{{position:sticky;top:0;z-index:3}}
th:last-child,td:last-child{{border-right:none}}
.group-row th{{text-align:center;font-size:11.5px;letter-spacing:1.5px;padding:9px 10px;color:#fff}}
.head-row th{{font-size:11px;color:#475569;padding:7px 10px;background:#eef2f8}}
/* 分组表头配色（浅底深字，协调统一） */
.pg-base{{background:#e8edf4!important;color:#334155!important}}
.pg-stat{{background:#efe9fb!important;color:#6d28d9!important}}
.pg-price{{background:#e4f0ff!important;color:#1d4ed8!important}}
.pg-t1{{background:#fff0df!important;color:#b45309!important}}
.pg-money{{background:#fce8f3!important;color:#be185d!important}}
.pg-vol{{background:#e3f6ec!important;color:#15803d!important}}
.pg-elas{{background:#fdf5d6!important;color:#a16207!important}}
.pg-trend{{background:#fdeaea!important;color:#b91c1c!important}}
.pg-theme{{background:#e9ecff!important;color:#4338ca!important}}
.pg-val{{background:#edf0f4!important;color:#475569!important}}
tr.group-row th{{color:inherit}}
tr.group-row th.pg-base{{color:#334155}}tr.group-row th.pg-stat{{color:#6d28d9}}
tr.group-row th.pg-price{{color:#1d4ed8}}tr.group-row th.pg-t1{{color:#b45309}}
tr.group-row th.pg-money{{color:#be185d}}tr.group-row th.pg-vol{{color:#15803d}}
tr.group-row th.pg-elas{{color:#a16207}}tr.group-row th.pg-trend{{color:#b91c1c}}
tr.group-row th.pg-theme{{color:#4338ca}}tr.group-row th.pg-val{{color:#475569}}
.date-row td{{background:linear-gradient(90deg,#eef4ff,#f7faff);font-weight:800;font-size:13px;
             color:#1e40af;padding:10px 12px;border-top:2px solid #bfd4f5}}
.cal{{margin-right:5px}}
.day-stat{{float:right;font-weight:600;font-size:11.5px;color:#64748b}}
tbody tr.data-row:nth-child(even){{background:#fafbfd}}
tbody tr.data-row:hover td,tbody tr:hover td{{background:#e3f0ff}}
tr.data-row{{cursor:pointer}}
tr.selected td,tbody tr.selected:hover td{{background:var(--accent)!important;color:#fff!important;font-weight:700}}
tr.selected td a{{color:#fff!important}}
td a{{color:var(--accent);text-decoration:none;font-weight:700}}
td a:hover{{text-decoration:underline}}
td.up,.up{{color:var(--red);font-weight:700}}
td.down,.down{{color:var(--green);font-weight:700}}
.badge{{display:inline-block;min-width:22px;text-align:center;background:#efe9fb;color:#6d28d9;
       border-radius:10px;padding:1px 8px;font-size:11px;font-weight:800}}
.status{{display:inline-block;border-radius:6px;padding:2px 8px;font-size:11px;font-weight:700}}
.st-done{{background:#e3f6ec;color:#15803d}}.st-ing{{background:#e4f0ff;color:#1d4ed8}}
.st-stop{{background:#fdf5d6;color:#a16207}}.st-exp{{background:#edf0f4;color:#57606a}}
.tp-cell{{min-width:340px;max-width:620px;white-space:normal;line-height:1.6}}
.tp{{display:inline-block;background:#eef4ff;color:#1d4ed8;border:1px solid #d6e6ff;
    border-radius:5px;padding:0 6px;margin:1px 3px 1px 0;font-size:10.5px;font-weight:600}}

/* ---------- 分页 ---------- */
.pager{{max-width:1600px;margin:0 auto;padding:16px 20px 6px;display:flex;gap:12px;
       justify-content:center;align-items:center;flex-wrap:wrap}}
.pbtn{{background:var(--card);border:1px solid var(--line);border-radius:9px;padding:8px 16px;
      font-size:13px;cursor:pointer;color:var(--accent);font-weight:700;box-shadow:var(--shadow);transition:.16s}}
.pbtn:hover:not(:disabled){{background:var(--accent);color:#fff}}
.pbtn:disabled{{opacity:.45;cursor:default}}
.pinfo{{font-size:13px;color:var(--sub);font-weight:600}}

/* ---------- 页脚 ---------- */
.foot{{max-width:1600px;margin:14px auto 0;padding:16px 20px 34px;color:var(--sub);font-size:12px;line-height:1.9;
      border-top:1px solid var(--line)}}
.foot a{{color:var(--accent);text-decoration:none;font-weight:600}}
.foot a:hover{{text-decoration:underline}}

/* ---------- 响应式 ---------- */
@media(max-width:720px){{
  .topbar-in{{flex-wrap:wrap;gap:8px;padding:8px 14px;min-height:auto}}
  .brand{{font-size:13px}}.brand .tag{{display:none}}
  .nav{{width:100%;margin-left:0}}
  .header{{padding:18px 14px 4px}}.header h1{{font-size:19px}}
  .cards,.toolbar,.dates,.wrap,.pager,.foot{{padding-left:14px;padding-right:14px}}
  .card .v{{font-size:22px}}
}}
</style>
</head>
<body>
<div class="topbar"><div class="topbar-in"><nav class="nav"><a href="./" class="on" data-home>📋 总记录</a><a href="盘中对比记录.html">🏆 入选池</a><a href="15分钟入选.html">⏱ 15分钟</a><a href="次日追踪.html">📅 次日追踪</a><a class="alt" href="盘中命中明细_流水.csv">📄 命中流水</a></nav></div></div>
<div class="header">
  <h1>📋 <span class="em">总记录</span> · 盘中累计观察池</h1>
  <div class="rule">自动生成，最新更新 {now_shanghai():%Y-%m-%d %H:%M} · 完整历史见
  <a href="观察池_累计.csv">观察池_累计.csv</a>（Excel 打开按列对齐）或入选池页。</div>
</div>
<div class="toolbar"><input id="q" placeholder="🔍 搜索代码 / 名称 / 板块 / 日期…"></div>
<div class="wrap"><table>
{chr(10).join(body_rows)}
</table></div>
<script>
(function(){{
  var tbl = document.getElementById('tbl') || document.getElementById('t1tbl');
  if(!tbl) return;
  var qInput = document.getElementById('q');
  var all = Array.prototype.slice.call(tbl.querySelectorAll('tbody tr'));
  var PAGE_SIZE = 12, curPage = 1;
  var cur = null;
  all.forEach(function(tr){{
    if(tr.classList.contains('date-row')){{
      var m = (tr.textContent||'').match(/\d{{4}}-\d{{2}}-\d{{2}}/);
      if(m) cur = m[0];
    }} else if(tr.classList.contains('data-row')){{
      if(!tr.getAttribute('data-date') && cur) tr.setAttribute('data-date', cur);
    }}
  }});
  function showRows(slice){{
    all.forEach(function(tr){{ tr.style.display='none'; }});
    var showIdx = {{}};
    slice.forEach(function(tr){{ showIdx[all.indexOf(tr)] = 1; tr.style.display=''; }});
    Object.keys(showIdx).forEach(function(k){{
      var i = parseInt(k,10);
      for(var j=i-1;j>=0;j--){{
        var c = all[j];
        if(c.classList.contains('date-row') || c.classList.contains('head-row')){{
          c.style.display='';
        }} else if(c.classList.contains('data-row')){{
          break;
        }}
      }}
    }});
  }}
  var TOTAL = 0;
  function renderPager(total){{
    var box = document.getElementById('pager');
    if(!box) return;
    if(total<=1){{ box.innerHTML=''; return; }}
    box.innerHTML =
      '<button class="pbtn" id="_prev"'+(curPage<=1?' disabled':'')+'>‹ 上一页</button>'+
      '<span class="pinfo">第 '+curPage+' / '+total+' 页 · 共 '+TOTAL+' 条</span>'+
      '<button class="pbtn" id="_next"'+(curPage>=total?' disabled':'')+'>下一页 ›</button>';
    var prev=document.getElementById('_prev'), next=document.getElementById('_next');
    if(prev) prev.onclick=function(){{ goPage(curPage-1); }};
    if(next) next.onclick=function(){{ goPage(curPage+1); }};
  }}
  function goPage(p){{
    curPage=p; applyFilter();
    var wrap=document.querySelector('.wrap');
    if(wrap) window.scrollTo(0, wrap.offsetTop-70);
  }}
  function applyFilter(){{
    var v = (qInput?qInput.value:'').trim().toLowerCase();
    var shown = [];
    all.forEach(function(tr){{
      if(!tr.classList.contains('data-row')) return;
      var hay = (tr.textContent||'').toLowerCase() + ' ' + (tr.getAttribute('data-date')||'');
      if(!v || hay.indexOf(v)>-1) shown.push(tr);
    }});
    TOTAL = shown.length;
    var total = Math.max(1, Math.ceil(shown.length/PAGE_SIZE));
    if(curPage>total) curPage=total;
    if(curPage<1) curPage=1;
    var slice = shown.slice((curPage-1)*PAGE_SIZE, curPage*PAGE_SIZE);
    showRows(slice);
    renderPager(total);
  }}
  if(qInput) qInput.addEventListener('input', function(){{ curPage=1; applyFilter(); }});
  applyFilter();
}})();
</script>
<div class="foot">数据由 GitHub Actions 自动生成 ·
<a href="盘中对比记录.html">入选池</a> · <a href="15分钟入选.html">15分钟入选</a> ·
<a href="次日追踪.html">次日追踪</a> · <a href="盘中命中明细_流水.csv">命中流水</a></div>
<script>
(function(){{
  var ua = navigator.userAgent || '';
  var mobile = /Android|webOS|iPhone|iPad|iPod|BlackBerry|Windows Phone|Mobile|Silk/i.test(ua);
  document.querySelectorAll('a[href*="eastmoney.com"]').forEach(function(a){{
    var href = a.getAttribute('href') || '';
    var m = href.match(/quote\.eastmoney\.com\/(sh|sz)(\d{{6}})\.html/);
    if(!m) return;
    var mk = m[1], code = m[2];
    a.href = mobile
      ? 'https://wap.eastmoney.com/quote/stock/' + (mk === 'sh' ? '1' : '0') + '.' + code + '.html'
      : 'https://quote.eastmoney.com/' + mk + code + '.html';
    a.setAttribute('title', mobile ? '东方财富手机版行情' : '东方财富电脑版行情');
  }});
}})();
</script>
<script>
(function(){{
  if(location.protocol === 'file:'){{
    document.querySelectorAll('a[data-home]').forEach(function(a){{ a.href='观察池_累计.html'; }});
  }}
}})();
</script>
</body>
</html>
"""
    MASTER_HTML.write_text(html, encoding="utf-8")




# ============ 辅助页面自动生成（入选池 / 15分钟 / 次日追踪）============
# 从主 CSV 渲染 3 个辅助页的 tbody，复用现有 HTML 骨架（样式/表头/导航/JS 不变）。
# 由 main() 在数据变化时调用，与主页面一起 git 提交。
AUX_DASH = "—"


def aux_esc(v):
    import html
    return html.escape("" if v is None else str(v), quote=False)


def aux_num_class(v):
    """返回涨跌 CSS class：正数 up(红) 负数 down(绿) 空/0 空。"""
    s = str(v or "").strip().replace("%", "").replace("+", "")
    if not s:
        return ""
    try:
        f = float(s)
    except ValueError:
        return ""
    return "up" if f > 0 else ("down" if f < 0 else "")


def aux_num_cell(v, suffix=""):
    """带涨跌配色的数值单元格。"""
    txt = aux_esc(v) if (v not in (None, "")) else AUX_DASH
    if suffix and v not in (None, ""):
        txt += suffix
    c = aux_num_class(v)
    return f'<td class="{c}">{txt}</td>' if c else f"<td>{txt}</td>"


def aux_plain(v):
    s = "" if v is None else str(v).strip()
    return AUX_DASH if s == "" else aux_esc(s)


def aux_hhmm(v):
    """时间显示：有日期分组的页面行内只写 HH:MM，不重复日期。
    支持单值 '2026-12-01 09:30:00'、'09:30'，以及分号/空格分隔的时刻列表。"""
    s = "" if v is None else str(v).strip()
    if not s:
        return AUX_DASH
    # 从串里抓所有 HH:MM（可能带秒），只保留时刻部分
    times = re.findall(r"(\d{1,2}:\d{2})(?::\d{2})?", s)
    if not times:
        return aux_esc(s)
    # 规整成两位小时
    times = [f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}" for t in times]
    return aux_esc(";".join(times))


def aux_load_rows():
    if not MASTER_CSV.exists():
        return []
    with MASTER_CSV.open(encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def aux_sort_rows(rows):
    return sorted(rows, key=lambda r: (r.get("首次入选日期") or "",
                                       r.get("首次入选时间") or "",
                                       r.get("代码") or ""))


def aux_all_dates(rows):
    """返回按时间正序的去重日期列表。"""
    seen = []
    for r in rows:
        d = (r.get("首次入选日期") or "").strip() or "未知日期"
        if d not in seen:
            seen.append(d)
    return sorted(seen)


def aux_norm_code(code):
    """把主 CSV 的纯数字代码补齐到 6 位（2594 → 002594），与原页面/东财链接一致。"""
    c = (code or "").strip()
    return c.zfill(6) if c.isdigit() and len(c) < 6 else c


def aux_quote_link(code, name):
    code = aux_norm_code(code)
    name = name or code or AUX_DASH
    if not code:
        return f"<td>{aux_esc(name)}</td>"
    pre = "sh" if code.startswith(("6", "9")) else ("sz" if code.startswith(("0", "2", "3")) else "")
    if not pre:
        return f"<td>{aux_esc(name)}</td>"
    href = f"https://quote.eastmoney.com/{pre}{code}.html"
    return f'<td><a href="{href}" target="_blank" rel="noopener">{aux_esc(name)}</a></td>'


def aux_date_row(datespan, label, col_count, extra=""):
    return (f'<tr class="date-row" data-date="{aux_esc(label)}"><td colspan="{col_count}">'
            f'<span class="cal">📅</span> {aux_esc(label)}'
            f'{f"<span class=day-stat>{extra}</span>" if extra else ""}</td></tr>')


def aux_head_row(cols):
    return '<tr class="head-row">' + "".join(f"<th>{aux_esc(c)}</th>" for c in cols) + "</tr>"


# ---------------- 入选池（盘中对比记录）----------------
# 33 列：代码/名称/板块/记录日期/入选次数/首次时间/最近时间/时点明细/
# 现价/当日涨幅/对比基准/基准价/高于基准/次日收盘/次日收盘价/次日最高/策略收益/跟踪状态/
# 主力净流入/主力净占比/量比/换手率/成交额/振幅/涨速/MACD/15分MACD/
# 所属行业/题材/市盈率/市净率/流通市值/总市值


def aux_render_compare(rows):
    COLS = 33
    out = []
    for d in aux_all_dates(rows):
        day = [r for r in rows if ((r.get("首次入选日期") or "").strip() or "未知日期") == d]
        out.append(aux_date_row(d, d, COLS, f"{len(day)} 只"))
        for r in day:
            cells = []
            cells.append(f"<td>{aux_norm_code(r.get('代码'))}</td>")
            cells.append(aux_quote_link(r.get("代码"), r.get("名称")))
            cells.append(f"<td>{aux_plain(r.get('上市板块'))}</td>")
            cells.append(f"<td>{aux_plain(r.get('首次入选日期'))}</td>")
            cells.append(f"<td>{aux_plain(r.get('入选次数'))}</td>")
            # 时间列：有日期分组，行内只写时刻（不重复日期）
            cells.append(f"<td>{aux_hhmm(r.get('首次入选时间'))}</td>")
            pts = [p for p in (r.get("入选扫描时间点") or "").split(";") if p.strip()]
            recent = pts[-1] if pts else AUX_DASH
            cells.append(f"<td>{aux_hhmm(recent)}</td>")
            cells.append(f'<td class="tp-cell">' +
                         "".join(f'<span class="tp">{aux_hhmm(p.strip())}</span>' for p in pts) +
                         "</td>")
            # 价格：现价用腾讯补全的当前价，当日涨幅用入选时涨跌幅（冻结快照）
            cells.append(aux_num_cell(r.get("当前价(元)") or r.get("入选价(元)")))
            cells.append(aux_num_cell(r.get("入选时涨跌幅(%)"), "%"))
            cells.append(f"<td>开盘价</td>")           # 对比基准
            cells.append(aux_num_cell(r.get("基准价(元)")))      # 基准价（腾讯今开）
            cells.append(aux_num_cell(r.get("高于基准(%)"), "%"))  # 高于基准
            # 次日表现
            cells.append(aux_num_cell(r.get("次日_收盘涨跌幅"), "%"))
            cells.append(aux_num_cell(r.get("次日_收盘价(元)")))
            cells.append(aux_num_cell(r.get("次日_最高涨跌幅"), "%"))
            cells.append(aux_num_cell(r.get("策略收益_次日收盘(%)"), "%"))
            cells.append(f"<td>{aux_plain(r.get('次日_跟踪状态'))}</td>")
            # 资金（腾讯批量接口无主力资金字段 → —）
            cells.append(f"<td>{AUX_DASH}</td>")
            cells.append(f"<td>{AUX_DASH}</td>")
            # 量能（腾讯补全）
            cells.append(f"<td>{aux_plain(r.get('量比'))}</td>")
            cells.append(f"<td>{aux_plain(r.get('换手率(%)'))}</td>")
            cells.append(f"<td>{aux_plain(r.get('成交额(万)'))}</td>")
            # 弹性（振幅、涨速均由腾讯补全）
            cells.append(aux_num_cell(r.get("振幅(%)"), "%"))
            cells.append(aux_num_cell(r.get("涨速(%)"), "%"))
            # 趋势（日线MACD 由腾讯日K线自算；15分钟MACD 暂无稳定源 → —）
            cells.append(aux_num_cell(r.get("MACD")))
            cells.append(f"<td>{AUX_DASH}</td>")
            # 题材（所属行业由东财 F10 补全；概念题材暂无稳定源 → —）
            cells.append(f"<td>{aux_plain(r.get('所属行业'))}</td>")
            cells.append(f"<td>{AUX_DASH}</td>")
            # 估值（腾讯补全：市盈率/市净率/流通市值；总市值妙想有）
            cells.append(f"<td>{aux_plain(r.get('市盈率TTM'))}</td>")
            cells.append(f"<td>{aux_plain(r.get('市净率'))}</td>")
            cells.append(f"<td>{aux_plain(r.get('流通市值(亿)'))}</td>")
            cells.append(f"<td>{aux_plain(r.get('总市值'))}</td>")
            assert len(cells) == COLS, f"入选池列数错误 {len(cells)} != {COLS}"
            out.append(f'<tr class="data-row" data-date="{aux_esc(d)}">' + "".join(cells) + "</tr>")
    return "\n".join(out)


# ---------------- 15分钟入选 ----------------
# 13 列：代码/名称/记录日期/入选次数/时点明细/最近入选时间/现价/当日涨幅/基准/基准价/高于基准/行业/题材


def aux_render_15min(rows):
    """固定 18 刻快照视图：按日期 → 固定刻分组，每刻列出该刻命中的股票。

    数据源仍是主 CSV；「入选扫描时间点」里只会出现 18 个固定刻（抓取时已规整）。
    这里按 FIXED_SLOTS 顺序逐刻扫描，某刻无命中则不显示该刻分组。
    """
    COLS = 11
    # 日期 → 时刻 → 该刻命中的行
    out = []
    for d in aux_all_dates(rows):
        day = [r for r in rows if ((r.get("首次入选日期") or "").strip() or "未知日期") == d]
        # 收集本日所有命中，按固定刻归桶
        slot_rows = {s: [] for s in FIXED_SLOTS}
        for r in day:
            pts = []
            for p in (r.get("入选扫描时间点") or "").split(";"):
                p = p.strip()
                if not p:
                    continue
                # 时间点形如 "2026-12-01 09:30" 或 "09:30"，取 HH:MM
                hm = p[-5:] if len(p) >= 5 else p
                if hm in slot_rows:
                    pts.append(hm)
            for s in set(pts):
                slot_rows[s].append(r)
        day_total = sum(len(v) for v in slot_rows.values())
        out.append(aux_date_row(d, d, COLS, f"{day_total} 只命中"))
        for s in FIXED_SLOTS:
            bucket = slot_rows[s]
            if not bucket:
                continue
            # 时刻分组行：复用 date-row 样式，展示固定刻 + 命中数
            out.append(
                f'<tr class="date-row slot-row" data-date="{aux_esc(d)}">'
                f'<td colspan="{COLS}"><span class="cal">⏱</span> {aux_esc(s)}'
                f'<span class="day-stat">{len(bucket)} 只命中</span></td></tr>'
            )
            for r in bucket:
                cells = []
                cells.append(f"<td>{aux_norm_code(r.get('代码'))}</td>")
                cells.append(aux_quote_link(r.get("代码"), r.get("名称")))
                cells.append(aux_num_cell(r.get("当前价(元)") or r.get("入选价(元)")))
                cells.append(aux_num_cell(r.get("入选时涨跌幅(%)"), "%"))
                cells.append(aux_num_cell(r.get("振幅(%)"), "%"))
                cells.append(aux_num_cell(r.get("涨速(%)"), "%"))
                cells.append(f"<td>开盘价</td>")
                cells.append(aux_num_cell(r.get("基准价(元)")))       # 基准价（腾讯今开）
                cells.append(aux_num_cell(r.get("高于基准(%)"), "%"))  # 高于基准
                cells.append(f"<td>{aux_plain(r.get('所属行业'))}</td>")  # 行业（东财 F10）
                cells.append(f"<td>{AUX_DASH}</td>")            # 题材（暂无稳定源）
                assert len(cells) == COLS, f"15分钟列数错误 {len(cells)} != {COLS}"
                out.append(f'<tr class="data-row" data-date="{aux_esc(d)}">' + "".join(cells) + "</tr>")
    return "\n".join(out)


# ---------------- 次日追踪 ----------------
# 16 列：代码/名称/入选价/入选涨幅/跟踪日期/跟踪状态/开盘/午间/收盘/收盘价/最高/最低/形态/策略收盘/策略最高/策略最低


def aux_render_t1(rows):
    COLS = 16
    # 只保留有 T+1 跟踪数据的行
    t1 = [r for r in rows if (r.get("次日_跟踪状态") or "").strip()
          or (r.get("次日_收盘涨跌幅") or "").strip()]
    out = []
    # 按跟踪日期分组
    groups = {}
    for r in t1:
        d = (r.get("次日_跟踪日期") or "").strip() or "待跟踪"
        groups.setdefault(d, []).append(r)
    for d in sorted(groups):
        day = groups[d]
        out.append(aux_date_row(d, d, COLS, f"{len(day)} 只"))
        for r in day:
            cells = []
            cells.append(f"<td>{aux_norm_code(r.get('代码'))}</td>")
            cells.append(aux_quote_link(r.get("代码"), r.get("名称")))
            cells.append(f"<td>{aux_plain(r.get('入选价(元)'))}</td>")
            cells.append(aux_num_cell(r.get("入选时涨跌幅(%)"), "%"))
            cells.append(f"<td>{aux_plain(r.get('次日_跟踪日期'))}</td>")
            cells.append(f"<td>{aux_plain(r.get('次日_跟踪状态'))}</td>")
            cells.append(aux_num_cell(r.get("次日_开盘涨跌幅"), "%"))
            cells.append(aux_num_cell(r.get("次日_午间涨跌幅"), "%"))
            cells.append(aux_num_cell(r.get("次日_收盘涨跌幅"), "%"))
            cells.append(f"<td>{aux_plain(r.get('次日_收盘价(元)'))}</td>")
            cells.append(aux_num_cell(r.get("次日_最高涨跌幅"), "%"))
            cells.append(aux_num_cell(r.get("次日_最低涨跌幅"), "%"))
            cells.append(f"<td>{aux_plain(r.get('次日_形态'))}</td>")
            cells.append(aux_num_cell(r.get("策略收益_次日收盘(%)"), "%"))
            cells.append(aux_num_cell(r.get("策略收益_次日最高(%)"), "%"))
            cells.append(aux_num_cell(r.get("策略收益_次日最低(%)"), "%"))
            assert len(cells) == COLS, f"次日追踪列数错误 {len(cells)} != {COLS}"
            out.append(f'<tr class="data-row" data-date="{aux_esc(d)}">' + "".join(cells) + "</tr>")
    return "\n".join(out)


def aux_update_stats(html, rows):
    """重算次日追踪顶部的 4 个统计卡片。"""
    t1 = [r for r in rows if (r.get("次日_跟踪状态") or "").strip()
          or (r.get("次日_收盘涨跌幅") or "").strip()]
    done = [r for r in t1 if r.get("次日_跟踪状态") in ("已跟踪", "已补抓")]
    def vals(key):
        out = []
        for r in done:
            s = str(r.get(key) or "").strip()
            if s:
                try:
                    out.append(float(s))
                except ValueError:
                    pass
        return out
    closes = vals("次日_收盘涨跌幅")
    strats = vals("策略收益_次日收盘(%)")
    avg_close = sum(closes) / len(closes) if closes else 0
    avg_strat = sum(strats) / len(strats) if strats else 0
    win = (sum(1 for x in strats if x > 0) / len(strats) * 100) if strats else 0
    stats = {
        "已跟踪": str(len(done)),
        "次日平均涨幅": f"{avg_close:+.2f}%",
        "策略平均收益": f"{avg_strat:+.2f}%",
        "策略胜率": f"{win:.1f}%",
    }
    for k, v in stats.items():
        # 匹配 <div class="k">K</div><div class="v">任意</div>
        pat = re.compile(r'(<div class="k">' + re.escape(k) + r'</div>\s*<div class="v">)[^<]*(</div>)')
        html = pat.sub(lambda m: m.group(1) + v + m.group(2), html, count=1)
    return html




# ============ 辅助 CSV 派生（统一用主 CSV 妙想池）============
# 从 观察池_累计.csv 确定性派生 5 份 CSV，全部随主脚本自动更新。
AUX_CSV_NAMES = [
    "盘中命中明细_流水.csv", "15分钟入选_流水.csv", "盘中对比记录_累计.csv",
    "次日追踪.csv", "数据统计_每日汇总.csv",
]

FLOW_COLS = ["记录日期", "触发时间", "检测档位", "对比基准", "基准价(元)",
             "代码", "名称", "当日涨幅(%)", "当前价(元)", "高于基准(%)"]

COMPARE_COLS = [
    "代码", "名称", "上市板块", "记录日期", "入选次数", "首次入选时间", "最近入选时间", "入选时点明细",
    "当前价(元)", "当日涨幅(%)", "对比基准", "基准价(元)", "高于基准(%)",
    "量比", "换手率(%)", "成交额(万)", "振幅(%)", "涨速(%)",
    "主力净流入(万)", "主力净占比(%)", "MACD", "15分钟MACD",
    "所属行业", "概念题材", "市盈率TTM", "市净率", "流通市值(亿)", "总市值(亿)",
]

T1_COLS = [
    "代码", "名称", "入选价(元)", "入选时涨跌幅(%)", "首次入选日期",
    "次日_跟踪状态", "次日_跟踪日期", "次日_开盘涨跌幅", "次日_午间涨跌幅",
    "次日_收盘涨跌幅", "次日_收盘价(元)", "次日_最高涨跌幅", "次日_最低涨跌幅",
    "次日_形态", "策略收益_次日收盘(%)", "策略收益_次日最高(%)", "策略收益_次日最低(%)",
]

STAT_COLS = ["日期", "命中条数", "命中股票数", "新增股票数", "平均入选涨幅(%)",
             "次日已跟踪数", "次日平均涨幅(%)", "次日策略收益(%)", "次日胜率(%)"]


def cd__norm_code(code):
    c = (code or "").strip()
    return c.zfill(6) if c.isdigit() and len(c) < 6 else c


def cd__f(v):
    """转 float，失败返回 None。"""
    s = str(v or "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def cd__fmt(v, nd=2):
    f = cd__f(v)
    return "" if f is None else f"{f:.{nd}f}"


def cd_load_master(path):
    with open(path, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def cd__floor15(dt):
    """把时间点向下归入所在的 15 分钟窗口起点（09:35→09:30, 09:45→09:45）。"""
    q = (dt.minute // 15) * 15
    return dt.replace(minute=q, second=0, microsecond=0)


def cd__parse_points(r):
    """解析入选扫描时间点 → [(date, HH:MM, 15分钟窗口HH:MM), ...]。
    主 CSV 的『入选扫描时间点』形如『09:35;09:40』（时间，日期取首次入选日期），
    也兼容『YYYY-MM-DD HH:MM;...』。窗口用于 15 分钟档聚合。
    """
    out = []
    base_date = (r.get("首次入选日期") or "").strip()
    first_tm = (r.get("首次入选时间") or "").strip() or "09:35"
    raw = (r.get("入选扫描时间点") or "").strip()
    if not raw:
        if base_date:
            try:
                t = datetime.strptime(first_tm[:5], "%H:%M")
                w = cd__floor15(t).strftime("%H:%M")
                out.append((base_date, first_tm[:5], w))
            except ValueError:
                pass
        return out
    for seg in raw.split(";"):
        seg = seg.strip()[:16]
        if not seg:
            continue
        dt = None
        try:
            dt = datetime.strptime(seg, "%Y-%m-%d %H:%M")
        except ValueError:
            pass
        if dt is None:
            try:
                t = datetime.strptime(seg[:5], "%H:%M")
                if base_date:
                    d = datetime.strptime(base_date, "%Y-%m-%d")
                    dt = d.replace(hour=t.hour, minute=t.minute)
            except ValueError:
                pass
        if dt is None:
            continue
        out.append((dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M"),
                    cd__floor15(dt).strftime("%H:%M")))
    if not out and base_date:
        try:
            t = datetime.strptime(first_tm[:5], "%H:%M")
            out.append((base_date, first_tm[:5], cd__floor15(t).strftime("%H:%M")))
        except ValueError:
            pass
    return out


def cd_derive_flows(rows):
    """盘中命中明细流水（5分钟粒度）+ 15分钟档流水（按15分钟窗口去重）。"""
    all_flow, flow15, seen15 = [], [], set()
    for r in rows:
        code = cd__norm_code(r.get("代码"))
        name = (r.get("名称") or "").strip()
        pct = cd__fmt(r.get("入选时涨跌幅(%)"))
        price = cd__fmt(r.get("入选价(元)"))
        for date, tm, win in cd__parse_points(r):
            rec = {
                "记录日期": date, "触发时间": f"{date} {tm}:00", "检测档位": "5分钟档",
                "对比基准": "开盘价", "基准价(元)": "", "代码": code, "名称": name,
                "当日涨幅(%)": pct, "当前价(元)": price, "高于基准(%)": "",
            }
            all_flow.append(rec)
            key = (date, win, code)
            if key not in seen15:
                seen15.add(key)
                rec15 = dict(rec)
                rec15["检测档位"] = "15分钟档"
                rec15["触发时间"] = f"{date} {win}:00"
                flow15.append(rec15)
    all_flow.sort(key=lambda x: (x["触发时间"], x["代码"]))
    flow15.sort(key=lambda x: (x["触发时间"], x["代码"]))
    return all_flow, flow15


def cd_derive_compare(rows):
    """盘中对比记录累计：每只票（按代码）聚合一行。"""
    groups = OrderedDict()
    for r in rows:
        code = cd__norm_code(r.get("代码"))
        if not code:
            continue
        if code not in groups:
            groups[code] = []
        groups[code].append(r)
    out = []
    for code, recs in groups.items():
        recs = sorted(recs, key=lambda x: (x.get("首次入选日期") or "", x.get("首次入选时间") or ""))
        latest = recs[-1]
        name = (latest.get("名称") or "").strip()
        dates = [(x.get("首次入选日期") or "").strip() for x in recs if x.get("首次入选日期")]
        first_date = dates[0] if dates else ""
        # 入选次数合计
        try:
            total_hits = sum(int(float(x.get("入选次数") or 1)) for x in recs)
        except ValueError:
            total_hits = len(recs)
        all_points = []
        for x in recs:
            for d, tm, win in cd__parse_points(x):
                all_points.append(f"{tm}({('15' if tm == win else '5')})")
        # 去重保序
        seen = set()
        points = []
        for p in all_points:
            if p not in seen:
                seen.add(p)
                points.append(p)
        first_tm = (recs[0].get("首次入选时间") or "").strip()
        last_tm = all_points[-1][:5] if all_points else ""
        mv = cd__fmt(latest.get("总市值"))
        try:
            mv_yi = f"{float(mv)/1e8:.1f}" if mv else ""
        except ValueError:
            mv_yi = ""
        out.append({
            "代码": code, "名称": name, "上市板块": (latest.get("上市板块") or "").strip(),
            "记录日期": first_date, "入选次数": str(total_hits),
            "首次入选时间": first_tm, "最近入选时间": last_tm,
            "入选时点明细": ";".join(points),
            "当前价(元)": cd__fmt(latest.get("入选价(元)")),
            "当日涨幅(%)": cd__fmt(latest.get("入选时涨跌幅(%)")),
            "对比基准": "开盘价", "基准价(元)": "", "高于基准(%)": "",
            "量比": (latest.get("量比") or "").strip(),
            "换手率(%)": (latest.get("换手率(%)") or "").strip(),
            "成交额(万)": (latest.get("成交额(万)") or "").strip(),
            "振幅(%)": (latest.get("振幅(%)") or "").strip(),
            "涨速(%)": (latest.get("涨速(%)") or "").strip(),
            "主力净流入(万)": "", "主力净占比(%)": "",
            "MACD": (latest.get("MACD") or "").strip(), "15分钟MACD": "",
            "所属行业": (latest.get("所属行业") or "").strip(), "概念题材": "",
            "市盈率TTM": "", "市净率": "",
            "流通市值(亿)": "", "总市值(亿)": mv_yi,
        })
    out.sort(key=lambda x: (x["记录日期"], x["代码"]))
    return out


def cd_derive_t1(rows):
    """次日追踪明细：仅有 T+1 数据的行。"""
    out = []
    for r in rows:
        status = (r.get("次日_跟踪状态") or "").strip()
        close_pct = (r.get("次日_收盘涨跌幅") or "").strip()
        if not status and not close_pct:
            continue
        out.append({
            "代码": cd__norm_code(r.get("代码")), "名称": (r.get("名称") or "").strip(),
            "入选价(元)": cd__fmt(r.get("入选价(元)")),
            "入选时涨跌幅(%)": cd__fmt(r.get("入选时涨跌幅(%)")),
            "首次入选日期": (r.get("首次入选日期") or "").strip(),
            "次日_跟踪状态": status, "次日_跟踪日期": (r.get("次日_跟踪日期") or "").strip(),
            "次日_开盘涨跌幅": cd__fmt(r.get("次日_开盘涨跌幅")),
            "次日_午间涨跌幅": cd__fmt(r.get("次日_午间涨跌幅")),
            "次日_收盘涨跌幅": cd__fmt(r.get("次日_收盘涨跌幅")),
            "次日_收盘价(元)": "",
            "次日_最高涨跌幅": cd__fmt(r.get("次日_最高涨跌幅")),
            "次日_最低涨跌幅": cd__fmt(r.get("次日_最低涨跌幅")),
            "次日_形态": (r.get("次日_形态") or "").strip(),
            "策略收益_次日收盘(%)": cd__fmt(r.get("策略收益_次日收盘(%)")),
            "策略收益_次日最高(%)": cd__fmt(r.get("策略收益_次日最高(%)")),
            "策略收益_次日最低(%)": cd__fmt(r.get("策略收益_次日最低(%)")),
        })
    out.sort(key=lambda x: (x["次日_跟踪日期"], x["代码"]))
    return out


def cd_derive_stats(rows, flow15):
    """每日统计汇总。命中条数用 15 分钟档流水；新增股票数按首次入选日期。"""
    by_date = defaultdict(lambda: {"hits": 0, "codes": set(), "new": 0,
                                    "pcts": [], "t1_done": 0, "t1_closes": [], "t1_strats": []})
    for rec in flow15:
        d = rec["记录日期"]
        by_date[d]["hits"] += 1
        by_date[d]["codes"].add(rec["代码"])
        p = cd__f(rec.get("当日涨幅(%)"))
        if p is not None:
            by_date[d]["pcts"].append(p)
    # 新增股票数：按主 CSV 的首次入选日期去重代码
    new_seen = defaultdict(set)
    for r in rows:
        d = (r.get("首次入选日期") or "").strip()
        if d:
            new_seen[d].add(cd__norm_code(r.get("代码")))
    for r in rows:
        d = (r.get("首次入选日期") or "").strip()
        if not d:
            continue
        if (r.get("次日_跟踪状态") or "").strip() in ("已跟踪", "已补抓"):
            by_date[d]["t1_done"] += 1
            c = cd__f(r.get("次日_收盘涨跌幅"))
            s = cd__f(r.get("策略收益_次日收盘(%)"))
            if c is not None:
                by_date[d]["t1_closes"].append(c)
            if s is not None:
                by_date[d]["t1_strats"].append(s)
    out = []
    for d in sorted(by_date):
        s = by_date[d]
        avg_pct = sum(s["pcts"]) / len(s["pcts"]) if s["pcts"] else 0
        avg_close = sum(s["t1_closes"]) / len(s["t1_closes"]) if s["t1_closes"] else 0
        avg_strat = sum(s["t1_strats"]) / len(s["t1_strats"]) if s["t1_strats"] else 0
        win = (sum(1 for x in s["t1_strats"] if x > 0) / len(s["t1_strats"]) * 100) if s["t1_strats"] else 0
        out.append({
            "日期": d, "命中条数": str(s["hits"]), "命中股票数": str(len(s["codes"])),
            "新增股票数": str(len(new_seen.get(d, set()))),
            "平均入选涨幅(%)": f"{avg_pct:+.2f}",
            "次日已跟踪数": str(s["t1_done"]),
            "次日平均涨幅(%)": f"{avg_close:+.2f}",
            "次日策略收益(%)": f"{avg_strat:+.2f}",
            "次日胜率(%)": f"{win:.1f}",
        })
    return out


def cd__write_csv(path, cols, rows):
    # 用 utf-8（非 utf-8-sig）：utf-8-sig 会写入 BOM，导致代码质量守卫的
    # 「CSV 不得带 BOM」检查失败（每次派生都会重新带上）。读取端统一用
    # utf-8-sig 打开，兼容有/无 BOM，故改这里不影响脚本自读。
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({c: r.get(c, "") for c in cols})


def cd_derive_all(master_csv, out_dir):
    """主入口：从主 CSV 派生 5 份 CSV 到 out_dir，返回 {文件名: 行数}。"""
    import os
    rows = cd_load_master(master_csv)
    flow_all, flow15 = cd_derive_flows(rows)
    compare = cd_derive_compare(rows)
    t1 = cd_derive_t1(rows)
    stats = cd_derive_stats(rows, flow15)
    result = {
        "盘中命中明细_流水.csv": (FLOW_COLS, flow_all),
        "15分钟入选_流水.csv": (FLOW_COLS, flow15),
        "盘中对比记录_累计.csv": (COMPARE_COLS, compare),
        "次日追踪.csv": (T1_COLS, t1),
        "数据统计_每日汇总.csv": (STAT_COLS, stats),
    }
    summary = {}
    for fname, (cols, data) in result.items():
        cd__write_csv(os.path.join(out_dir, fname), cols, data)
        summary[fname] = len(data)
    return summary


def derive_aux_csvs():
    """从主 CSV 派生 5 份辅助 CSV。返回 {文件名: 行数}。"""
    try:
        summary = cd_derive_all(str(MASTER_CSV), str(OUTPUT_DIR))
        print(f"[CSV] 辅助派生完成: {summary}")
        return summary
    except Exception as e:
        print(f"[CSV] 派生失败: {type(e).__name__}: {e}")
        return {}


AUX_PAGES = [
    ("盘中对比记录.html", aux_render_compare, None),
    ("15分钟入选.html", aux_render_15min, None),
    ("次日追踪.html", aux_render_t1, aux_update_stats),
]


def render_aux_pages():
    rows = aux_sort_rows(aux_load_rows())
    for fname, renderer, stat_fn in AUX_PAGES:
        path = OUTPUT_DIR / fname
        if not path.exists():
            print(f"[跳过] 模板不存在: {fname}")
            continue
        html = path.read_text(encoding="utf-8")
        tbody = renderer(rows)
        new_html, n = re.subn(r'(<tbody>).*?(</tbody>)',
                              lambda m: m.group(1) + "\n" + tbody + "\n" + m.group(2),
                              html, count=1, flags=re.S)
        if n != 1:
            print(f"[错误] {fname} 未找到 tbody，跳过")
            continue
        if stat_fn:
            new_html = stat_fn(new_html, rows)
        path.write_text(new_html, encoding="utf-8")
        print(f"[更新] {fname}: {len(rows)} 条数据行")


def _scan_once(pool, force):
    """单次扫描并合并；返回是否有命中。"""
    now = now_shanghai()
    if not force and not in_trading_hours(now):
        print(f"[跳过] {now:%Y-%m-%d %H:%M} 非交易时段")
        return False
    print(f"[执行] {now:%Y-%m-%d %H:%M} 拉取妙想选股 ...")
    rows = run_screener()
    print(f"[结果] 本次命中 {len(rows)} 只")
    if not rows:
        return False
    # 基本面二次校验：TTM 净利<0 / 负债率>70% 硬拦截（不依赖妙想 prompt 自觉）
    rows = _fundamental_gate(rows)
    if not rows:
        print("[基本面] 候选全部被拦截，本轮无新增")
        return False
    # 腾讯批量行情补全：一次请求补全行情字段（基准价/振幅/成交额/估值等），
    # best-effort，失败不阻断选股
    try:
        tx_enrich_rows(rows)
    except Exception as e:
        print(f"[补全] 行情补全异常({type(e).__name__})，继续选股: {e}")
    # 补充数据：所属行业（东财 F10）+ 日线MACD（腾讯日K线自算），best-effort
    try:
        enrich_extras(rows)
    except Exception as e:
        print(f"[补全] 行业/MACD 补全异常({type(e).__name__})，继续选股: {e}")
    added, updated = _merge_rows(pool, rows, now)
    print(f"[累计] 本次新增 {len(added)}: {added} | 刷新 {len(updated)}: {updated}")
    # 飞书推送已独立为 feishu.yml：每 15 分钟从 CSV 读「15分钟入选页」同口径数据推送，
    # 抓取流程只负责写盘，不推送，避免重复。
    return True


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
            r = _HTTP.get(url, params=params, timeout=timeout, headers=_TX_HEADERS)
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
            r = _HTTP.get(url, timeout=timeout, headers=_TX_HEADERS)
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
    ap.add_argument("--backfill", action="store_true",
                    help="对观察池历史行补填新字段（涨速/所属行业/日线MACD）并重生成页面")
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

    if args.backfill:
        # 历史数据升级：只补新字段并重新生成，不扫描选股、不处理 T+1
        backfill_extras(pool)
        _write_pool(pool)
        render_html(pool)
        derive_aux_csvs()
        render_aux_pages()
        print(f"[重填完成] 观察池共 {len(pool)} 只，已重新生成 CSV 与 4 个页面")
        git_sync_after()
        return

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
            derive_aux_csvs()
            render_aux_pages()
        else:
            # 收盘后空转：CSV 无实际变化 → 不重渲染 HTML（时间戳不动），工作区干净
            print("[跳过] CSV 数据无变化，HTML 保持原样（避免空转刷屏）")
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
                # 与 _scan_once 保持一致：基本面排雷 + 腾讯行情补全 + 行业/MACD 补全
                rows = _fundamental_gate(rows)
                if rows:
                    try:
                        tx_enrich_rows(rows)
                    except Exception as e:
                        print(f"[补全] 行情补全异常({type(e).__name__})，继续: {e}")
                    try:
                        enrich_extras(rows)
                    except Exception as e:
                        print(f"[补全] 行业/MACD 异常({type(e).__name__})，继续: {e}")
                    added, updated = _merge_rows(pool, rows, now)
                    print(f"[累计] 本次新增 {len(added)}: {added} | 刷新 {len(updated)}: {updated}")
                    # 飞书推送已独立为 feishu.yml，抓取流程不推送，避免重复。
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
        derive_aux_csvs()
        render_aux_pages()
    else:
        # 收盘后空转：CSV 无实际变化 → 不重渲染 HTML（时间戳不动），工作区干净
        print("[跳过] CSV 数据无变化，HTML 保持原样（避免空转刷屏）")
    print(f"[累计] 观察池共 {len(pool)} 只")
    if not git_sync_after():  # 把本地本次扫描合并回仓库，与云端互为补充
        print("::warning::git 同步失败，本次增量保留在本地，下次运行会自动重试")
    _report_t1_failures()


if __name__ == "__main__":
    main()
