"""Stock screening conditions A, B and C."""

from __future__ import annotations

from config.settings import EXCLUDED_NAME_TOKENS, EXCLUDED_PREFIXES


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
    if not snapshot:
        return False
    dif = num(snapshot.get("dif"))
    hist = num(snapshot.get("hist"))
    if dif is None or hist is None or dif <= 0 or hist <= 0:
        return False
    if require_strength:
        prev = num(snapshot.get("prev_hist"))
        return prev is not None and hist > prev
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
            in_range(total_cap, 50, 20000),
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
            in_range(pct, 2, 5),
            in_range(turnover, 3, 12),
            vr is not None and vr > 1.2,
            amplitude is not None and amplitude < 8,
            in_range(float_cap, 50, 20000),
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

    return False
