"""Central constants for the stock monitor project."""

import os
from datetime import timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _load_dotenv(path: Path) -> None:
    """轻量 .env 加载：仅在环境变量未设置时填入，不覆盖真实环境/CI 注入的值。

    Windows 本地部署用；GitHub Actions 没有 .env 文件，函数直接返回，零影响。
    """
    if not path.exists():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if not key or key in os.environ:
            continue
        # 去掉可选的成对引号
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ[key] = value


_load_dotenv(ROOT / ".env")

DATA_DIR = ROOT / "data"
WEB_DIR = ROOT / "web"
CACHE_DIR = ROOT / "cache"

CST = timezone(timedelta(hours=8))
SITE_URL = "https://1248128477.github.io/monitor/"


# ---- 交易日守卫 ----
# 非交易日（周末 + 法定节假日）大盘不成交，行情快照会停在上一交易日收盘价。
# 若此时扫描/补录，会把"昨天的收盘快照"盖上今天的时间戳写进 CSV 并推飞书，
# 造成"昨天的股票被当成今天新增"。这里统一拦截，从源头杜绝脏数据。
# 默认已内置 2026 年全年 A 股休市日（仅列工作日休市日，周末由 weekday 判断自动拦截）。
# 数据来源：上海证券交易所《关于2026年部分节假日休市安排的通知》上证公告〔2025〕45号
# （2025-12-22 发布）。若要覆盖，设环境变量 TRADING_HOLIDAYS（逗号分隔，会追加到内置列表）；
# 调休工作日（周末但开盘）用 TRADING_MAKEUP_DAYS 放行（逗号分隔 YYYY-MM-DD）。
DEFAULT_2026_HOLIDAYS = {
    "2026-01-01", "2026-01-02",                                   # 元旦
    "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20", "2026-02-23",  # 春节
    "2026-04-06",                                                 # 清明
    "2026-05-01", "2026-05-04", "2026-05-05",                     # 劳动节
    "2026-06-19",                                                 # 端午
    "2026-09-25",                                                 # 中秋
    "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07",  # 国庆
}
_env_holidays = {
    s.strip() for s in os.environ.get("TRADING_HOLIDAYS", "").split(",") if s.strip()
}
TRADING_HOLIDAYS = DEFAULT_2026_HOLIDAYS | _env_holidays
TRADING_MAKEUP_DAYS = {
    s.strip() for s in os.environ.get("TRADING_MAKEUP_DAYS", "").split(",") if s.strip()
}


def is_trading_day(d) -> bool:
    """是否为 A 股交易日：周一至周五且非节假日；调休工作日可放行。"""
    day_str = d.strftime("%Y-%m-%d")
    if day_str in TRADING_MAKEUP_DAYS:
        return True
    if d.weekday() >= 5:  # 5=周六 6=周日
        return False
    return day_str not in TRADING_HOLIDAYS

# 抓取间隔（分钟）：默认 2 分钟一刻（在实时性与稳定性之间折中），可用环境变量
# TICK_MINUTES 覆盖（1/2/3/5…）。1 分钟最贴近手机但对单轮耗时要求苛刻（需 <60s）；
# 2 分钟间隔 120s、缓存 TTL 110s，余量更足不易堆积失败。本项目的扫描频率已定版 2 分钟，
# cron-job.org 的扫描任务分钟字段填 */2。
TICK_MINUTES = max(1, min(30, int(os.environ.get("TICK_MINUTES", "2"))))


def _build_ticks(step: int) -> list[str]:
    """按 step 分钟生成交易日刻表：09:30–11:30、13:00–15:00（含 15:00）。"""
    ticks = [
        *[f"09:{m:02d}" for m in range(30, 60, step)],
        *[f"10:{m:02d}" for m in range(0, 60, step)],
        *[f"11:{m:02d}" for m in range(0, 31, step)],
        *[f"13:{m:02d}" for m in range(0, 60, step)],
        *[f"14:{m:02d}" for m in range(0, 60, step)],
        "15:00",
    ]
    # 去重并保序（step=1 时 11:30 / 15:00 可能与 range 末尾重叠）。
    return list(dict.fromkeys(ticks))


