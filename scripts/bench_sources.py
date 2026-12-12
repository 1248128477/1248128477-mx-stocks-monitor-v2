#!/usr/bin/env python3
"""数据源基准测试 v2：测项目**实际使用的代码路径**，逐项给出可用性/速度/表头。

用法: python scripts/bench_sources.py
"""
import sys
import time

sys.path.insert(0, ".")
from core import akshare_client as client
from core import eltdx_source as ex
from core.fund_flow_batch import fetch_fund_flow_batch

CODEL = "600519"


def bench(label, fn, show_cols=8):
    t = time.time()
    try:
        df = fn()
        el = time.time() - t
        # 批量接口返回 dict[code, DataFrame]，统一折算成「总行数」来展示
        if isinstance(df, dict):
            frames = [v for v in df.values() if v is not None and getattr(v, "empty", True) is False]
            if not frames:
                print(f"{label:38s} {'EMPTY':6s} {el:7.2f}s")
                return df, el
            cols = ",".join(str(c) for c in list(frames[0].columns)[:show_cols])
            print(f"{label:38s} {'OK':6s} {el:7.2f}s {len(frames):3d}只/{sum(len(f) for f in frames):5d}行  {cols}")
            return df, el
        if df is None:
            print(f"{label:38s} {'NONE':6s} {el:7.2f}s")
            return None, el
        if getattr(df, "empty", True):
            print(f"{label:38s} {'EMPTY':6s} {el:7.2f}s")
            return df, el
        cols = ",".join(str(c) for c in list(df.columns)[:show_cols])
        print(f"{label:38s} {'OK':6s} {el:7.2f}s {len(df):6d}行  {cols}")
        return df, el
    except Exception as e:
        el = time.time() - t
        msg = str(e).replace("\n", " ")[:55]
        print(f"{label:38s} {'ERR':6s} {el:7.2f}s  {type(e).__name__}: {msg}")
        return None, el


print("=" * 110)
print("一、行情快照（全市场）")
print("=" * 110)
bench("新浪全量快照 _spot_sina_full", client._spot_sina_full, 10)
bench("东财全量快照 spot_em", lambda: client.ak.stock_zh_a_spot_em(), 10)

print()
print("=" * 110)
print("二、日线（单只）")
print("=" * 110)
bench("腾讯日线 hist_tx", lambda: client.ak.stock_zh_a_hist_tx(
    symbol="sh600519", start_date="20260601", end_date="20261211", adjust="qfq"), 10)
bench("新浪日线直连 _daily_sina_direct", lambda: client._daily_sina_direct(
    CODEL, "20260601", "20261211"), 10)
bench("东财日线 hist_em", lambda: client.ak.stock_zh_a_hist_em(
    symbol=CODEL, period="daily", start_date="20260601", end_date="20261211", adjust="qfq"), 10)
bench("eltdx 日线批量(3只)", lambda: ex.fetch_daily_batch(
    ["600519", "000001", "601318"], count=250, end="2026-12-11"), 10)

print()
print("=" * 110)
print("三、分钟线（单只 15 分钟）")
print("=" * 110)
bench("腾讯分钟线直连 _min_tencent_direct", lambda: client._min_tencent_direct(CODEL, "15"), 10)
bench("新浪分钟线直连 _min_sina_direct", lambda: client._min_sina_direct(CODEL, "15"), 10)
bench("eltdx 分钟线批量(3只)", lambda: ex.fetch_min_batch(
    ["600519", "000001", "601318"], "15m", count=400, end="2026-12-11 15:00"), 10)

print()
print("=" * 110)
print("四、资金流（B 条件必需）")
print("=" * 110)
bench("同花顺全市场批量 fund_flow_batch", fetch_fund_flow_batch, 4)
bench("东财逐只 hist_em(参数已修正)", lambda: client.ak.stock_fund_flow_individual_hist_em(
    stock=CODEL, market="sh"), 10)

print()
print("=" * 110)
print("五、筹码分布（C 条件必需）")
print("=" * 110)
bench("东财筹码 cyq_em", lambda: client.ak.stock_cyq_em(symbol=CODEL, adjust=""), 10)

print()
print("=" * 110)
print("六、财报（B 条件必需）")
print("=" * 110)
bench("东财财报 financial_abstract", lambda: client.ak.stock_financial_abstract(symbol=CODEL), 8)
