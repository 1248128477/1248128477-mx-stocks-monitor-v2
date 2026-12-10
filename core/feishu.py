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


def format_line_plain(row: dict) -> str:
    """5 分钟卡片行：名称~涨幅（用户要求，一行一个，不带代码）。"""
    name = str(row.get("名称") or "—")
    pct = str(row.get("当日涨幅(%)") or "—").replace("%", "")
    try:
        pct = f"{float(pct):+.2f}%"
    except ValueError:
        pct = f"{pct}%"
    return f"{name}~{pct}"


def build_abc_card(title: str, rows: list[dict], note: str, button_url: str, template: str = "blue", with_header: bool = True, plain: bool = False, group_time: str = "") -> dict | None:
    if not rows:
        return None
    grouped: dict[str, list[dict]] = {"A": [], "B": [], "C": []}
    for row in rows:
        cond = str(row.get("选股条件", "")).replace("15", "")[:1]
        if cond in grouped:
            grouped[cond].append(row)
    line_fn = format_line_plain if plain else format_line
    # 分组标题带时刻：A 09:35 / B 09:35 / C 09:35（用户要求）。
    chunks: list[str] = []
    for cond in ("A", "B", "C"):
        group = grouped[cond]
        if not group:
            continue
        chunks.append(f"{cond} {group_time}".strip())
        for row in group[:MAX_ITEMS_PER_CARD]:
            chunks.append(line_fn(row))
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
    card_body: dict = {
        "config": {"wide_screen_mode": True},
        "elements": elements,
    }
    # 15 分钟任务不写标题：省略整个 header 节点（飞书卡片允许无 header）。
    if with_header:
        card_body["header"] = {
            "title": {"tag": "plain_text", "content": title},
            "template": template,
        }
    return {"msg_type": "interactive", "card": card_body}


def send_daily_card(rows: list[dict], date_text: str, time_text: str) -> bool:
    # 5 分钟当日新增：标题固定为「新增」（用户要求，不带日期时间）。
    card = build_abc_card(
        "新增",
        rows,
        "数据源：5 分钟主表 · 有内容才推送",
        SITE_URL,
        "red",
        plain=True,  # 5 分钟卡片内容：名称~涨幅，一行一个
        group_time=time_text,  # 分组标题带时刻：A 09:35 / B 09:35 / C 09:35
    )
    return send_card(card) if card else False


def send_15min_card(rows: list[dict], slot: str) -> bool:
    # 15 分钟任务：不写卡片标题（用户要求），header 传空标题并让 build_abc_card 省略 header。
    card = build_abc_card(
        "",
        rows,
        f"数据源：18 刻派生表 · 固定刻 {slot}",
        SITE_URL + "indexA15.html",
        "blue",
        with_header=False,
        group_time=slot,  # 分组标题带时刻：A 09:30 / B 09:30 / C 09:30
    )
    return send_card(card) if card else False
