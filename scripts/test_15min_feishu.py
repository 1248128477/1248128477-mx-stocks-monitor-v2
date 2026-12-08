#!/usr/bin/env python3
"""测试 15 分钟飞书卡片：发一张无标题测试卡，不受时间窗口/数据闸门限制。

用法：feishu.yml 的 workflow_dispatch 勾选 test_push=true，或本地：
    FEISHU_WEBHOOK=... FEISHU_SECRET=... python scripts/test_15min_feishu.py
"""
from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import CST  # noqa: E402
from core.feishu import SITE_URL, build_abc_card, send_card  # noqa: E402


def main() -> None:
    now = datetime.now(CST)
    rows = [
        {"代码": "002716", "名称": "湖南白银", "选股条件": "A15", "当日涨幅(%)": "4.99", "现价(元)": "7.15"},
        {"代码": "001221", "名称": "悍高集团", "选股条件": "A15", "当日涨幅(%)": "4.39", "现价(元)": "38.04"},
    ]
    # 15 分钟卡片规则：不写标题（with_header=False）。
    card = build_abc_card(
        "",
        rows,
        f"15分钟测试卡片 · 收到即通道正常 · 无标题 · {now:%Y-%m-%d %H:%M:%S}",
        SITE_URL + "indexA15.html",
        "blue",
        with_header=False,
    )
    print("[feishu-test15] payload ready, posting...")
    ok = send_card(card)
    print(f"[feishu-test15] send result: {'OK' if ok else 'FAILED'}")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
