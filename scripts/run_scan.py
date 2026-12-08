#!/usr/bin/env python3
"""One-shot 5-minute scan: fetch, screen, write CSV, derive, render, push daily-new card."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import CST, DERIVED_FIELDS, MAIN_FIELDS, TICKS_50  # noqa: E402
from core import akshare_client as client  # noqa: E402
from core.conditions import evaluate, is_excluded, num  # noqa: E402
from core.data_store import derive_15min, main_path, derived_path, merge_rows, read_csv, write_csv  # noqa: E402
from core.feishu import send_daily_card  # noqa: E402
from core.indicators import limit_up_count, macd, moving_average  # noqa: E402
from core.renderer import render_all  # noqa: E402

DRY_RUN = os.environ.get("DRY_RUN", "").lower() in {"1", "true", "yes"}


def field(row: dict, *names: str, default=""):
    for name in names:
        if name in row and row[name] not in (None, ""):
            return row[name]
    return default


def to_float(value) -> float | None:
    return num(value)


def resolve_now() -> datetime:
    raw = os.environ.get("SCAN_NOW", "").strip()
    if raw:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M").replace(tzinfo=CST)
    return datetime.now(CST)


def prefilter(base: dict) -> bool:
    if is_excluded(base["代码"], base["名称"]):
        return False
    pct = to_float(base.get("当日涨幅(%)"))
    vr = to_float(base.get("量比"))
    turnover = to_float(base.get("换手率(%)"))
    cap = to_float(base.get("总市值(亿)")) or to_float(base.get("流通市值(亿)")) or 0
    return bool(
        pct is not None and 1.8 <= pct <= 5.2
        and vr is not None and vr > 1.1
        and turnover is not None and turnover >= 2.8
        and cap >= 45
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
        "所属行业": field(row, "所属行业", default="—"),
    }


def enrich(code: str, start: str, end: str, min_start: str, min_end: str) -> dict:
    ctx: dict = {
        "MACD": "—", "MACD柱": "—", "上一根MACD柱": "—",
        "15分钟MACD": "—", "15分钟MACD柱": "—", "15分钟上一根MACD柱": "—",
        "5分钟MACD": "—", "MACD口径": "—",
        "MA5(元)": "—", "近3日涨停次数": "—",
        "获利比例": "—", "平均成本(元)": "—",
        "90成本-低(元)": "—", "90成本-高(元)": "—",
        "70成本-低(元)": "—", "70成本-高(元)": "—",
        "主力净流入(万)": "—", "主力净占比(%)": "—",
        "扣非净利润(亿)": "—", "资产负债率(%)": "—",
        "5分钟涨跌幅(%)": "—", "5分钟收盘价(元)": "—",
        "15分钟涨跌幅(%)": "—", "15分钟收盘价(元)": "—",
        "北向资金": "—", "龙虎榜": "—", "大宗交易": "—",
    }
    daily = client.fetch_daily(code, start, end)
    if daily is not None and not daily.empty:
        close_col = next((c for c in ("收盘", "close") if c in daily.columns), None)
        closes = daily[close_col].tolist() if close_col else []
        daily_macd = macd(closes)
        ctx["macd_daily"] = daily_macd
        if daily_macd:
            ctx["MACD"] = round(daily_macd["dif"], 4)
            ctx["MACD柱"] = round(daily_macd["hist"], 4)
            ctx["上一根MACD柱"] = (
                round(daily_macd["prev_hist"], 4) if daily_macd["prev_hist"] is not None else "—"
            )
        ctx["MA5(元)"] = moving_average(closes, 5) or "—"
        ctx["近3日涨停次数"] = limit_up_count(daily, 3)
    else:
        ctx["macd_daily"] = None

    for period, key in (("5", "5"), ("15", "15")):
        frame = client.fetch_min(code, period, min_start, min_end)
        close_col = next((c for c in ("收盘", "close") if c in frame.columns), None) if frame is not None else None
        closes = frame[close_col].tolist() if close_col else []
        snapshot = macd(closes)
        ctx[f"macd_{key}"] = snapshot
        if snapshot:
            ctx[f"{key}分钟MACD"] = round(snapshot["dif"], 4)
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

    fund = client.fetch_fund_flow(code)
    if fund is not None and not fund.empty:
        latest = fund.iloc[-1]
        main = to_float(latest.get("主力净流入-净额"))
        ctx["主力净流入(万)"] = round(main / 10000, 2) if main is not None else "—"
        ctx["主力净占比(%)"] = latest.get("主力净流入-净占比", "—")

    fin = client.fetch_financial(code)
    if fin is not None:
        profit = client.latest_report_value(fin, "扣非净利润")
        debt = client.latest_report_value(fin, "资产负债率")
        ctx["扣非净利润(亿)"] = round(profit / 1e8, 4) if profit is not None else "—"
        ctx["资产负债率(%)"] = round(debt, 2) if debt is not None else "—"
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
    }.get(condition, "—")
    row["首次入选日期"] = stamp[:10]
    row["首次入选时间"] = stamp[11:16]
    row["最近入选时间"] = stamp[11:16]
    row["入选时点明细"] = point
    row["对比基准"] = "开盘价"
    row["跟踪状态"] = "待跟踪"
    return row


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, check=False).stdout.strip()


def trigger_pages() -> None:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not token:
        print("[pages] GITHUB_TOKEN missing, skip")
        return
    request = urllib.request.Request(
        "https://api.github.com/repos/1248128477/monitor/actions/workflows/pages.yml/dispatches",
        data=b'{"ref":"main"}',
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        print("[pages] dispatch", response.status)


def main() -> None:
    now = resolve_now()
    tick = now.strftime("%H:%M")
    if tick not in TICKS_50 and not os.environ.get("FORCE", ""):
        print(f"[scan] {tick} not in 50 ticks, skip")
        return
    stamp = now.strftime("%Y-%m-%d %H:%M")
    date_text = now.strftime("%Y-%m-%d")
    start = (now - timedelta(days=180)).strftime("%Y%m%d")
    end = now.strftime("%Y%m%d")
    min_start = f"{date_text} 09:30:00"
    min_end = f"{date_text} 15:00:00"

    print(f"[scan] start {stamp} dry_run={DRY_RUN}")
    spot = client.normalize_spot(client.fetch_spot())
    bases = [make_base(row) for _, row in spot.iterrows()]
    candidates = [base for base in bases if prefilter(base)]
    print(f"[scan] candidates={len(candidates)}")

    new_by_condition: dict[str, list[dict]] = {"A": [], "B": [], "C": []}
    for index, base in enumerate(candidates, 1):
        code = base["代码"]
        try:
            ctx = enrich(code, start, end, min_start, min_end)
        except Exception as exc:  # noqa: BLE001
            print(f"[scan] enrich failed {code}: {exc}")
            continue
        for condition in ("A", "B", "C"):
            if evaluate(condition, base, ctx):
                new_by_condition[condition].append(build_row(base, ctx, condition, stamp))
        if index % 20 == 0:
            print(f"[scan] enriched {index}/{len(candidates)}")

    all_new: list[dict] = []
    for condition, new_rows in new_by_condition.items():
        existing = read_csv(main_path(condition))
        merged = merge_rows(existing, new_rows)
        write_csv(main_path(condition), merged, MAIN_FIELDS)
        write_csv(derived_path(condition), derive_15min(merged), DERIVED_FIELDS)
        all_new.extend(new_rows)
        print(f"[scan] {condition}: +{len(new_rows)} total={len(merged)}")

    render_all()
    print(f"[scan] new hits={len(all_new)}")

    if DRY_RUN:
        print("[scan] dry run, skip git/pages/feishu")
        return

    if git("status", "--porcelain"):
        git("add", "-A")
        git("commit", "-m", f"chore: scan {stamp}")
        git("push", "origin", "HEAD")
    else:
        print("[scan] no data changes")
    trigger_pages()
    if all_new:
        send_daily_card(all_new, date_text, tick)


if __name__ == "__main__":
    main()