TICKS = _build_ticks(TICK_MINUTES)
# 兼容旧名：其余代码引用 TICKS_50，实际含义已由 TICK_MINUTES 决定。
TICKS_50 = TICKS

SLOTS_18 = [
    "09:30", "09:45", "10:00", "10:15", "10:30", "10:45",
    "11:00", "11:15", "11:30",
    "13:00", "13:15", "13:30", "13:45",
    "14:00", "14:15", "14:30", "14:45", "15:00",
]

EXCLUDED_PREFIXES = ("688", "689", "300", "301", "8", "4")
EXCLUDED_NAME_TOKENS = ("ST", "退")

MAIN_FIELDS = [
    "代码", "名称", "上市板块", "记录日期", "选股条件",
    "入选次数", "首次入选日期", "首次入选时间", "最近入选时间", "入选时点明细",
    "现价(元)", "当日涨幅(%)", "对比基准", "基准价(元)", "高于基准(%)",
    "次日收盘(%)", "次日收盘价(元)", "次日最高(%)", "策略收益(%)", "跟踪状态",
    "主力净流入(万)", "主力净占比(%)",
    "量比", "换手率(%)", "成交额(万)",
    "振幅(%)", "涨速(%)",
    "MACD", "MACD柱", "上一根MACD柱",
    "15分钟MACD", "15分钟MACD柱", "15分钟上一根MACD柱",
    "5分钟MACD",     "MACD口径",
    "所属板块",
    "板块热度",
    "板块排名",
    "板块内排名",
    "所属行业",
    "市盈率TTM", "市净率", "流通市值(亿)", "总市值(亿)",
    "获利比例", "平均成本(元)", "90成本-低(元)", "90成本-高(元)",
    "70成本-低(元)", "70成本-高(元)",
    "扣非净利润(亿)", "资产负债率(%)", "MA5(元)", "近3日涨停次数",
    "5分钟涨跌幅(%)", "5分钟收盘价(元)", "15分钟涨跌幅(%)", "15分钟收盘价(元)",
    "北向资金", "龙虎榜", "大宗交易",
]

DERIVED_FIELDS = ["记录日期", "时刻", *[field for field in MAIN_FIELDS if field != "记录日期"]]

PAGES = [
    ("indexA.html", "csvA.csv", "15分钟_csvA.csv", "A", "A5分钟", "A15分钟"),
    ("indexA15.html", "15分钟_csvA.csv", "15分钟_csvA.csv", "A15", "A15分钟", "A15分钟"),
    ("indexB.html", "csvB.csv", "15分钟_csvB.csv", "B", "B5分钟", "B15分钟"),
    ("indexB15.html", "15分钟_csvB.csv", "15分钟_csvB.csv", "B15", "B15分钟", "B15分钟"),
    ("indexC.html", "csvC.csv", "15分钟_csvC.csv", "C", "C5分钟", "C15分钟"),
    ("indexC15.html", "15分钟_csvC.csv", "15分钟_csvC.csv", "C15", "C15分钟", "C15分钟"),
    ("indexD.html", "csvD.csv", "15分钟_csvD.csv", "D", "D5分钟", "D15分钟"),
    ("indexD15.html", "15分钟_csvD.csv", "15分钟_csvD.csv", "D15", "D15分钟", "D15分钟"),
]

NAV_ITEMS = [
    ("indexA.html", "⏱ A5分钟"),
    ("indexA15.html", "⏱ A15分钟"),
    ("indexB.html", "⏱ B5分钟"),
    ("indexB15.html", "⏱ B15分钟"),
    ("indexC.html", "⏱ C5分钟"),
    ("indexC15.html", "⏱ C15分钟"),
    ("indexD.html", "🔥 D板块龙头"),
    ("indexD15.html", "🔥 D15分钟"),
]

MAX_ITEMS_PER_CARD = 30
PAGE_SIZE = 100

