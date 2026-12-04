#!/usr/bin/env python3
"""从观察池 CSV 找出本次新增股票，推送到飞书自定义机器人 webhook。
无第三方依赖，Python 3.10+ 直接运行。
"""
import base64
import csv
import hashlib
import hmac
import io
import json
import os
import time
import urllib.request

CSV_PATH = "mx_stocks_screener/观察池_累计.csv"
SITE_URL = "https://1248128477.github.io/mx-stocks-monitor/"
MAX_ITEMS = 20


def read_codes_from_csv(path):
    """读取当前 CSV 中所有股票代码。"""
    with open(path, encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(io.StringIO(f.read())))
    return rows, {r["代码"] for r in rows}


def load_before_codes(path="/tmp/before_codes.txt"):
    """读取扫描前记录的代码集合（由 workflow 在上一步生成）。"""
    try:
        with open(path, encoding="utf-8") as f:
            return {line.strip() for line in f if line.strip()}
    except FileNotFoundError:
        print("::warning::找不到 /tmp/before_codes.txt，将推送全部股票")
        return set()


def gen_sign(secret):
    """飞书签名校验：timestamp + '\\n' + secret 作为 key，对空串做 HMAC-SHA256。"""
    timestamp = str(int(time.time()))
    hmac_code = hmac.new(f"{timestamp}\n{secret}".encode(), b"", hashlib.sha256).digest()
    return timestamp, base64.b64encode(hmac_code).decode()


def fmt(row, key, suffix=""):
    v = (row.get(key) or "").strip()
    return f"{v}{suffix}" if v and v != "-" else "—"


def main():
    webhook = os.environ.get("FEISHU_WEBHOOK", "").strip()
    if not webhook:
        print("::warning::未配置 FEISHU_WEBHOOK，跳过推送")
        return

    rows, now_codes = read_codes_from_csv(CSV_PATH)
    before_codes = load_before_codes()
    added = [r for r in rows if r["代码"] not in before_codes] if before_codes else []

    if not added:
        print("本次没有新增股票，不推送")
        return

    lines = []
    for r in added[:MAX_ITEMS]:
        lines.append(
            f"**{fmt(r, '名称')}（{fmt(r, '代码')}）**\n"
            f"入选价 ¥{fmt(r, '入选价(元)')} · 涨幅 {fmt(r, '入选时涨跌幅(%)', '%')} · "
            f"量比 {fmt(r, '量比')} · 换手 {fmt(r, '换手率(%)', '%')} · "
            f"市值 {fmt(r, '总市值')} · {fmt(r, '上市板块')}"
        )
    if len(added) > MAX_ITEMS:
        lines.append(f"…另有 {len(added) - MAX_ITEMS} 只未展示")

    payload = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": f"观察池新增 {len(added)} 只"},
                "template": "red",
            },
            "elements": [
                {"tag": "div", "text": {"tag": "lark_md", "content": "\n\n".join(lines)}},
                {
                    "tag": "action",
                    "actions": [
                        {
                            "tag": "button",
                            "text": {"tag": "plain_text", "content": "查看完整观察池"},
                            "url": SITE_URL,
                            "type": "primary",
                        }
                    ],
                },
                {
                    "tag": "note",
                    "elements": [
                        {
                            "tag": "plain_text",
                            "content": f"触发时间（UTC）: {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime())}",
                        }
                    ],
                },
            ],
        },
    }

    secret = os.environ.get("FEISHU_SECRET", "").strip()
    if secret:
        ts, sg = gen_sign(secret)
        payload["timestamp"] = ts
        payload["sign"] = sg

    req = urllib.request.Request(
        webhook,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            result = resp.read().decode("utf-8", "replace")
        print("飞书返回:", result)
        if json.loads(result).get("StatusCode", 0) != 0:
            raise RuntimeError(result)
    except Exception as e:
        print(f"::error::飞书推送失败: {e}")
        raise


if __name__ == "__main__":
    main()
