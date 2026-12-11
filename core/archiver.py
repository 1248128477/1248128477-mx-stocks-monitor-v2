"""按日归档：把每天的最终选股结果固化到 archive/YYYY-MM-DD/，永久留存。

与 data/（滚动主表，可被 reset_csv.py 清空）彻底分离：archive/ 是历史快照，
清空 data/ 不会影响它。每天一个目录，含 6 个 CSV（csvA/B/C + 15分钟_csvA/B/C）
和一个 _manifest.json（归档时刻 + 各文件行数）。

同一天多次扫描会覆盖写同一目录，最终保留当天收盘后的完整结果；跨天则新建目录，
历史永久可查，用于长期回测统计。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from config.settings import CST, ROOT, MAIN_FIELDS, DERIVED_FIELDS
from core.data_store import read_csv, write_csv, main_path, derived_path

ARCHIVE_DIR = ROOT / "archive"


def archive_day(date_text: str) -> int:
    """把 data/ 中记录日期为 date_text 的行归档到 archive/<date_text>/。

    只归档当天的行（按"记录日期"过滤），不把历史行混进当天快照。
    返回归档总行数（主表 + 15 分钟表）。
    """
    dest = ARCHIVE_DIR / date_text
    dest.mkdir(parents=True, exist_ok=True)
    manifest = {
        "date": date_text,
        "archived_at": datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S"),
        "files": {},
    }
    total = 0
    for condition in ("A", "B", "C"):
        # 主表（按 TICK_MINUTES 扫描，默认 2 分钟）
        rows = [
            r for r in read_csv(main_path(condition))
            if str(r.get("记录日期", ""))[:10] == date_text
        ]
        name = f"csv{condition}.csv"
        write_csv(dest / name, rows, MAIN_FIELDS)
        manifest["files"][name] = len(rows)
        total += len(rows)
        # 15 分钟派生表
        drows = [
            r for r in read_csv(derived_path(condition))
            if str(r.get("记录日期", ""))[:10] == date_text
        ]
        dname = f"15分钟_csv{condition}.csv"
        write_csv(dest / dname, drows, DERIVED_FIELDS)
        manifest["files"][dname] = len(drows)
        total += len(drows)
    manifest["total_rows"] = total
    with (dest / "_manifest.json").open("w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
    print(f"[archive] {date_text}: {total} rows -> archive/{date_text}/")
    return total


def archive_index() -> None:
    """生成 archive/README.md 索引，倒序列出所有已归档日期。"""
    dates = sorted(
        p.name for p in ARCHIVE_DIR.iterdir()
        if p.is_dir() and len(p.name) == 10 and p.name[4] == "-"
    ) if ARCHIVE_DIR.exists() else []
    lines = [
        "# 按日归档索引",
        "",
        "每个目录是当天收盘后的最终选股结果快照，含 6 个 CSV + `_manifest.json`。",
        "归档数据与 `data/` 滚动主表分离，清空主表不影响归档。",
        "",
    ]
    if dates:
        for d in reversed(dates):
            lines.append(f"- [{d}]({d}/)")
    else:
        lines.append("_暂无归档。每次扫描后自动生成。_")
    (ARCHIVE_DIR / "README.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
