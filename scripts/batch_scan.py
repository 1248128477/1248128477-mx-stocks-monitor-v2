#!/usr/bin/env python3
"""一键补全天：在一个 workflow run 内串行扫描 50 刻，重建当天 csvA/B/C + 15分钟表。

与单刻 run_scan.py 的区别：
  - 循环 TICKS_50 每一刻调用 scan_tick(now)，把时点累积进主表"入选时点明细"，
    再统一派生 15 分钟表（18 刻）；
  - 只做一次归档 / 渲染 / git push / 飞书推送，避免 50 次重复推送轰炸；
  - 收盘回填只在补到 15:00 刻时执行一次。

用法（workflow_dispatch）：
  BATCH_DATE=2026-12-08  要补的日期（北京时间），默认今天
  BATCH_START=09:30      起始刻，默认当日第一刻
  BATCH_END=15:00        结束刻，默认当日最后一刻
  BATCH_NO_PUSH=1        只补数据不推送飞书（默认推送一次汇总卡片）
  DRY_RUN=1              只演练不写库/不推送

注意：本脚本不额外抓历史数据，只是把"当前行情快照"按 50 个刻的时点分别判定并
累积入选时点——适合当天错过若干刻后补齐时点明细/派生表；盘中真实 MACD 需在
对应刻实时扫描才最准（分钟线用跨多日历史 + 截止该刻计算）。
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import CST, TICKS_50, is_trading_day  # noqa: E402
from core.feishu import send_daily_card  # noqa: E402
from core.renderer import render_all  # noqa: E402
from scripts.run_scan import scan_tick, git, DRY_RUN  # noqa: E402


def resolve_batch_window() -> tuple[str, list[str]]:
    """返回 (日期文本, 要补的刻列表)。"""
    raw_date = os.environ.get("BATCH_DATE", "").strip()
    day = (
        datetime.strptime(raw_date, "%Y-%m-%d").replace(tzinfo=CST)
        if raw_date else datetime.now(CST)
    )
    date_text = day.strftime("%Y-%m-%d")
    start = os.environ.get("BATCH_START", "").strip() or TICKS_50[0]
    end = os.environ.get("BATCH_END", "").strip() or TICKS_50[-1]
    ticks = [t for t in TICKS_50 if start <= t <= end]
    if not ticks:
        raise ValueError(f"无效的补数据窗口: BATCH_START={start} BATCH_END={end}")
    return date_text, ticks


def main() -> None:
    date_text, ticks = resolve_batch_window()
    no_push = os.environ.get("BATCH_NO_PUSH", "").lower() in {"1", "true", "yes"}
    print(f"[batch] date={date_text} ticks={len(ticks)} ({ticks[0]}~{ticks[-1]}) dry_run={DRY_RUN}")

    # 【交易日守卫】本脚本用"当前行情快照"按补录时刻判定，非交易日快照是上一交易日
    # 收盘价，补录会把昨天的股票写成今天新增并推飞书。FORCE=1 可显式绕过。
    batch_day = datetime.strptime(date_text, "%Y-%m-%d").date()
    if not is_trading_day(batch_day) and not os.environ.get("FORCE", ""):
        print(f"[batch] {date_text} 非交易日，跳过补录，避免把上一交易日快照写成今日数据"
              f"（确需强制请设 FORCE=1）")
        return

    all_new_accum: list[dict] = []
    for idx, tick in enumerate(ticks, 1):
        hh, mm = tick.split(":")
        now = datetime.strptime(date_text, "%Y-%m-%d").replace(
            hour=int(hh), minute=int(mm), tzinfo=CST
        )
        new_rows, _ = scan_tick(now)
        all_new_accum.extend(new_rows)
        print(f"[batch] {idx}/{len(ticks)} {tick} done")

    # 去重（同一票在同一天多刻命中只推一次卡片）
    seen: set[tuple] = set()
    unique_new: list[dict] = []
    for row in all_new_accum:
        key = (row.get("代码"), row.get("选股条件"), row.get("首次入选日期"))
        if key not in seen:
            seen.add(key)
            unique_new.append(row)

    # 一次收尾：归档 + 渲染 +（补到15:00则）次日回填 + git push。
    # finish 里已处理归档/渲染/回填/git；飞书走独立开关，避免 50 次推送。
    from scripts.run_scan import finish
    last = ticks[-1]
    finish(
        unique_new, date_text,
        f"{date_text} {last}", last,
        do_backfill=(last == "15:00"),
        send_card=False,  # 批量补录用独立汇总卡片
    )

    if not DRY_RUN and not no_push and unique_new:
        send_daily_card(unique_new, date_text, "全天补录")
        print(f"[batch] pushed summary card: {len(unique_new)} unique new")
    elif DRY_RUN:
        print("[batch] dry run, skip git/push/card")
    else:
        print(f"[batch] no push (no_push={no_push}, new={len(unique_new)})")

    print(f"[batch] DONE date={date_text} ticks={len(ticks)} new={len(unique_new)}")


if __name__ == "__main__":
    main()
