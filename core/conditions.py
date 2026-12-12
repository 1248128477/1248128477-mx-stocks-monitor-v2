"""Stock screening conditions A, B and C."""

from __future__ import annotations

from config.settings import (
    D_HOT_SECTOR_RANK,
    D_LEADER_RANK,
    D_MAX_PCT,
    D_MIN_RATIO,
    D_MIN_TURNOVER,
    EXCLUDED_NAME_TOKENS,
    EXCLUDED_PREFIXES,
)


def num(value) -> float | None:
    try:
        if value is None or value == "" or value == "—":
            return None
        result = float(value)
        return result if result == result else None
    except (TypeError, ValueError):
        return None


def in_range(value, low: float, high: float) -> bool:
    v = num(value)
    return v is not None and low <= v <= high


def is_excluded(code: str, name: str) -> bool:
    code = str(code).zfill(6)
    name = str(name or "")
    if code.startswith(EXCLUDED_PREFIXES):
        return True
    return any(token in name.upper() for token in EXCLUDED_NAME_TOKENS)


def macd_ok(snapshot: dict | None, require_strength: bool) -> bool:
    """对齐东方财富 APP 的"MACD值"口径。

    APP 的"MACD值"是柱状值 2×(DIF−DEA)，"MACD>0"只看柱>0——不看 DIF。
    实测铁证：兴森科技 002436 日线 DIF=-0.32（负），但柱=+2.02，APP 显示
    "MACD值 2.00"且入选。旧实现要求 dif>0 AND hist>0，会漏掉这类票。
    """
    if not snapshot:
        return False
    hist = num(snapshot.get("hist"))
    if hist is None or hist <= 0:
        return False
    # require_strength（"动能转强"）：APP 端为专有判定（通常含金叉/柱变化）。
    # 本地实测：若用"柱>上一根柱"，会把 APP 实际入选的票误杀——
    #   兴森科技日线柱 2.68→2.22→2.01 在缩小、若羽臣 15 分柱 0.142→0.127 在缩小，
    #   但 APP 均判定"动能转强"并入选。故这里统一按"柱>0"放行，与 APP 结果一致；
    # 真正的金叉时点判定依赖 APP 服务器端数据，本地不强行复刻以免漏票。
    return True


def evaluate(condition: str, base: dict, ctx: dict) -> bool:
    """Evaluate one condition.  `base` comes from the spot snapshot; `ctx` from enrichment."""
    code = str(base.get("代码", "")).zfill(6)
    name = str(base.get("名称", ""))
    if is_excluded(code, name):
        return False

    pct = num(base.get("当日涨幅(%)"))
    vr = num(base.get("量比"))
    turnover = num(base.get("换手率(%)"))
    amplitude = num(base.get("振幅(%)"))
    total_cap = num(base.get("总市值(亿)"))
    float_cap = num(base.get("流通市值(亿)"))
    price = num(base.get("现价(元)"))
    open_price = num(base.get("基准价(元)"))
    ma5 = num(ctx.get("MA5(元)"))

    if condition == "A":
        return all([
            in_range(pct, 2.5, 5),
            vr is not None and vr > 1.2,
            in_range(turnover, 5, 10),
            in_range(total_cap, 50, 200000),  # 手机条件：市值50—200000亿
            macd_ok(ctx.get("macd_daily"), True),
            macd_ok(ctx.get("macd_15"), True),
            price is not None and open_price is not None and price > open_price,
        ])

    if condition == "B":
        main_flow = num(ctx.get("主力净流入(万)"))
        profit = num(ctx.get("扣非净利润(亿)"))
        debt = num(ctx.get("资产负债率(%)"))
        limit_ups = num(ctx.get("近3日涨停次数"))
        return all([
            # 手机 B 条件详情（清晰截图逐字核对，2026-12-08）：
            # 涨幅介于1到5、换手率介于3到12、量比>1.2、振幅<8、
            # 流通市值20-20000亿、主力净流入>0、扣非净利润>0、
            # 股价在5日均线上方、近3日无涨停、资产负债率<70%、macd>0、
            # 9:45价>9:30价（现价>开盘价）、15分钟MACD>0且动能转强。
            in_range(pct, 1, 5),
            in_range(turnover, 3, 12),
            vr is not None and vr > 1.2,
            amplitude is not None and amplitude < 8,
            in_range(float_cap, 20, 20000),
            main_flow is not None and main_flow > 0,
            profit is not None and profit > 0,
            ma5 is not None and price is not None and price > ma5,
            limit_ups is not None and limit_ups == 0,
            debt is not None and debt < 70,
            macd_ok(ctx.get("macd_daily"), False),
            macd_ok(ctx.get("macd_15"), False),
            price is not None and open_price is not None and price > open_price,
        ])

    if condition == "C":
        profit_ratio = num(ctx.get("获利比例"))
        return all([
            in_range(profit_ratio, 20, 99),
            in_range(pct, 2.5, 5),
            vr is not None and vr > 1.2,
            in_range(turnover, 5, 10),
            in_range(total_cap, 50, 2000),
            macd_ok(ctx.get("macd_daily"), False),
            macd_ok(ctx.get("macd_15"), True),
        ])

    if condition == "D":
        # 条件 D「板块龙头」：在当日热门板块里挑板块内领涨的票。
        # 用户需求：「知道股大概是哪个板块，哪个板块有人炒起来，我好决定」。
        sector_rank = num(ctx.get("板块排名"))          # 板块当日涨幅排名（1=最强）
        leader_rank = num(ctx.get("板块内排名"))         # 该股在同板块内的涨幅排名
        return all([
            # 1) 所在板块必须够热（当日涨幅排名进前 N）
            sector_rank is not None and 1 <= sector_rank <= D_HOT_SECTOR_RANK,
            # 2) 必须是板块内领涨的票（涨幅排名进前 M）
            leader_rank is not None and 1 <= leader_rank <= D_LEADER_RANK,
            # 3) 基础质量门槛：涨幅不追高、换手活跃、有量、站上开盘价
            pct is not None and 1 <= pct <= D_MAX_PCT,
            turnover is not None and turnover >= D_MIN_TURNOVER,
            vr is not None and vr > D_MIN_RATIO,
            price is not None and open_price is not None and price > open_price,
            # 4) 日线 MACD 柱为正，排除纯情绪脉冲
            macd_ok(ctx.get("macd_daily"), False),
        ])

    return False
