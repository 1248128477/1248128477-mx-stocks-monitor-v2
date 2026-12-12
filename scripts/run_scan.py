#!/usr/bin/env python3
"""One-shot scan (default 2-min ticks): fetch, screen, write CSV, derive, render, push daily-new card."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import CST, DERIVED_FIELDS, MAIN_FIELDS, TICKS_50, MIN_HISTORY_DAYS, is_trading_day  # noqa: E402
from core import akshare_client as client  # noqa: E402
from core import eltdx_source  # noqa: E402  （可选批量 K 线源，默认关闭）
from core.archiver import archive_day, archive_index  # noqa: E402
from core.conditions import evaluate, is_excluded, num  # noqa: E402
from core.data_store import (  # noqa: E402
    derive_15min, main_path, derived_path, merge_rows,
    read_csv, row_key, write_csv,
)
from core.feishu import send_daily_card  # noqa: E402
from core.indicators import limit_up_count, macd, moving_average  # noqa: E402
from core.renderer import render_all  # noqa: E402

DRY_RUN = os.environ.get("DRY_RUN", "").lower() in {"1", "true", "yes"}
# LOCAL_MODE=1：本地部署专用。照常抓数/写 CSV/归档/渲染/推飞书，但不 git push，
# 也不依赖 GitHub Pages——页面由本地静态服务器提供。GitHub Actions 环境不设此项。
LOCAL_MODE = os.environ.get("LOCAL_MODE", "").strip().lower() in {"1", "true", "yes"}


def field(row: dict, *names: str, default=""):
    for name in names:
        if name in row and row[name] not in (None, ""):
            return row[name]
    return default


def to_float(value) -> float | None:
    return num(value)


def _mx_money_yuan(value):
    """妙想中文金额（可带「|报告期」后缀）→「元」数值，如 7556.36万→75563600。"""
    import re
    s = str(value or "").strip()
    if not s or s == "—":
        return None
    m = re.match(r"^([-+]?\d+(?:\.\d+)?)(万亿|亿|万)?", s)
    if not m:
        return None
    try:
        n = float(m.group(1))
    except ValueError:
        return None
    mult = {"万亿": 1e12, "亿": 1e8, "万": 1e4}.get(m.group(2), 1)
    return n * mult


def _mx_money_div(value, divisor):
    y = _mx_money_yuan(value)
    return round(y / divisor, 4) if y is not None else "—"


def _mx_num(value):
    """妙想带后缀数值（如「50.84|2026三季报」「7.05」）→ float，忽略后缀。"""
    import re
    s = str(value or "").strip()
    if not s or s == "—":
        return "—"
    m = re.match(r"^([-+]?\d+(?:\.\d+)?)", s)
    try:
        return float(m.group(1)) if m else "—"
    except ValueError:
        return "—"


def resolve_now() -> datetime:
    raw = os.environ.get("SCAN_NOW", "").strip()
    if raw:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M").replace(tzinfo=CST)
    return datetime.now(CST)


def prefilter(base: dict) -> bool:
    """粗筛：只做三套条件（A/B/C）的并集下限，绝不误杀任一条件的候选。

    各条件正式门槛在 conditions.evaluate 里判定；这里只过滤"三套都不可能中"的票，
    下限取三套中最宽松者（以手机 B 条件为准，B 是三套里最宽松的）：
      涨幅：B 介于 1-5（A/C 要 2.5-5）→ 下限 1
      量比：三套都要 >1.2 → 下限 1.2
      换手：B 要 3-12（A/C 要 5-10）→ 下限 3
      市值：B 流通市值可低到 20 亿 → 下限 20
    """
    if is_excluded(base["代码"], base["名称"]):
        return False
    pct = to_float(base.get("当日涨幅(%)"))
    vr = to_float(base.get("量比"))
    turnover = to_float(base.get("换手率(%)"))
    cap = to_float(base.get("总市值(亿)")) or to_float(base.get("流通市值(亿)")) or 0
    return bool(
        pct is not None and pct >= 1
        and vr is not None and vr > 1.2
        and turnover is not None and turnover >= 3
        and cap >= 20
    )


def make_base(row: dict) -> dict:
    def monetary(value, divisor):
        number = to_float(value)
        return round(number / divisor, 4) if number is not None else "—"

    return {
        "代码": str(field(row, "代码")).zfill(6),
        "名称": str(field(row, "名称")),
        "上市板块": str(field(row, "上市板块", default="—")),
        "现价(元)": field(row, "最新价", "现价"),
        "当日涨幅(%)": field(row, "涨跌幅", "当日涨幅(%)"),
        "量比": field(row, "量比"),
        "换手率(%)": field(row, "换手率", "换手率(%)"),
        "振幅(%)": field(row, "振幅", "振幅(%)"),
        "成交额(万)": monetary(field(row, "成交额"), 10000),
        "总市值(亿)": monetary(field(row, "总市值"), 1e8),
        "流通市值(亿)": monetary(field(row, "流通市值"), 1e8),
        "市盈率TTM": field(row, "市盈率-动态", "市盈率TTM"),
        "市净率": field(row, "市净率"),
        "基准价(元)": field(row, "今开", "开盘价"),
        # 所属行业：东财直连快照的 f100（新浪快照没有该字段）。
        # 「所属板块」是它的展示别名——用户要的是"股大概是哪个板块"。
        "所属行业": field(row, "所属行业", default="—"),
        "所属板块": field(row, "所属行业", default="—"),
        # 涨速：东财直连的 f22（新浪没有）。eltdx 1 分钟线算的涨速会在 enrich 里覆盖。
        "涨速(%)": field(row, "涨速", default="—"),
        # B 专用字段：妙想一次请求直接返回，避免再靠 akshare 逐只接口抓（那些接口
        # 在 Actions 里失败/限流会让这些字段变「—」，导致 B 恒不选）。
        # 单位统一：主力净额/扣非净利润在 mx_client 已是「元」，这里换算成万/亿；
        # 负债率带「|报告期」后缀，取数字部分。
        # 主力净流入优先用东财直连的 f62（东财口径「主力」大单口径，与选股语义最贴），
        # 妙想的「主力净额」作为补充（东财直连不可用时才有值）。
        # 注意不能用 `or`：0 是有效值（净流入恰好为 0），只有 "—" 才算缺失。
        "主力净流入(万)": (
            _mx_money_div(field(row, "主力净流入-净额"), 10000)
            if field(row, "主力净流入-净额") not in ("", None, "—")
            else _mx_money_div(field(row, "主力净额"), 10000)
        ),
        "主力净占比(%)": _mx_num(field(row, "主力净占比")),
        "扣非净利润(亿)": _mx_money_div(field(row, "扣非净利润"), 1e8),
        "资产负债率(%)": _mx_num(field(row, "资产负债率")),
        "MA5(元)": _mx_num(field(row, "MA5")),
    }


def enrich(code: str, start: str, end: str, min_start: str, min_end: str,
           pre: dict | None = None, fund_batch: dict | None = None,
           price: float | None = None, extra: dict | None = None,
           sector_data: dict | None = None) -> dict:
    """enrich 单只票的派生指标。

    pre: 可选的批量预取数据（来自 eltdx），形如
         {"daily": DataFrame, "5": DataFrame, "15": DataFrame}。
         命中则用之、跳过对应逐只 HTTP 请求；缺失/None 则回退原逐只源。
    fund_batch: 可选的全市场资金流批量字典（来自 core/fund_flow_batch.py），
         形如 {代码: {"净额": 元, ...}}。命中则直接取净额，省掉逐只资金流请求。
    price: 可选的当前价，用于筹码「获利比例」的本地估算。
    extra: 可选的补充字段批量字典（来自 core/extra_fields.py），
         形如 {"zt": {代码:次数}, "lhb": {代码:详情}, "dzjy": {代码:详情}}。
    sector_data: 可选的板块数据（来自 core/sector.py），形如
         {"spot": {行业代码: {名称,涨跌幅,排名,总数}}, "map": {代码: 行业名},
          "hot": [热点概念…]}。
    """
    pre = pre or {}
    fund_batch = fund_batch or {}
    extra = extra or {}
    sector_data = sector_data or {}
    ctx: dict = {
        "MACD": "—", "MACD柱": "—", "上一根MACD柱": "—",
        "15分钟MACD": "—", "15分钟MACD柱": "—", "15分钟上一根MACD柱": "—",
        "5分钟MACD": "—", "MACD口径": "—",
        "MA5(元)": "—", "近3日涨停次数": "—",
        "所属板块": "—", "板块热度": "—",
        "板块排名": "—", "板块内排名": "—",
        "获利比例": "—", "平均成本(元)": "—",
        "90成本-低(元)": "—", "90成本-高(元)": "—",
        "70成本-低(元)": "—", "70成本-高(元)": "—",
        "主力净流入(万)": "—", "主力净占比(%)": "—",
        "扣非净利润(亿)": "—", "资产负债率(%)": "—",
        "5分钟涨跌幅(%)": "—", "5分钟收盘价(元)": "—",
        "15分钟涨跌幅(%)": "—", "15分钟收盘价(元)": "—",
        "北向资金": "—", "龙虎榜": "—", "大宗交易": "—",
    }
    daily = pre.get("daily") if pre.get("daily") is not None else client.fetch_daily(code, start, end)
    if daily is not None and not daily.empty:
        close_col = next((c for c in ("收盘", "close") if c in daily.columns), None)
        closes = daily[close_col].tolist() if close_col else []
        daily_macd = macd(closes)
        ctx["macd_daily"] = daily_macd
        if daily_macd:
            # 对齐东方财富 APP："MACD值"=柱=2×(DIF−DEA)，不是 DIF。
            # 实测三只票的 APP 值（2.00/0.55/0.14）与 hist 精确吻合，与 dif 完全不符。
            ctx["MACD"] = round(daily_macd["hist"], 4)
            ctx["MACD柱"] = round(daily_macd["hist"], 4)
            ctx["上一根MACD柱"] = (
                round(daily_macd["prev_hist"], 4) if daily_macd["prev_hist"] is not None else "—"
            )
        ctx["MA5(元)"] = moving_average(closes, 5) or "—"
        ctx["近3日涨停次数"] = limit_up_count(daily, 3)
    else:
        ctx["macd_daily"] = None

    for period, key in (("5", "5"), ("15", "15")):
        frame = pre.get(key) if pre.get(key) is not None else client.fetch_min(code, period, min_start, min_end)
        close_col = next((c for c in ("收盘", "close") if c in frame.columns), None) if frame is not None else None
        closes = frame[close_col].tolist() if close_col else []
        snapshot = macd(closes)
        ctx[f"macd_{key}"] = snapshot
        if snapshot:
            # 同上：APP 的"X分钟MACD值"=柱=2×(DIF−DEA)，不是 DIF。
            ctx[f"{key}分钟MACD"] = round(snapshot["hist"], 4)
            ctx[f"{key}分钟MACD柱"] = round(snapshot["hist"], 4)
            ctx[f"{key}分钟上一根MACD柱"] = (
                round(snapshot["prev_hist"], 4) if snapshot["prev_hist"] is not None else "—"
            )
            ctx[f"{key}分钟收盘价(元)"] = round(closes[-1], 4)
            pct_col = next((c for c in ("涨跌幅", "pct_chg") if c in frame.columns), None)
            if pct_col:
                ctx[f"{key}分钟涨跌幅(%)"] = frame[pct_col].iloc[-1]

    cyq = client.fetch_cyq(code)
    if cyq is not None and not cyq.empty:
        latest = cyq.iloc[-1]
        ratio = to_float(latest.get("获利比例"))
        ctx["获利比例"] = round(ratio * 100, 2) if ratio is not None else "—"
        for src, dst in (
            ("平均成本", "平均成本(元)"),
            ("90成本-低", "90成本-低(元)"),
            ("90成本-高", "90成本-高(元)"),
            ("70成本-低", "70成本-低(元)"),
            ("70成本-高", "70成本-高(元)"),
        ):
            ctx[dst] = latest.get(src, "—")
    elif daily is not None and not daily.empty:
        # 筹码兜底：东财 stock_cyq_em 走 push2，实网长期限流取不到，
        # 导致 C 条件的「获利比例」恒为「—」→ C 恒 0 命中。
        # 这里用日线成交量加权成本分布本地估算（中位误差约 5.5%），并标记来源。
        try:
            from core.chip_estimate import estimate_profit_ratio
            _price = price
            _est = estimate_profit_ratio(daily, _price)
            if _est is not None:
                ctx["获利比例"] = _est
                ctx["获利比例来源"] = "估算"
        except Exception as exc:  # noqa: BLE001
            print(f"[scan] chip estimate failed {code}: {exc}")

    fund = client.fetch_fund_flow(code)
    if fund is not None and not fund.empty:
        latest = fund.iloc[-1]
        main = to_float(latest.get("主力净流入-净额"))
        ctx["主力净流入(万)"] = round(main / 10000, 2) if main is not None else "—"
        ctx["主力净占比(%)"] = latest.get("主力净流入-净占比", "—")

    # 资金流批量源（同花顺全市场）：作为**兜底**——base 里若已有东财直连的
    # f62（东财口径「主力」大单净额，与选股语义最贴），优先用 base 的。
    # 历史上这里是 B 条件 0 命中的根因：东财逐只接口传错参数名恒返回 None，
    # 而 ctx 里没有该字段 → 「主力净流入>0」永远 False。
    if ctx["主力净流入(万)"] in ("—", None) and fund_batch:
        from core.fund_flow_batch import enrich_batch
        enrich_batch(fund_batch, ctx, code)

    fin = client.fetch_financial(code)
    if fin is not None:
        profit = client.latest_report_value(fin, "扣非净利润")
        debt = client.latest_report_value(fin, "资产负债率")
        ctx["扣非净利润(亿)"] = round(profit / 1e8, 4) if profit is not None else "—"
        ctx["资产负债率(%)"] = round(debt, 2) if debt is not None else "—"

    # ---- 补充字段（来自 core/extra_fields.py 的全市场批量接口）----
    # 近 3 日涨停次数：用涨停池的精确统计（能识别 ST 的 5% 涨停），
    # 优先于日线涨幅近似；不在涨停池则为 0。
    zt_map = extra.get("zt") or {}
    if zt_map:
        ctx["近3日涨停次数"] = int(zt_map.get(code, 0))

    # 龙虎榜：上榜原因 + 净买额
    lhb_item = (extra.get("lhb") or {}).get(code)
    if lhb_item:
        reason = str(lhb_item.get("上榜原因", "") or "").strip()
        net = to_float(lhb_item.get("龙虎榜净买额"))
        parts = [f"上榜{reason}"] if reason else []
        if net is not None:
            parts.append(f"净买额{net/1e4:.0f}万")
        times = lhb_item.get("上榜次数")
        if times and int(times) > 1:
            parts.append(f"{int(times)}次")
        ctx["龙虎榜"] = " | ".join(parts) if parts else "上榜"

    # 大宗交易：成交额 + 折溢率
    dz_item = (extra.get("dzjy") or {}).get(code)
    if dz_item:
        amount = to_float(dz_item.get("成交额"))
        premium = to_float(dz_item.get("折溢率"))
        parts = []
        if amount is not None:
            parts.append(f"成交{amount/1e4:.0f}万")
        if premium is not None:
            parts.append(f"折溢价{premium:+.2f}%")
        ctx["大宗交易"] = " | ".join(parts) if parts else "有"

    # 涨速：最近 3 分钟价格变化率（eltdx 1 分钟线批量算）
    speed_val = (sector_data.get("speed") or {}).get(code)
    if speed_val is not None:
        ctx["涨速(%)"] = speed_val

    # 板块排名 & 板块内排名（条件 D「板块龙头」判定用）
    rank_item = (sector_data.get("ranks") or {}).get(code)
    if rank_item:
        if rank_item.get("板块") and ctx.get("所属板块") in ("—", "", None):
            ctx["所属板块"] = rank_item["板块"]
            ctx["所属行业"] = rank_item["板块"]
        if rank_item.get("板块排名") is not None:
            ctx["板块排名"] = rank_item["板块排名"]
        if rank_item.get("板块内排名") is not None:
            ctx["板块内排名"] = rank_item["板块内排名"]

    # ---- 板块归属与热度（用户需求：知道股在哪个板块、哪个板块有人炒）----
    # 板块归属用申万一级行业（东财 f100 / 申万映射），因此热度也优先用
    # **申万同口径**的实时行情（涨跌幅 + 在 31 个行业里的排名）；
    # 同花顺 90 个细分行业口径不同，只在名称能对上时作为补充。
    sec_heat = sector_data.get("heat") or {}
    sec_spot = sector_data.get("spot") or {}
    sector_name = ctx.get("所属板块")
    if sector_name not in ("—", "", None):
        sw_item = next(
            (v for v in sec_spot.values() if v.get("名称") == sector_name), None
        )
        if sw_item and sw_item.get("涨跌幅") is not None:
            rank = sw_item.get("排名")
            total = sw_item.get("总数")
            ctx["板块热度"] = (
                f"{sw_item['涨跌幅']:+.2f}% ({rank}/{total})" if rank
                else f"{sw_item['涨跌幅']:+.2f}%"
            )
        else:
            item = sec_heat.get(sector_name)
            if item:
                pct = item.get("涨跌幅")
                net = item.get("净额")
                parts = []
                if isinstance(pct, (int, float)):
                    parts.append(f"{pct:+.2f}%")
                if net is not None:
                    parts.append(f"净{net/1e8:+.2f}亿")
                leader = item.get("领涨股")
                if leader:
                    parts.append(f"领涨{leader}")
                ctx["板块热度"] = " ".join(parts)
    return ctx


def build_row(base: dict, ctx: dict, condition: str, stamp: str) -> dict:
    row = {field: "—" for field in MAIN_FIELDS}
    row.update(base)
    for key, value in ctx.items():
        if key in row:
            row[key] = value
    row["记录日期"] = stamp[:10]
    point = stamp.replace(" ", " ")
    row["选股条件"] = condition
    row["MACD口径"] = {
        "A": "日线=折中版+动能转强；15分钟=折中版+动能转强",
        "B": "日线=折中版；15分钟=折中版",
        "C": "日线=折中版；15分钟=折中版+动能转强",
        "D": "日线=折中版（板块龙头）",
    }.get(condition, "—")
    row["首次入选日期"] = stamp[:10]
    row["首次入选时间"] = stamp[11:16]
    row["最近入选时间"] = stamp[11:16]
    row["入选时点明细"] = point
    row["对比基准"] = "开盘价"
    # 高于基准(%)：现价相对开盘价的百分比，此前从未计算，恒为"—"。
    price = num(base.get("现价(元)"))
    base_price = num(base.get("基准价(元)"))
    if price is not None and base_price not in (None, 0):
        row["高于基准(%)"] = round((price - base_price) / base_price * 100, 2)
    row["跟踪状态"] = "待跟踪"
    return row


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False).stdout.strip()


def scan_tick(now: datetime) -> tuple[list[dict], str]:
    """扫描单个时刻：抓行情→筛选→enrich→写 csvA/B/C + 15分钟表。

    返回 (当日新增行, 日期文本)。不含归档/渲染/git/飞书，供单刻扫描与批量补全天
    复用；批量脚本循环调用它，最后统一 finish()。
    """
    stamp = now.strftime("%Y-%m-%d %H:%M")
    date_text = now.strftime("%Y-%m-%d")
    start = (now - timedelta(days=180)).strftime("%Y%m%d")
    end = now.strftime("%Y%m%d")
    # 15 分钟 K 线单日仅 16 根，达不到 macd() 要求的 30 根，导致 macd_15 恒为 None、
    # A/B/C 三套条件永远无法命中。改为取跨多日历史分钟线，最后一根即当前刻快照，
    # 这样 50 刻每一刻都能算出真实的 15 分钟（及 5 分钟）MACD 值。
    min_start = f"{(now - timedelta(days=MIN_HISTORY_DAYS)).strftime('%Y-%m-%d')} 09:30:00"
    min_end = f"{stamp}:00"

    print(f"[scan] start {stamp} dry_run={DRY_RUN}")
    spot_raw = client.fetch_spot()
    # 东财限流回退到新浪源时，量比/换手率/市值/振幅字段缺失，prefilter 会把所有
    # 候选过滤掉。此时跳过本刻并明确告警，绝不把"数据缺失"误判为"今日无信号"。
    if getattr(spot_raw, "empty", True) or "_degraded" in spot_raw.columns:
        print("[scan] 行情源降级（缺少量比/换手率/市值字段），本刻跳过，不推送")
        return [], date_text
    spot = client.normalize_spot(spot_raw)
    bases = [make_base(row) for _, row in spot.iterrows()]
    candidates = [base for base in bases if prefilter(base)]
    print(f"[scan] candidates={len(candidates)}")

    # ---- 可选：eltdx 批量预取日线/5分/15分（默认关闭，ELTDX_ENABLED=1 开启）----
    # 一次批量请求拉全候选池的三类 K 线，替代原本每只票 3 类逐只 HTTP 请求。
    # 筹码/资金流/财报不属于 K 线，仍走原逐只源。任何异常都静默回退，业务无感。
    pre_map: dict[str, dict] = {}
    if candidates and eltdx_source.enabled() and eltdx_source.available():
        try:
            _t0 = time.time()
            codes = [base["代码"] for base in candidates]
            daily_map = eltdx_source.fetch_daily_batch(codes, count=250, end=end)
            min5_map = eltdx_source.fetch_min_batch(codes, "5m", count=400, end=min_end)
            min15_map = eltdx_source.fetch_min_batch(codes, "15m", count=400, end=min_end)
            for code in codes:
                pre_map[code] = {
                    "daily": daily_map.get(code),
                    "5": min5_map.get(code),
                    "15": min15_map.get(code),
                }
            _hit = sum(1 for v in pre_map.values() if v["daily"] is not None and v["15"] is not None)
            print(f"[scan] eltdx batch: {_hit}/{len(codes)} codes in {time.time()-_t0:.1f}s")
            if _hit == 0:
                print("[scan] eltdx batch returned nothing, fallback to per-stock")
                pre_map = {}
        except Exception as exc:  # noqa: BLE001
            print(f"[scan] eltdx batch failed, fallback to per-stock: {type(exc).__name__}: {exc}")
            pre_map = {}
    elif candidates and eltdx_source.enabled() and not eltdx_source.available():
        print("[scan] ELTDX_ENABLED=1 but eltdx not installed, fallback to per-stock")

    # ---- 资金流批量预取（同花顺全市场，一次请求覆盖全部候选）----
    # 原逐只资金流走东财 push2his，实网长期限流 + 原代码参数名传错（symbol vs stock），
    # 导致「主力净流入」恒为「—」，B 条件第 6 项永远 False → B 永远 0 命中。
    # 同花顺一次返回全市场 ~5200 只的流入/流出/净额，约 8~10 秒，不限流。
    fund_batch: dict = {}
    if candidates:
        try:
            _t1 = time.time()
            from core.fund_flow_batch import fetch_fund_flow_batch
            fund_batch = fetch_fund_flow_batch()
            if fund_batch:
                _hit = sum(1 for b in candidates if b["代码"] in fund_batch)
                print(f"[scan] fund flow batch: {_hit}/{len(candidates)} codes in {time.time()-_t1:.1f}s")
            else:
                print("[scan] fund flow batch unavailable, fallback to per-stock")
        except Exception as exc:  # noqa: BLE001
            print(f"[scan] fund flow batch failed, fallback to per-stock: {type(exc).__name__}: {exc}")
            fund_batch = {}

    # ---- 补充字段批量预取（涨停池/龙虎榜/大宗交易）----
    # 这些字段原先恒为「—」（北向资金/龙虎榜/大宗交易/主力净占比/涨速/所属行业），
    # 现在用按日期区间的全市场批量接口一次补齐，整轮开销约 4 秒。
    extra: dict = {}
    if candidates:
        try:
            _t2 = time.time()
            from core import extra_fields as extra_mod
            _end = now.strftime("%Y%m%d")
            _start = (now - timedelta(days=10)).strftime("%Y%m%d")
            extra = {
                "zt": extra_mod.fetch_zt_pool_series(now.strftime("%Y-%m-%d"), 3),
                "lhb": extra_mod.fetch_lhb(_start, _end),
                "dzjy": extra_mod.fetch_dzjy(_start, _end),
            }
            print(f"[scan] extra fields batch: zt={len(extra['zt'])} lhb={len(extra['lhb'])} "
                  f"dzjy={len(extra['dzjy'])} in {time.time()-_t2:.1f}s")
        except Exception as exc:  # noqa: BLE001
            print(f"[scan] extra fields batch failed: {type(exc).__name__}: {exc}")
            extra = {}

    # ---- 涨速批量（eltdx 1 分钟线算最近 3 分钟价格变化率）----
    speed_map: dict = {}
    if candidates:
        try:
            _t4 = time.time()
            from core.extra_fields import fetch_speed_batch
            speed_map = fetch_speed_batch([b["代码"] for b in candidates], min_end)
            if speed_map:
                print(f"[scan] speed batch: {len(speed_map)}/{len(candidates)} codes "
                      f"in {time.time()-_t4:.1f}s")
        except Exception as exc:  # noqa: BLE001
            print(f"[scan] speed batch failed: {type(exc).__name__}: {exc}")

    # ---- 板块信息（行业归属已在 base + 同花顺行业热度 + 今日热点榜）----
    # 用户需求：知道股大概是哪个板块、哪个板块有人炒起来。
    # - 板块归属：东财直连快照 f100（新浪没有）→ 已在 make_base 写入
    # - 行业热度：同花顺行业资金流 90 个，0.38 秒
    # - 概念热点榜：同花顺概念资金流 387 个，0.84 秒
    sector_data: dict = {}
    if candidates:
        try:
            _t3 = time.time()
            from core import sector as sector_mod
            # 板块内排名需要全市场个股 + 行业归属 → 用快照算一次，全市场约 1~2 秒
            leader_ranks = sector_mod.compute_leader_ranks(spot)
            sector_data = {
                "heat": sector_mod.fetch_industry_heat(),
                "spot": sector_mod.fetch_sw_industry_spot(),
                "hot": sector_mod.fetch_hot_concepts(20) if sector_mod.is_hot_sector_enabled() else [],
                "speed": speed_map,
                "ranks": leader_ranks,
            }
            print(f"[scan] sector data: heat={len(sector_data['heat'])} "
                  f"hot={len(sector_data['hot'])} ranks={len(leader_ranks)} "
                  f"in {time.time()-_t3:.1f}s")
        except Exception as exc:  # noqa: BLE001
            print(f"[scan] sector data failed: {type(exc).__name__}: {exc}")
            sector_data = {"speed": speed_map}

    # 并发 enrich：单只票要取日线/5分/15分/筹码/资金流/财报等 6 类数据，含失败重试，
    # 串行 101 只需 20+ 分钟，2 分钟定时根本跑不完（上一轮没结束下一轮就排队）。
    # 各线程处理不同 code，缓存按 code 分文件、requests 无状态，可安全并发。
    # 并发上限收紧：线程过多 + numpy BLAS 内部多线程叠加，曾在 Actions 触发
    # Segmentation fault（exit 139）。分钟线切腾讯后单只更快，6 线程足够跑完，
    # 更稳。需要时可用 SCAN_WORKERS 环境变量覆盖（上限 12）。
    workers = max(1, min(12, int(os.environ.get("SCAN_WORKERS", "6"))))
    print(f"[scan] enrich workers={workers}")
    new_by_condition: dict[str, list[dict]] = {"A": [], "B": [], "C": [], "D": []}
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        future_map = {
            pool.submit(enrich, base["代码"], start, end, min_start, min_end,
                        pre_map.get(base["代码"]), fund_batch,
                        to_float(base.get("现价(元)")), extra, sector_data): base
            for base in candidates
        }
        for future in as_completed(future_map):
            base = future_map[future]
            done += 1
            try:
                ctx = future.result()
            except Exception as exc:  # noqa: BLE001
                print(f"[scan] enrich failed {base['代码']}: {exc}")
                continue
            # 字段优先级（按数据源口径的准确度，不是简单谁有值谁赢）：
            # - 主力净流入/占比：base 的东财直连 f62/f184（东财「主力」大单口径）
            #   优先于 ctx 的同花顺全资金净额——东财口径更贴近选股语义。
            # - 扣非净利润/资产负债率：ctx 的东财财报（datacenter-web）优先于 base 的妙想。
            # - MA5：ctx 的本地日线计算优先。
            # 缺一补一：任何一方为「—」时用另一方兜底。
            if to_float(base.get("主力净流入(万)")) is not None:
                ctx["主力净流入(万)"] = base["主力净流入(万)"]
            elif to_float(ctx.get("主力净流入(万)")) is None:
                ctx["主力净流入(万)"] = base.get("主力净流入(万)", "—")
            if to_float(base.get("主力净占比(%)")) is not None:
                ctx["主力净占比(%)"] = base["主力净占比(%)"]
            for _k in ("扣非净利润(亿)", "资产负债率(%)", "MA5(元)"):
                if to_float(ctx.get(_k)) is None and to_float(base.get(_k)) is not None:
                    ctx[_k] = base[_k]
            for condition in ("A", "B", "C", "D"):
                if evaluate(condition, base, ctx):
                    new_by_condition[condition].append(build_row(base, ctx, condition, stamp))
            if done % 20 == 0 or done == len(candidates):
                print(f"[scan] enriched {done}/{len(candidates)}")

    all_new: list[dict] = []
    for condition, new_rows in new_by_condition.items():
        existing = read_csv(main_path(condition))
        # 当日新增判定：只有合并前 (代码, 条件, 首次入选日期) 尚不存在，才算"新增"。
        # 否则同一只票在后续每个刻都会被重复推送"当日新增"卡片。
        existing_keys = {row_key(row) for row in existing}
        daily_new = [row for row in new_rows if row_key(row) not in existing_keys]
        merged = merge_rows(existing, new_rows)
        write_csv(main_path(condition), merged, MAIN_FIELDS)
        write_csv(derived_path(condition), derive_15min(merged), DERIVED_FIELDS)
        all_new.extend(daily_new)
        print(f"[scan] {condition}: hits={len(new_rows)} daily_new={len(daily_new)} total={len(merged)}")
    return all_new, date_text


def finish(all_new: list[dict], date_text: str, stamp: str, tick: str, *, do_backfill: bool, send_card: bool = True) -> None:
    """收尾：归档→渲染→(可选收盘)次日回填→git push→飞书。单刻与批量补录共用。"""
    # 按日归档：把当天最终选股结果固化到 archive/<日期>/，永久留存。
    # 每刻覆盖写同一目录，收盘后即为当天完整快照；跨天自动新建目录。
    # 与 data/ 滚动主表分离，用户清空 data/ 不影响归档历史。
    if not DRY_RUN:
        archive_day(date_text)
        archive_index()
    render_all()
    print(f"[scan] new hits={len(all_new)}")

    # 收盘刻（15:00）顺带回填历史行的次日表现，避免"次日收盘/策略收益/跟踪状态"
    # 永远为"—"。必须在 git 提交之前执行，让回填结果随本次扫描一起提交、部署。
    if do_backfill and not DRY_RUN:
        try:
            from scripts.backfill import backfill_all
            n = backfill_all(date_text)
            print(f"[scan] backfilled next-day rows: {n}")
            archive_day(date_text)  # 回填改了次日表现，重归档让快照包含最终结果
            render_all()  # 回填改了数据，重新生成页面
        except Exception as exc:  # noqa: BLE001
            print(f"[scan] backfill failed (non-fatal): {exc}")

    if DRY_RUN:
        print("[scan] dry run, skip git/pages/feishu")
        return

    if LOCAL_MODE:
        # 本地部署：数据已落到本地 CSV/archive/web，无需 git push，也不推 Pages。
        print("[scan] LOCAL_MODE=1, skip git push (local files updated)")
    elif git("status", "--porcelain"):
        git("add", "-A")
        git("commit", "-m", f"chore: scan {stamp}")
        git("push", "origin", "HEAD")
        print("[scan] pushed; pages deploy runs in the deploy job")
    else:
        print("[scan] no data changes")
    if send_card and all_new:
        send_daily_card(all_new, date_text, tick)


def close_day(now: datetime) -> None:
    """收盘保险丝：独立补做 15:00 收尾，防 15:00 扫描轮被 concurrency 取消。

    由 close.yml 在 15:30（北京时间）触发，与 2 分钟扫描用不同 concurrency group。
    做两件事（幂等，重复跑不产生脏数据）：
      1) 若当天 15:00 最终时点尚未写入 CSV，补扫一次 15:00（补上最后时点的命中）；
      2) 无论 1) 是否执行，都跑一次次日回填——回填只依赖"入选日<今天"的行，
         与 15:00 扫描是否成功无关，因此能把被取消那轮的回填稳稳补上。
    最后统一归档→渲染→git push（由 close.yml 的 deploy job 部署）。
    """
    date_text = now.strftime("%Y-%m-%d")
    real_now = datetime.now(CST)
    print(f"[close] start {date_text} (real now {real_now:%Y-%m-%d %H:%M})")
    all_new: list[dict] = []

    # 【关键守卫】目标收盘时刻必须已经过去，才允许补扫 15:00。
    # GitHub schedule 延迟很常见：15:30 的 close 任务可能第二天早上才真正跑。
    # 若此时仍按"{今天} 15:00"补扫，scan_tick 抓到的是当天早上（实为昨收）的
    # 实时快照，却盖上今天 15:00 的时间戳写入 CSV/页面——这正是"昨天15点内容
    # 被写成今天15点"的根因。延迟到收盘前运行时，坚决跳过 15:00 补扫。
    # 注意：手动补历史日期（close_date=过去某天）时 target_close < real_now，
    # 守卫放行，不影响正常补录。
    target_close = datetime.strptime(f"{date_text} 15:00", "%Y-%m-%d %H:%M").replace(tzinfo=CST)
    if target_close > real_now:
        print(f"[close] 目标收盘 {target_close:%Y-%m-%d %H:%M} 尚未到来"
              f"（真实当前 {real_now:%Y-%m-%d %H:%M}），整体跳过收盘收尾，"
              f"不补扫/不回填/不归档/不推送，以防把隔夜快照写成今日收盘")
        return
    else:
        # 1) 补扫 15:00：检查任一份主表是否已有当天的 15:00 时点。
        need_scan = False
        for condition in ("A", "B", "C"):
            for row in read_csv(main_path(condition)):
                if str(row.get("记录日期", ""))[:10] == date_text and "15:00" in str(row.get("入选时点明细", "")):
                    break
            else:
                continue
            break
        else:
            need_scan = True
    if need_scan:
        close_now = target_close
        print(f"[close] 15:00 tick missing, rescanning")
        all_new, _ = scan_tick(close_now)
    else:
        print(f"[close] 15:00 tick already present or future, skip rescan")

    # 2) 统一收尾（含次日回填）。回填幂等：已完成的行会被跳过。
    finish(all_new, date_text, f"{date_text} 15:30", "15:30", do_backfill=True)


def main() -> None:
    now = resolve_now()
    # 【交易日守卫】非交易日大盘不成交，快照停在上一交易日收盘价；此时扫描会把
    # 昨天的收盘数据盖上今天的时间戳，当成"当日新增"写库并推飞书（用户实测周六
    # 补 15:00 收到昨天卡片）。FORCE=1 可显式绕过（仅限确需调试）。
    if not is_trading_day(now.date()) and not os.environ.get("FORCE", ""):
        print(f"[scan] {now:%Y-%m-%d} 非交易日（周末/节假日），跳过扫描与推送，"
              f"避免把上一交易日快照写成今日数据（确需强制请设 FORCE=1）")
        return
    # 收盘保险丝模式：只补收尾，不进刻点白名单守卫。
    if os.environ.get("CLOSE_DAY", "").lower() in {"1", "true", "yes"}:
        close_day(now)
        return
    # 【未来时刻守卫】定时若被延迟到次日早上才跑，resolve_now() 取到的是早上时间，
    # 本身不会踩到 15:00；但手动补扫若误填了"今天15:00"而实际还没到点，同样会把
    # 隔夜快照写成今日收盘。这里对"目标时刻晚于真实当前"的情形统一拒绝。
    real_now = datetime.now(CST)
    if now > real_now + timedelta(minutes=1) and not os.environ.get("FORCE", ""):
        print(f"[scan] 目标时刻 {now:%Y-%m-%d %H:%M} 晚于真实当前 {real_now:%Y-%m-%d %H:%M}，"
              f"拒绝把隔夜/未到点数据写成该时刻，跳过（确需补录请设 FORCE=1 或 CLOSE_DAY）")
        return
    tick = now.strftime("%H:%M")
    if tick not in TICKS_50 and not os.environ.get("FORCE", ""):
        print(f"[scan] {tick} not in 50 ticks, skip")
        return
    all_new, date_text = scan_tick(now)
    finish(all_new, date_text, now.strftime("%Y-%m-%d %H:%M"), tick, do_backfill=(tick == "15:00"))


if __name__ == "__main__":
    main()
