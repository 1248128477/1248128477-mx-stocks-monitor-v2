#!/usr/bin/env python3
"""精准清理被误写入的某个日期+时刻的行（不碰其它数据）。

典型用途：收盘任务被延迟到次日早上触发，把"隔夜快照"按"{今天} 15:00"
写入 CSV，造成"昨天15点内容出现在今天15点"。确认后用它按日期+时刻删掉
脏行，保留其它时刻/日期的正常数据。

主表 csvX.csv：按"记录日期==DATE 且 入选时点明细 contains DATE HH:MM"删除整行
（这些行是该刻误建、首次入选日就是当天的脏数据）。
15分钟表 15分钟_csvX.csv：按"记录日期==DATE 且 时刻==HH:MM"删除行。

用法：
    python scripts/clean_bad_tick.py 2026-12-11 15:00
    DRY_RUN=1 python scripts/clean_bad_tick.py 2026-12-11 15:00   # 只预览不删
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.data_store import (  # noqa: E402
    DERIVED_FIELDS, MAIN_FIELDS, derived_path, main_path,
    read_csv, write_csv,
)

DRY_RUN = os.environ.get("DRY_RUN", "").lower() in {"1", "true", "yes"}


def clean() -> None:
    if len(sys.argv) != 3:
        print("用法: python scripts/clean_bad_tick.py YYYY-MM-DD HH:MM")
        sys.exit(2)
    date_text, hhmm = sys.argv[1], sys.argv[2]
    point = f"{date_text} {hhmm}"
    print(f"[clean] 目标: 日期={date_text} 时刻={hhmm} dry_run={DRY_RUN}")

    for condition in ("A", "B", "C"):
        # 主表：删掉"记录日期=DATE 且 入选时点明细含该时刻 且 首次入选日期=DATE"的行
        mp = main_path(condition)
        rows = read_csv(mp)
        kept = [
            r for r in rows
            if not (
                str(r.get("记录日期", ""))[:10] == date_text
                and point in str(r.get("入选时点明细", ""))
                and str(r.get("首次入选日期", ""))[:10] == date_text
            )
        ]
        removed = len(rows) - len(kept)
        if removed:
            if not DRY_RUN:
                write_csv(mp, kept, MAIN_FIELDS)
            print(f"[clean] {condition} 主表: 删除 {removed} 行")

        # 15 分钟派生表：删掉"记录日期=DATE 且 时刻=HH:MM"的行
        dp = derived_path(condition)
        drows = read_csv(dp)
        dkept = [
            r for r in drows
            if not (
                str(r.get("记录日期", ""))[:10] == date_text
                and str(r.get("时刻", ""))[:5] == hhmm
            )
        ]
        dremoved = len(drows) - len(dkept)
        if dremoved:
            if not DRY_RUN:
                write_csv(dp, dkept, DERIVED_FIELDS)
            print(f"[clean] {condition} 15分钟表: 删除 {dremoved} 行")

    if DRY_RUN:
        print("[clean] dry run，未实际删除")
    else:
        print("[clean] 完成。记得重新渲染页面并提交：python scripts/build_pages.py")


if __name__ == "__main__":
    clean()
