#!/usr/bin/env python3
"""生成自洽的演示样例 CSV（Windows 张 Redis 无法联网时的离线展示数据）。

修复要点：
- 只用主板股票，排除 300/301/688/689/8/4 开头及 ST/退，符合 A/B/C 排除规则；
- 入选时点明细按时刻升序、去重，入选次数与时点数量一致；
- 首次入选时间=最早时点、最近入选时间=最晚时点；
- 补齐"高于基准(%)"、次日收盘/最高/策略收益、跟踪状态等此前恒为"—"的字段；
- 15 分钟派生表从主表按 SLOTS_18 严格派生，同一时刻同一股票只出现一次。
生成后调用 render_all() 重建页面。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import DERIVED_FIELDS, MAIN_FIELDS, SLOTS_18  # noqa: E402
from core.data_store import derive_15min, main_path, derived_path, write_csv  # noqa: E402
from core.renderer import render_all  # noqa: E402

# 主板股票池（代码 / 名称 / 上市板块 / 所属行业 / 现价 / 开盘价 / 总市值亿 / 流通市值亿）
POOL = [
    ("000001", "平安银行", "深交所主板", "金融-银行", 12.16, 11.90, 2365.0, 2360.0),
    ("002475", "立讯精密", "深交所主板", "电子-消费电子", 41.20, 40.10, 2980.0, 2900.0),
    ("600519", "贵州茅台", "上交所主板", "食品饮料-白酒", 1520.0, 1500.0, 19100.0, 19100.0),
    ("600036", "招商银行", "上交所主板", "金融-银行", 38.60, 38.00, 9740.0, 8100.0),
    ("000333", "美的集团", "深交所主板", "家用电器-白电", 72.30, 71.20, 5520.0, 5000.0),
    ("002594", "比亚迪", "深交所主板", "汽车-整车", 268.0, 262.0, 7800.0, 3400.0),
    ("601012", "隆基绿能", "上交所主板", "电力设备-光伏", 18.45, 18.10, 1400.0, 1390.0),
    ("000858", "五粮液", "深交所主板", "食品饮料-白酒", 132.0, 130.0, 5120.0, 5120.0),
]

# 每套条件使用的 18 刻子集（升序），模拟"多日期、多时刻"
DATES = ["2026-12-07", "2026-12-04", "2026-12-03"]
SLOT_SETS = [
    ["09:30", "09:45", "10:15", "13:45", "15:00"],
    ["09:30", "10:00", "10:45", "14:15"],
    ["09:45", "11:30", "13:00", "14:45", "15:00"],
]

MACD_LABEL = {
    "A": "日线=折中版+动能转强；15分钟=折中版+动能转强",
    "B": "日线=折中版；15分钟=折中版",
    "C": "日线=折中版；15分钟=折中版+动能转强",
}


def make_row(code, name, board, industry, price, open_p, total_cap, float_cap,
             condition, date, slot, idx):
    row = {f: "—" for f in MAIN_FIELDS}
    row.update({
        "代码": code, "名称": name, "上市板块": board, "所属行业": industry,
        "记录日期": date, "选股条件": condition,
        "现价(元)": price, "基准价(元)": open_p, "对比基准": "开盘价",
        "高于基准(%)": round((price - open_p) / open_p * 100, 2),
        "当日涨幅(%)": round((price / open_p - 1) * 100 + 0.4, 2),
        "总市值(亿)": total_cap, "流通市值(亿)": float_cap,
        "量比": 1.3 + (idx % 5) * 0.1, "换手率(%)": 5.0 + (idx % 6) * 0.6,
        "振幅(%)": 3.0 + (idx % 4) * 0.8, "成交额(万)": 12000 + idx * 850,
        "主力净流入(万)": 800 + idx * 60, "主力净占比(%)": 3.5 + idx * 0.2,
        "MACD": round(0.08 + idx * 0.011, 3),
        "MACD柱": round(0.02 + idx * 0.004, 3),
        "上一根MACD柱": round(0.01 + idx * 0.003, 3),
        "15分钟MACD": round(0.05 + idx * 0.009, 3),
        "15分钟MACD柱": round(0.015 + idx * 0.003, 3),
        "15分钟上一根MACD柱": round(0.010 + idx * 0.002, 3),
        "5分钟MACD": round(0.03 + idx * 0.005, 3),
        "5分钟涨跌幅(%)": round(0.3 + idx * 0.05, 2),
        "5分钟收盘价(元)": price,
        "15分钟涨跌幅(%)": round(0.5 + idx * 0.06, 2),
        "15分钟收盘价(元)": price,
        "获利比例": 40.0 + (idx % 8) * 5,
        "平均成本(元)": round(price * 0.94, 2),
        "90成本-低(元)": round(price * 0.88, 2), "90成本-高(元)": round(price * 1.02, 2),
        "70成本-低(元)": round(price * 0.92, 2), "70成本-高(元)": round(price * 0.98, 2),
        "MA5(元)": round(price * 0.985, 2),
        "扣非净利润(亿)": 30.0 + idx * 2, "资产负债率(%)": 30.0 + (idx % 5) * 4,
        "MACD口径": MACD_LABEL[condition], "跟踪状态": "已完成",
        "次日收盘价(元)": round(price * 1.012, 2),
        "次日收盘(%)": round(1.2 + idx * 0.1, 2),
        "次日最高(%)": round(1.8 + idx * 0.1, 2),
        "策略收益(%)": round(1.2 + idx * 0.1, 2),
    })
    return row


def build_condition(condition: str):
    rows = []
    idx = 0
    for di, date in enumerate(DATES):
        slots = SLOT_SETS[di % len(SLOT_SETS)]
        for si, stock in enumerate(POOL):
            code, name, board, industry, price, open_p, total_cap, float_cap = stock
            # 每只股票并非每个日期都入选，做一点稀疏化，保证"有时刻的展示、没有不展示"
            if (si + di) % 4 == 3:
                continue
            pts = [f"{date} {s}" for s in slots]
            row = make_row(code, name, board, industry, price, open_p, total_cap,
                           float_cap, condition, date, slots[0], idx)
            row["入选次数"] = len(pts)
            row["首次入选日期"] = date
            row["首次入选时间"] = slots[0]
            row["最近入选时间"] = slots[-1]
            row["入选时点明细"] = ";".join(pts)
            rows.append(row)
            idx += 1
    return rows


def main():
    for condition in ("A", "B", "C"):
        rows = build_condition(condition)
        write_csv(main_path(condition), rows, MAIN_FIELDS)
        write_csv(derived_path(condition), derive_15min(rows), DERIVED_FIELDS)
        print(f"[samples] {condition}: 主表 {len(rows)} 行, 派生 {len(derive_15min(rows))} 行")
    render_all()
    print("[samples] 页面已重建")


if __name__ == "__main__":
    main()
