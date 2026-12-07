"""Feishu custom-bot interactive card helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
import urllib.request

from config.settings import MAX_ITEMS_PER_CARD, SITE_URL


def gen_sign(secret: str) -> tuple[str, str]:
    timestamp = str(int(time.time()))
    digest = hmac.new(f"{timestamp}\n{secret}".encode(), b"", hashlib.sha256).digest()
    return timestamp, base64.b64encode(digest).decode()


def _post(payload: dict, webhook: str) -> str:
    request = urllib.request.Request(
        webhook,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.read().decode("utf-8", "replace")


def send_card(payload: dict) -> bool:
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if not webhook:
        print("[feishu] FEISHU_WEBHOOK not set, skip")
        return False
    secret = os.environ.get("FEISHU_SECRET", "").strip()
    if secret:
        timestamp, signature = gen_sign(secret)
        payload["timestamp"] = timestamp
        payload["sign"] = signature
    try:
        result = _post(payload, webhook)
        print("[feishu]", result)
        try:
            if json.loads(result).get("StatusCode", 0) != 0:
                return False
        except ValueError:
            pass
        return True
    except Exception as exc:  # noqa: BLE001
        print(f"::error::[feishu] push failed: {exc}")
        return False


def format_line(row: dict) -> str:
    name = str(row.get("名称") or "—")
    code = str(row.get("代码") or "").zfill(6)
    pct = str(row.get("当日涨幅(%)") or "—").replace("%", "")
    try:
        pct = f"{float(pct):+.2f}%"
    except ValueError:
        pct = f"{pct}%"
    return f"{name} ~ {code} ~ {pct}"


def build_abc_card(title: str, rows: list[dict], note: str, button_url: str, template: str = "blue") -> dict | None:
    if not rows:
        return None
    grouped: dict[str, list[dict]] = {"A": [], "B": [], "C": []}
    for row in rows:
        cond = str(row.get("选股条件", "")).replace("15", "")[:1]
        if cond in grouped:
            grouped[cond].append(row)
    chunks: list[str] = []
    for cond in ("A", "B", "C"):
        group = grouped[cond]
        if not group:
            continue
        chunks.append(cond)
        for row in group[:MAX_ITEMS_PER_CARD]:
            chunks.append(format_line(row))
        if len(group) > MAX_ITEMS_PER_CARD:
            chunks.append(f"…另有 {len(group) - MAX_ITEMS_PER_CARD} 只")
        chunks.append("")
    content = "\n".join(chunks).rstrip()
    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content": content}},
        {"tag": "action", "actions": [{
            "tag": "button",
            "text": {"tag": "plain_text", "content": "查看监控页"},
            "url": button_url,
            "type": "primary",
        }]},
    ]
    if note:
        elements.append({"tag": "note", "elements": [{"tag": "plain_text", "content": note}]})
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
            "elements": elements,
        },
    }


def send_daily_card(rows: list[dict], date_text: str, time_text: str) -> bool:
    card = build_abc_card(
        f"当日新增 {date_text} {time_text}",
        rows,
        "数据源：5 分钟主表 · 有内容才推送",
        SITE_URL,
        "red",
    )
    return send_card(card) if card else False


def send_15min_card(rows: list[dict], slot: str) -> bool:
    card = build_abc_card(
        f"15 分钟入选 {slot}",
        rows,
        f"数据源：18 刻派生表 · 固定刻 {slot}",
        SITE_URL + "indexA15.html",
        "blue",
    )
    return send_card(card) if card else False
