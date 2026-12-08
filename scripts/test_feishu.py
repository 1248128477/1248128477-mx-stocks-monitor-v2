#!/usr/bin/env python3
"""手动测试飞书通道：只发一张测试卡片，不做选股、不写 CSV。

用法：在 workflow_dispatch 里勾选 test_push=true，或本地：
    FEISHU_WEBHOOK=... FEISHU_SECRET=... python scripts/test_feishu.py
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
    rows = [{
        "代码": "000000",
        "名称": "飞书通道测试",
        "选股条件": "A",
        "当日涨幅(%)": "0.00",
        "现价(元)": "0.00",
    }]
    card = build_abc_card(
        "新增（测试）",
        rows,
        f"测试卡片 · 收到即表示飞书通道正常 · {now:%Y-%m-%d %H:%M:%S}",
        SITE_URL,
        "green",
        plain=True,  # 与 5 分钟真实卡片一致：名称~涨幅
    )
    print("[feishu-test] payload ready, posting...")
    ok = send_card(card)
    print(f"[feishu-test] send result: {'OK' if ok else 'FAILED'}")
    if not ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
