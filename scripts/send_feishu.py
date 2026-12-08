#!/usr/bin/env python3
"""Push the 15-minute card at an 18-slot + 2 minutes.

读取 18 刻派生 CSV。抓取 workflow 与推送 workflow 是两个独立的 GitHub Actions
job，各自 checkout，推送 job 启动那一刻的本地 CSV 可能还是旧的（抓取 workflow
尚未写完并 push）。因此目标刻数据缺失时，改为按轮询从远端 main 拉取最新 CSV
再判断，最多等 PUSH_WAIT_ATTEMPTS × PUSH_WAIT_SECONDS，避免误推空/旧数据。
"""
from __future__ import annotations

import csv
import io
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import (  # noqa: E402
    CST, SLOTS_18, PUSH_WAIT_ATTEMPTS, PUSH_WAIT_SECONDS,
)
from core.data_store import derived_path, read_csv  # noqa: E402
from core.feishu import send_15min_card  # noqa: E402

RAW_BASE = "https://raw.githubusercontent.com/1248128477/monitor/main/data"
CONDITIONS = ("A", "B", "C")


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


def _slot_rows_from_reader(reader, slot: str, date_text: str) -> list[dict]:
    return [
        row for row in reader
        if row.get("时刻") == slot and row.get("记录日期") == date_text
    ]


def collect_slot_rows(slot: str, date_text: str) -> list[dict]:
    """先从本地 CSV 读，缺失时再从远端 main 拉取最新 CSV 复核。"""
    rows: list[dict] = []
    for condition in CONDITIONS:
        rows.extend(_slot_rows_from_reader(read_csv(derived_path(condition)), slot, date_text))
    if rows:
        return rows

    # 本地没有目标刻数据：可能抓取 workflow 尚未完成 push，逐次从远端复核。
    for attempt in range(1, PUSH_WAIT_ATTEMPTS + 1):
        print(f"[feishu] 本地无 {date_text} {slot} 数据，远端复核 {attempt}/{PUSH_WAIT_ATTEMPTS}")
        remote_rows: list[dict] = []
        for condition in CONDITIONS:
            name = f"15分钟_csv{condition}.csv"
            url = f"{RAW_BASE}/{urllib.parse.quote(name)}"
            try:
                with urllib.request.urlopen(url, timeout=15) as response:
                    text = response.read().decode("utf-8-sig")
                remote_rows.extend(
                    _slot_rows_from_reader(csv.DictReader(io.StringIO(text)), slot, date_text)
                )
            except Exception as exc:  # noqa: BLE001
                print(f"[feishu] 远端读取 {name} 失败: {type(exc).__name__}")
        if remote_rows:
            return remote_rows
        if attempt < PUSH_WAIT_ATTEMPTS:
            time.sleep(PUSH_WAIT_SECONDS)
    return []


def main() -> None:
    now = resolve_now()
    slot, delta = floor_slot(now)
    # 只在 18 刻后 0~5 分钟内推送。delta<0 表示还没到该刻（如开盘前的凌晨、
    # 午休前），delta>5 表示已过窗口（如收盘后、非刻点手动触发）——两种情况
    # 都直接跳过，避免空转远端轮询 80 秒还查不到数据。
    if slot not in SLOTS_18 or delta < 0 or delta > 5:
        reason = "未到该刻" if delta < 0 else "已过推送窗口" if delta > 5 else "非18刻"
        print(f"[feishu] now={now:%H:%M} slot={slot} delta={delta}（{reason}）, skip。")
        print("[feishu] 本 workflow 只负责发15分钟飞书卡片，不抓数据/不写CSV/不生成页面；"
              "如要测试数据请用 test_push=true，如要补数据请跑5分钟扫描 workflow。")
        return
    date_text = now.strftime("%Y-%m-%d")
    rows = collect_slot_rows(slot, date_text)
    if not rows:
        print(f"[feishu] {date_text} {slot} 经本地+远端复核均无数据, skip（不推空卡片）")
        return
    send_15min_card(rows, slot)
    print(f"[feishu] {date_text} {slot} pushed {len(rows)} rows")


if __name__ == "__main__":
    main()
