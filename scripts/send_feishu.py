#!/usr/bin/env python3
"""Push the 15-minute card at an 18-slot + 2 minutes."""

from __future__ import annotations

import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import CST, SLOTS_18  # noqa: E402
from core.data_store import derived_path, read_csv  # noqa: E402
from core.feishu import send_15min_card  # noqa: E402


def resolve_now() -> datetime:
    raw = os.environ.get("PUSH_NOW", "").strip()
    if raw:
        return datetime.strptime(raw, "%Y-%m-%d %H:%M").replace(tzinfo=CST)
    return datetime.now(CST)


def floor_slot(now: datetime) -> tuple[str, int]:
    hm = now.strftime("%H:%M")
    slot = SLOTS_18[0]
    for candidate in SLOTS_18:
        if candidate <= hm:
            slot = candidate
        else:
            break
    sh, sm = map(int, slot.split(":"))
    delta = (now.hour * 60 + now.minute) - (sh * 60 + sm)
    return slot, delta


def main() -> None:
    now = resolve_now()
    slot, delta = floor_slot(now)
    if slot not in SLOTS_18 or delta > 5:
        print(f"[feishu] now={now:%H:%M} slot={slot} delta={delta}, skip")
        return
    date_text = now.strftime("%Y-%m-%d")
    rows = []
    for condition in ("A", "B", "C"):
        for row in read_csv(derived_path(condition)):
            if row.get("时刻") == slot and row.get("记录日期") == date_text:
                rows.append(row)
    if not rows:
        print(f"[feishu] {date_text} {slot} no hits, skip")
        return
    send_15min_card(rows, slot)
    print(f"[feishu] {date_text} {slot} pushed {len(rows)} rows")


if __name__ == "__main__":
    main()
