#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""飞书 15 分钟推送（无第三方依赖，Python 3.10+ 直接运行）。

口径：推送的就是「15 分钟入选.html」页面里的数据。
  - 页面：按 18 个固定刻分组，某只票的「入选扫描时间点」里出现该刻 → 归入该刻。
  - 本脚本：取 <= 当前时间的最近固定刻，用完全相同的规则从主 CSV 取该刻命中的股票。

每刻推两张卡片（内容均为「名称 ~ 代码 ~ 涨幅」一行一个）：
  卡片 A「本次命中汇总」：当前固定刻命中的股票。
  卡片 B「当日新增」：当前固定刻里、首次入选日=当天且首次入选时刻=当前刻的股票。

独立由 feishu.yml 每 15 分钟触发（cron-job.org 准点 / 手动 Run workflow）。
抓取流程 monitor.yml 不推送，避免重复。
"""
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta

# GitHub Actions runner 用 UTC，必须显式按北京时间（UTC+8）算固定刻，否则整点错位。
CST = timezone(timedelta(hours=8))

CSV_PATH = "mx_stocks_screener/观察池_累计.csv"
SITE_URL = "https://1248128477.github.io/1248128477-mx-stocks-monitor-v2/"
MAX_ITEMS = 30

# 固定 18 刻（与 screener_monitor.py / 15分钟页面 完全一致）
FIXED_SLOTS = [
    "09:30", "09:45", "10:00", "10:15", "10:30", "10:45", "11:00", "11:15", "11:30",
    "13:00", "13:15", "13:30", "13:45", "14:00", "14:15", "14:30", "14:45", "15:00",
]


def floor_to_slot(dt):
    """把任意时刻规整到 <= 它的最近固定刻（早于首刻则取首刻）。"""
    hm = dt.strftime("%H:%M")
    slot = FIXED_SLOTS[0]
    for s in FIXED_SLOTS:
        if s <= hm:
            slot = s
        else:
            break
    return slot


def hhmm(s):
    """从任意时间串提取 HH:MM，兼容 '09:30:00' / '2026-12-01 09:30' / '09:30'。"""
    m = re.search(r"(\d{1,2}):(\d{2})", s or "")
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else ""


def norm_code(code):
    c = (code or "").strip()
    return c.zfill(6) if c.isdigit() and len(c) < 6 else c


def fmt_pct(v):
    s = (v or "").strip().replace("%", "")
    if not s:
        return "—"
    try:
        return f"{float(s):+.2f}%"
    except ValueError:
        return s


def read_rows():
    with open(CSV_PATH, encoding="utf-8-sig") as f:
        return list(csv.DictReader(io.StringIO(f.read())))


def gen_sign(secret):
    timestamp = str(int(time.time()))
    hmac_code = hmac.new(f"{timestamp}\n{secret}".encode(), b"", hashlib.sha256).digest()
    return timestamp, base64.b64encode(hmac_code).decode()


def line(r):
    """名称 ~ 代码 ~ 涨幅，一行一个（涨幅与 15 分钟页面「当日涨幅」同源）。"""
    name = (r.get("名称") or "").strip() or "—"
    code = norm_code(r.get("代码"))
    pct = fmt_pct(r.get("入选时涨跌幅(%)"))
    return f"{name} ~ {code} ~ {pct}"


def build_card(title, rows, template="blue", note=""):
    if not rows:
        return None
    lines = [line(r) for r in rows[:MAX_ITEMS]]
    if len(rows) > MAX_ITEMS:
        lines.append(f"…另有 {len(rows) - MAX_ITEMS} 只")
    elements = [
        {"tag": "div", "text": {"tag": "lark_md", "content": "\n".join(lines)}},
        {"tag": "action", "actions": [{
            "tag": "button",
            "text": {"tag": "plain_text", "content": "查看 15 分钟入选页"},
            "url": SITE_URL + "15分钟入选.html", "type": "primary",
        }]},
    ]
    if note:
        elements.append({"tag": "note", "elements": [
            {"tag": "plain_text", "content": note}
        ]})
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {"title": {"tag": "plain_text", "content": title}, "template": template},
            "elements": elements,
        },
    }


def _post(payload, webhook):
    import urllib.request
    req = urllib.request.Request(
        webhook, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read().decode("utf-8", "replace")


def send(payload, webhook, secret):
    if secret:
        ts, sg = gen_sign(secret)
        payload["timestamp"] = ts
        payload["sign"] = sg
    try:
        result = _post(payload, webhook)
        print("飞书返回:", result)
        try:
            if json.loads(result).get("StatusCode", 0) != 0:
                raise RuntimeError(result)
        except ValueError:
            pass
    except Exception as e:
        print(f"::error::飞书推送失败: {e}")
        raise


def select_slot(rows, slot_dt):
    """与 15 分钟页面完全同源的取数：行的「入选扫描时间点」里出现该刻 → 命中该刻。

    返回 (hits, new_rows)：
      hits     : 该固定刻命中的股票（页面该刻分组下列出的行）
      new_rows : 其中首次入选日=当天、首次入选时刻=该刻的股票（当日新增）
    """
    slot_hm = slot_dt.strftime("%H:%M")
    date_str = slot_dt.strftime("%Y-%m-%d")
    hits, new_rows = [], []
    for r in rows:
        # 与 15 分钟页面一致：先按「首次入选日期」限定当天，再在该日内匹配该刻。
        fd = (r.get("首次入选日期") or "").strip()
        if fd != date_str:
            continue
        pts = [p.strip() for p in (r.get("入选扫描时间点") or "").split(";") if p.strip()]
        if not any(hhmm(p) == slot_hm for p in pts):
            continue
        hits.append(r)
        fh = hhmm((r.get("首次入选时间") or "").strip())
        if fh == slot_hm:
            new_rows.append(r)
    return hits, new_rows


def main():
    """独立推送入口：读 CSV，取 <= 当前时间的最近固定刻，推该刻命中。"""
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if not webhook:
        print("::warning::未配置 FEISHU_WEBHOOK，跳过推送")
        return
    secret = os.environ.get("FEISHU_SECRET", "").strip()
    now_str = os.environ.get("FEISHU_NOW", "").strip()
    now = datetime.strptime(now_str, "%Y-%m-%d %H:%M") if now_str else datetime.now(CST)
    slot_dt = now.replace(minute=int(floor_to_slot(now)[3:5]), second=0, microsecond=0)
    stamp = slot_dt.strftime("%Y-%m-%d %H:%M")

    hits, new_rows = select_slot(read_rows(), slot_dt)
    note = f"15 分钟入选页 · 固定刻（北京）: {stamp}"
    card_a = build_card(f"📊 本次命中汇总 {len(hits)} 只", hits, "blue", note)
    card_b = build_card(f"🆕 当日新增 {len(new_rows)} 只", new_rows, "red", note)
    if not card_a and not card_b:
        print(f"[飞书] {stamp} 该刻无命中，不推送")
        return
    if card_a:
        send(card_a, webhook, secret)
    if card_b:
        send(card_b, webhook, secret)
    print(f"[飞书] {stamp} 推送完成：本次命中 {len(hits)} 只，当日新增 {len(new_rows)} 只")


if __name__ == "__main__":
    main()
