"""Central constants for the stock monitor project."""

from datetime import timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
WEB_DIR = ROOT / "web"
CACHE_DIR = ROOT / "cache"

CST = timezone(timedelta(hours=8))
SITE_URL = "https://1248128477.github.io/monitor/"

TICKS_50 = [
    *[f"09:{m:02d}" for m in range(30, 60, 5)],
    *[f"10:{m:02d}" for m in range(0, 60, 5)],
    *[f"11:{m:02d}" for m in range(0, 31, 5)],
    *[f"13:{m:02d}" for m in range(0, 60, 5)],
    *[f"14:{m:02d}" for m in range(0, 60, 5)],
    "15:00",
]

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
    "5分钟MACD", "MACD口径",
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
]

NAV_ITEMS = [
    ("indexA.html", "⏱ A5分钟"),
    ("indexA15.html", "⏱ A15分钟"),
    ("indexB.html", "⏱ B5分钟"),
    ("indexB15.html", "⏱ B15分钟"),
    ("indexC.html", "⏱ C5分钟"),
    ("indexC15.html", "⏱ C15分钟"),
]

MAX_ITEMS_PER_CARD = 30
PAGE_SIZE = 100

# 分钟线回溯天数：A 股单日只有 16 根 15 分钟 K 线，不足 macd() 所需 30 根。
# 取多日历史分钟线后再计算 MACD，保证 5/15 分钟指标在 50 刻都有值。
MIN_HISTORY_DAYS = 12
# 分钟线缓存 TTL（秒）：同一刻内复用，跨刻重新拉取，避免拿到上一刻的陈旧值。
MIN_CACHE_TTL = 300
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
}
COMMON_EXCLUDE = "三套条件均排除：科创板 / 创业板 / 北证 / ST / 退市股"
# 浏览器端自动刷新间隔（秒），与 TICKS_50 的 5 分钟一刻保持一致。
PAGE_REFRESH_SECONDS = 300
