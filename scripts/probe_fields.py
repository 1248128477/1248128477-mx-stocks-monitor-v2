#!/usr/bin/env python3
"""表头字段补齐探测：测哪些接口能拿到 MAIN_FIELDS 里缺失的字段。"""
import sys
import time

sys.path.insert(0, ".")
import akshare as ak

CODES = ["600519", "000001", "601318"]


def probe(label, fn):
    t = time.time()
    try:
        df = fn()
        el = time.time() - t
        if df is None:
            print(f"{label:44s} {'NONE':6s} {el:6.2f}s")
            return
        if getattr(df, "empty", True):
            print(f"{label:44s} {'EMPTY':6s} {el:6.2f}s")
            return
        cols = ",".join(str(c) for c in list(df.columns)[:10])
        print(f"{label:44s} {'OK':6s} {el:6.2f}s {len(df):5d}行  {cols}")
    except Exception as e:
        el = time.time() - t
        print(f"{label:44s} {'ERR':6s} {el:6.2f}s  {type(e).__name__}: {str(e)[:60]}")


print("=" * 112)
print("目标字段：主力净占比 / 涨速 / 所属行业 / 北向资金 / 龙虎榜 / 大宗交易 / 近3日涨停")
print("=" * 112)

print("\n--- 主力净占比 ---")
probe("同花顺资金流(即时,已有)", lambda: ak.stock_fund_flow_individual_ths(symbol="即时"))
probe("东财资金流个股(限流?)", lambda: ak.stock_fund_flow_individual_hist_em(stock="600519", market="sh"))
probe("东财资金流大盘 main_em", lambda: ak.stock_fund_flow_main_em(symbol="全部股票"))

print("\n--- 涨速 / 实时快照扩展 ---")
probe("东财盘口快照 spot_em", lambda: ak.stock_zh_a_spot_em())
probe("新浪全量快照 spot_sina", lambda: ak.stock_zh_a_spot_sina())
probe("腾讯实时快照(自建)", lambda: None)

print("\n--- 所属行业 ---")
probe("东财行业板块 stock_board_industry_name_em", lambda: ak.stock_board_industry_name_em())
probe("个股行业 stock_individual_info_em", lambda: ak.stock_individual_info_em(symbol="600519"))
probe("申万行业 stock_industry_category_cninfo", lambda: ak.stock_industry_category_cninfo(symbol="巨潮行业分类标准"))
probe("同花顺个股 stock_individual_basic_info_xq", lambda: ak.stock_individual_basic_info_xq(symbol="SH600519"))

print("\n--- 北向资金 ---")
probe("东财沪深港通个股 stock_hsgt_individual_em", lambda: ak.stock_hsgt_individual_em(market="北向持股", indicator="今日排行"))
probe("东财北向历史 stock_hsgt_hist_em", lambda: ak.stock_hsgt_hist_em(symbol="北向资金"))

print("\n--- 龙虎榜 ---")
probe("东财龙虎榜详情 stock_lhb_detail_em", lambda: ak.stock_lhb_detail_em(start_date="20261201", end_date="20261212"))
probe("东财个股龙虎榜 stock_lhb_stock_detail_em", lambda: ak.stock_lhb_stock_detail_em(symbol="600519", date="20261211", flag="买入"))

print("\n--- 大宗交易 ---")
probe("东财大宗交易 stock_dzjy_mrmx", lambda: ak.stock_dzjy_mrmx(start_date="20261201", end_date="20261212"))

print("\n--- 涨停 / 情绪 (近3日涨停次数) ---")
probe("东财涨停板行情 stock_zt_pool_em", lambda: ak.stock_zt_pool_em(date="20261211"))
probe("新浪涨停 stock_zh_a_tick_tx_js", lambda: None)

print("\n--- 财务报表(已可用,查更多指标) ---")
probe("东财财报摘要", lambda: ak.stock_financial_abstract(symbol="600519"))