# 分钟线回溯天数：A 股单日只有 16 根 15 分钟 K 线，不足 macd() 所需 30 根。
# 取多日历史分钟线后再计算 MACD，保证 5/15 分钟指标在每一刻都有值。
MIN_HISTORY_DAYS = 12
# 分钟线缓存 TTL（秒）：缓存 key 已含当前刻 end，TTL 只要小于刻间隔即可；
# 默认 2 分钟一刻时设 110 秒，保证跨刻一定重新拉取，绝不复用上一刻的陈旧值。
MIN_CACHE_TTL = max(10, TICK_MINUTES * 60 - 10)
# 行情快照缓存 TTL（秒）：同理必须小于刻间隔，否则会连续多刻
# 复用同一份快照，形成"假加密"（页面时刻在变、价格却不动）。
SPOT_CACHE_TTL = max(10, TICK_MINUTES * 60 - 10)
# 行情缓存过期后仍允许降级使用的最长秒数（东财 push2 限流时兜底）。
SPOT_STALE_TTL = 7200
# 15 分钟卡片推送前等待 CSV 就绪的轮询参数。
PUSH_WAIT_ATTEMPTS = 4
PUSH_WAIT_SECONDS = 20

# 页面底部展示的选股条件文案：与 core/conditions.py 的判定逐条对应。
# 改判定逻辑时请同步改这里，避免页面说明与实际筛选不一致。
CONDITIONS_TEXT = {
    "A": (
        "涨幅 2.5%–5%；量比 > 1.2；换手率 5%–10%；总市值 50–200000 亿；"
        "日线 MACD柱 > 0；15分钟 MACD柱 > 0；现价 > 今开（9:30 开盘价）"
    ),
    "B": (
        "涨幅 1%–5%；换手率 3%–12%；量比 > 1.2；振幅 < 8%；流通市值 20–20000 亿；"
        "主力净流入 > 0；扣非净利润 > 0；股价在 5 日均线上方；近 3 日无涨停；"
        "资产负债率 < 70%；日线 MACD柱 > 0；15分钟 MACD柱 > 0；"
        "现价 > 今开（9:45 价 > 9:30 价）"
    ),
    "C": (
        "获利比例 20%–99%；涨幅 2.5%–5%；量比 > 1.2；换手率 5%–10%；"
        "总市值 50–2000 亿；日线 MACD柱 > 0；15分钟 MACD柱 > 0"
    ),
    "D": (
        "【板块龙头】所属板块当日涨幅排名进入前 15（热门板块）；"
        "该股在同板块内涨幅排名进入前 5（板块龙头）；"
        "涨幅 1%–8%；换手率 ≥ 3%；量比 > 1.2；现价 > 今开；日线 MACD柱 > 0"
    ),
}
COMMON_EXCLUDE = "各套条件均排除：科创板 / 创业板 / 北证 / ST / 退市股"

# ---- 条件 D「板块龙头」参数 ----
# 用户需求（2026-12-13）：「知道股大概是哪个板块，哪个板块有人炒起来，我好决定」。
# D = 在「当日热门板块」里挑「板块内涨幅居前」的龙头，而不是在全市场散票里挑。
D_HOT_SECTOR_RANK = int(os.environ.get("D_HOT_SECTOR_RANK", "15"))  # 板块当日涨幅排名进前 N
# 板块内排名进前 M。实测：M=3 时 96→25→1（太严，申万 31 个一级行业里"煤炭"这类
# 大行业有几十只票，前 3 几乎不可能同时满足换手/量比门槛）；M=5 时命中数合理。
D_LEADER_RANK = int(os.environ.get("D_LEADER_RANK", "5"))            # 板块内个股涨幅排名进前 M
D_MAX_PCT = float(os.environ.get("D_MAX_PCT", "8"))                  # 涨幅上限（防追高）
D_MIN_TURNOVER = float(os.environ.get("D_MIN_TURNOVER", "3"))        # 换手率下限
D_MIN_RATIO = float(os.environ.get("D_MIN_RATIO", "1.2"))            # 量比下限
# 浏览器端自动刷新间隔（秒），与抓取刻间隔保持一致。
PAGE_REFRESH_SECONDS = TICK_MINUTES * 60
