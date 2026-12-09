#!/usr/bin/env python3
"""一键把当前 data/*.csv 清空成空表（仅表头），可选先把现有数据另存快照。

用法：
    python scripts/reset_csv.py            # 默认：先把当前 data 另存到 backup/snapshots/<时间>/，再清空
    python scripts/reset_csv.py --no-snapshot   # 不备份，直接清空（谨慎）
    python scripts/reset_csv.py --restore <快照目录>  # 从某个快照恢复

设计目的：
- 数据太多时定期归档：旧数据进 backup/snapshots/ 永久留存，data/ 只留近期，页面保持轻量。
- 想制造"当日新增"验证飞书推送时，先清空 csvA.csv 再扫描即可。
"""
from __future__ import annotations

import argparse
import csv
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import CST, DATA_DIR, DERIVED_FIELDS, MAIN_FIELDS  # noqa: E402

CSV_NAMES = [
    "csvA.csv", "csvB.csv", "csvC.csv",
    "15分钟_csvA.csv", "15分钟_csvB.csv", "15分钟_csvC.csv",
]
EMPTY = {
    "csvA.csv": MAIN_FIELDS, "csvB.csv": MAIN_FIELDS, "csvC.csv": MAIN_FIELDS,
    "15分钟_csvA.csv": DERIVED_FIELDS, "15分钟_csvB.csv": DERIVED_FIELDS,
    "15分钟_csvC.csv": DERIVED_FIELDS,
}


def write_empty(path: Path, fields: list[str]) -> None:
    with path.open("w", newline="", encoding="utf-8-sig") as f:
        csv.writer(f).writerow(fields)


def snapshot() -> Path:
    stamp = datetime.now(CST).strftime("%Y%m%d_%H%M%S")
    dest = ROOT / "backup" / "snapshots" / stamp
    dest.mkdir(parents=True, exist_ok=True)
    copied = 0
    for name in CSV_NAMES:
        src = DATA_DIR / name
        if src.exists():
            shutil.copy2(src, dest / name)
            copied += 1
    print(f"[reset] 快照已存: {dest} ({copied} 个文件)")
    return dest


def clear() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    for name in CSV_NAMES:
        write_empty(DATA_DIR / name, EMPTY[name])
    print(f"[reset] 已清空 {len(CSV_NAMES)} 个 CSV 到仅表头")


def restore(src_dir: Path) -> None:
    missing = [n for n in CSV_NAMES if not (src_dir / n).exists()]
    if missing:
        print(f"[reset] 快照缺少文件: {missing}")
        sys.exit(1)
    for name in CSV_NAMES:
        shutil.copy2(src_dir / name, DATA_DIR / name)
    print(f"[reset] 已从 {src_dir} 恢复 {len(CSV_NAMES)} 个 CSV")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-snapshot", action="store_true", help="不清快照，直接清空")
    ap.add_argument("--restore", metavar="DIR", help="从快照目录恢复")
    args = ap.parse_args()

    if args.restore:
        restore(Path(args.restore))
        return
    if not args.no_snapshot:
        snapshot()
    clear()


if __name__ == "__main__":
    main()
