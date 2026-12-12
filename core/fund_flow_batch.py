"""全市场资金流批量源（同花顺）。

为什么需要它
------------
B 条件要求「主力净流入 > 0」，必须拿到资金流数据。原实现走东财
`stock_fund_flow_individual_hist_em` 逐只请求，有三个致命问题：

1. **参数名错误**：该函数的形参是 `stock`，不是 `symbol`。代码传 `symbol=code`
   会抛 `TypeError`，被 except 吞掉 → `fetch_fund_flow` 永远返回 None →
   B 条件「主力净流入>0」恒为 False → **B 条件永远 0 命中**。
2. **走东财 push2his**：实网长期返回 `Push2RateLimitError`（IP 被限流），
   即使修好参数名也拿不到数据。
3. **逐只请求**：每只票一次请求，100+ 候选就是 100+ 次网络往返。

本模块改用同花顺 `stock_fund_flow_individual_ths(symbol='即时')`：
**一次请求返回全市场 ~5200 只股票的流入/流出/净额**，本地 8~10 秒搞定，
且不走东财、不限流、无需逐只请求。

字段说明（源表列）：
    股票代码 / 股票简称 / 最新价 / 涨跌幅 / 换手率 /
    流入资金 / 流出资金 / 净额 / 成交额
其中「净额」就是资金净流入（正=净流入，负=净流出），是 B 条件所需的量。
"""

from __future__ import annotations

import os
import re

import pandas as pd

from core import akshare_client as client

# 源表列名 → 项目内部统一命名
_NUM_RE = re.compile(r"^\s*(-?[\d,.]+)\s*(万|亿)?\s*$")


def _to_yuan(text) -> float | None:
    """把 '4.79亿' / '9549.06万' / '1,234.5' 统一转成元。"""
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = str(text).strip()
    if not s or s in {"-", "—", "--"}:
        return None
    m = _NUM_RE.match(s)
    if not m:
        return None
    try:
        value = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    unit = m.group(2)
    if unit == "万":
        return value * 1e4
    if unit == "亿":
        return value * 1e8
    return value


def fetch_fund_flow_batch() -> dict[str, dict]:
    """一次拉全市场资金流，返回 {代码: {净额(元), 流入(元), 流出(元), 成交额(元)}}。

    失败返回空 dict（调用方应回退逐只源或跳过该字段）。
    """
    fn = getattr(client.ak, "stock_fund_flow_individual_ths", None)
    if not callable(fn):
        return {}
    key = "fund_flow_all_ths"
    cached = client.read_cache(key, 60)
    if cached is not None:
        try:
            return {str(k): v for k, v in cached.items()}
        except Exception:  # noqa: BLE001
            pass
    try:
        df = fn(symbol="即时")
    except Exception as exc:  # noqa: BLE001
        print(f"[fund-ths] batch fetch failed: {type(exc).__name__}: {str(exc)[:120]}")
        return {}
    if df is None or df.empty:
        print("[fund-ths] batch returned empty")
        return {}
    if "股票代码" not in df.columns or "净额" not in df.columns:
        print(f"[fund-ths] unexpected columns: {list(df.columns)[:12]}")
        return {}

    out: dict[str, dict] = {}
    for _, row in df.iterrows():
        code = str(row.get("股票代码", "")).strip().zfill(6)
        if not code or code == "000000":
            continue
        net = _to_yuan(row.get("净额"))
        if net is None:
            continue
        out[code] = {
            "净额": net,
            "流入": _to_yuan(row.get("流入资金")),
            "流出": _to_yuan(row.get("流出资金")),
            "成交额": _to_yuan(row.get("成交额")),
        }
    client.write_cache(key, out)
    print(f"[fund-ths] batch ok: {len(out)} codes")
    return out


def enrich_batch(batch: dict[str, dict], ctx: dict, code: str) -> None:
    """把批量资金流写进 ctx（字段名与逐只源保持一致）。"""
    item = batch.get(str(code).zfill(6))
    if not item:
        return
    net = item.get("净额")
    if net is None:
        return
    # 逐只源里「主力净流入(万)」单位是万元；此处「净额」是全资金净流入，语义更接近
    # 东财口径的「主力净流入」，同样换算成万元写入，量级一致可直接比较。
    ctx["主力净流入(万)"] = round(net / 1e4, 2)
    # 主力净占比 = 净额 / 成交额（东财口径的「主力净流入-净占比」同义）。
    turnover = item.get("成交额")
    if turnover:
        ctx["主力净占比(%)"] = round(net / turnover * 100, 2)
