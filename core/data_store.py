"""CSV persistence, merge logic and 18-slot derivation."""

from __future__ import annotations

import csv
import re
from pathlib import Path

from config.settings import DERIVED_FIELDS, MAIN_FIELDS, SLOTS_18, DATA_DIR

EMPTY = "—"


def hhmm(value) -> str:
    text = str(value or "")
    match = re.search(r"(\d{1,2}):(\d{2})", text)
    return f"{int(match.group(1)):02d}:{match.group(2)}" if match else EMPTY


def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return list(csv.DictReader(fh))


def write_csv(path: Path, rows: list[dict], fields: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = list(rows)
    if "记录日期" in fields:
        time_field = "时刻" if "时刻" in fields else "首次入选时间"
        ordered = sorted(ordered, key=lambda r: (str(r.get(time_field) or ""), str(r.get("代码") or "")))
        ordered = sorted(ordered, key=lambda r: str(r.get("记录日期") or ""), reverse=True)
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in ordered:
            output = {}
            for field in fields:
                value = row.get(field, EMPTY) or EMPTY
                if field == "代码" and str(value).isdigit():
                    value = str(value).zfill(6)
                output[field] = value
            writer.writerow(output)


def row_key(row: dict) -> tuple:
    """唯一键：代码 + 条件 + 首次入选日期。供扫描脚本判定当日新增去重。"""
    return (
        str(row.get("代码", "")).zfill(6),
        str(row.get("选股条件", "")),
        str(row.get("首次入选日期", "")),
    )


# 兼容旧名称
_key = row_key


def merge_rows(existing: list[dict], new_rows: list[dict]) -> list[dict]:
    index = {_key(row): row for row in existing}
    for fresh in new_rows:
        key = _key(fresh)
        old = index.get(key)
        if old is None:
            row = {field: EMPTY for field in MAIN_FIELDS}
            row.update(fresh)
            row["入选次数"] = "1"
            existing.append(row)
            index[key] = row
            continue
        points = [p for p in str(old.get("入选时点明细", "")).split(";") if p and p != EMPTY]
        point = fresh.get("入选时点明细", "")
        if point and point not in points:
            points.append(point)
        old["入选时点明细"] = ";".join(points)
        old["入选次数"] = str(len(points))
        old["最近入选时间"] = fresh.get("最近入选时间", old.get("最近入选时间", EMPTY))
        for field, value in fresh.items():
            if field in {"入选时点明细", "入选次数", "首次入选日期", "首次入选时间", "选股条件", "代码"}:
                continue
            if value not in (None, "", EMPTY):
                old[field] = value
    return existing


def derive_15min(main_rows: list[dict]) -> list[dict]:
    derived: list[dict] = []
    for row in main_rows:
        points = [p.strip() for p in str(row.get("入选时点明细", "")).split(";") if p.strip()]
        seen: set[str] = set()
        for point in points:
            date_part, _, time_part = point.partition(" ")
            slot = time_part[:5]
            if slot not in SLOTS_18 or slot in seen:
                continue
            seen.add(slot)
            item = {field: EMPTY for field in DERIVED_FIELDS}
            for field in DERIVED_FIELDS:
                if field == "记录日期":
                    item[field] = date_part
                elif field == "时刻":
                    item[field] = slot
                else:
                    item[field] = row.get(field, EMPTY)
            derived.append(item)
    derived.sort(key=lambda r: (r.get("记录日期", ""), SLOTS_18.index(r.get("时刻", "")) if r.get("时刻") in SLOTS_18 else 99, r.get("代码", "")))
    return derived


def main_path(condition: str) -> Path:
    return DATA_DIR / f"csv{condition}.csv"


def derived_path(condition: str) -> Path:
    return DATA_DIR / f"15分钟_csv{condition}.csv"


def migrate_old_csv(source: Path) -> None:
    """One-off migration of the legacy pool into the new schema."""
    legacy = read_csv(source)
    migrated = []
    for old in legacy:
        row = {field: EMPTY for field in MAIN_FIELDS}
        mapping = {
            "代码": "代码", "名称": "名称", "上市板块": "上市板块",
            "量比": "量比", "换手率(%)": "换手率(%)", "总市值": "总市值(亿)",
            "首次入选日期": "首次入选日期", "首次入选时间": "首次入选时间",
            "入选价(元)": "现价(元)", "入选时涨跌幅(%)": "当日涨幅(%)",
            "入选次数": "入选次数", "入选扫描时间点": "入选时点明细",
            "所属行业": "所属行业", "MACD": "MACD",
        }
        for src, dst in mapping.items():
            if src in old and old[src] not in (None, ""):
                row[dst] = old[src]
        row["选股条件"] = "A"
        row["记录日期"] = str(old.get("首次入选日期", ""))[:10]
        row["首次入选时间"] = hhmm(old.get("首次入选时间"))
        row["最近入选时间"] = row["首次入选时间"]
        row["基准价(元)"] = old.get("今开(元)", EMPTY)
        row["流通市值(亿)"] = old.get("流通市值(亿)", EMPTY)
        migrated.append(row)
    write_csv(main_path("A"), migrated, MAIN_FIELDS)
    write_csv(derived_path("A"), derive_15min(migrated), DERIVED_FIELDS)
    for condition in ("B", "C"):
        write_csv(main_path(condition), [], MAIN_FIELDS)
        write_csv(derived_path(condition), [], DERIVED_FIELDS)
