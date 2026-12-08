#!/usr/bin/env python3
"""回填次日表现字段（次日收盘%、次日收盘价、次日最高%、策略收益%、跟踪状态）。

主表里的"次日收盘(%)/次日最高(%)/策略收益(%)/跟踪状态"此前从未被写入，永远是
"—"。本脚本扫描每份主表中"待跟踪"且入选日期早于今天的行，用 akshare 日线数据
找到入选日之后的第一个交易日，回填次日表现，并同步刷新 18 刻派生表。

用法（通常在收盘后、扫描完成后执行；也可由 cron-job.org 单独触发）：
    python scripts/backfill.py
    BACKFILL_NOW="2026-12-08 15:30" python scripts/backfill.py  # 指定当前时间
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import CST, DERIVED_FIELDS, MAIN_FIELDS  # noqa: E402
from core import akshare_client as client  # noqa: E402
from core.conditions import num  # noqa: E402
from core.data_store import (  # noqa: E402
    derive_15min, main_path, derived_path, read_csv, write_csv,
)

CONDITIONS = ("A", "B", "C")


def resolve_today() -> datetime:
    raw = os.environ.get("BACKFILL_NOW", "").strip()
    if raw:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M").replace(tzinfo=CST)
    return datetime.now(CST)


def next_trading_day(daily, entry_date: str):
    """返回入选日之后的第一根日线（日期 > entry_date），找不到返回 None。"""
    if daily is None or daily.empty or "日期" not in daily.columns:
        return None
    df = daily.copy()
    df["_d"] = df["日期"].astype(str).str.slice(0, 10)
    nxt = df[df["_d"] > entry_date].sort_values("_d")
    return nxt.iloc[0] if not nxt.empty else None


def backfill_one(condition: str, today: str) -> tuple[int, int]:
    path = main_path(condition)
    rows = read_csv(path)
    if not rows:
        return 0, 0
    filled = 0
    cache: dict[str, object] = {}
    for row in rows:
        if str(row.get("跟踪状态", "")) != "待跟踪":
            continue
        entry_date = str(row.get("首次入选日期", ""))[:10]
        if not entry_date or entry_date >= today:
            continue  # 只有入选日早于今天才有"次日"
        code = str(row.get("代码", "")).zfill(6)
        entry_price = num(row.get("现价(元)"))
        if entry_price is None or entry_price <= 0:
            continue
        if code not in cache:
            start = (datetime.strptime(entry_date, "%Y-%m-%d") - timedelta(days=10)).strftime("%Y%m%d")
            end = datetime.strptime(today, "%Y-%m-%d").strftime("%Y%m%d")
            cache[code] = client.fetch_daily(code, start, end)
        nxt = next_trading_day(cache[code], entry_date)
        if nxt is None:
            continue
        close = num(nxt.get("收盘"))
        high = num(nxt.get("最高"))
        if close is None:
            continue
        row["次日收盘价(元)"] = round(close, 4)
        row["次日收盘(%)"] = round((close - entry_price) / entry_price * 100, 2)
        if high is not None:
            row["次日最高(%)"] = round((high - entry_price) / entry_price * 100, 2)
        row["策略收益(%)"] = row["次日收盘(%)"]  # 以次日收盘卖出为策略基准
        row["跟踪状态"] = "已完成"
        filled += 1
    if filled:
        write_csv(path, rows, MAIN_FIELDS)
        write_csv(derived_path(condition), derive_15min(rows), DERIVED_FIELDS)
    return filled, len(rows)


def backfill_all(today: str | None = None) -> int:
    """供 run_scan.py 在收盘刻调用。today 为 'YYYY-MM-DD'，返回回填行数。"""
    if today is None:
        today = resolve_today().strftime("%Y-%m-%d")
    total = 0
    for condition in CONDITIONS:
        filled, _ = backfill_one(condition, today)
        total += filled
    return total


def main() -> None:
    today = resolve_today().strftime("%Y-%m-%d")
    total = 0
    for condition in CONDITIONS:
        filled, total_rows = backfill_one(condition, today)
        total += filled
        print(f"[backfill] {condition}: 回填 {filled} 行 / 共 {total_rows} 行")
    print(f"[backfill] 合计回填 {total} 行")


if __name__ == "__main__":
    main()
