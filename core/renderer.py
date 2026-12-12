"""Static HTML renderer for the six monitor pages."""

from __future__ import annotations

import html
import json
from datetime import datetime
from pathlib import Path

from config.settings import (
    COMMON_EXCLUDE, CONDITIONS_TEXT, CST, DATA_DIR, NAV_ITEMS, PAGES,
    PAGE_REFRESH_SECONDS, PAGE_SIZE, TICK_MINUTES, TICKS_50, WEB_DIR,
)
from core.data_store import read_csv

DISPLAY_5 = [
    "代码", "名称", "记录日期", "入选次数", "首次入选时间", "最近入选时间",
    "现价(元)", "当日涨幅(%)", "基准价(元)", "高于基准(%)", "主力净流入(万)",
    "量比", "换手率(%)", "成交额(万)", "振幅(%)", "MACD", "15分钟MACD",
    "获利比例", "平均成本(元)", "90成本-低(元)", "90成本-高(元)",
    "北向资金", "龙虎榜", "大宗交易", "所属行业",
    "所属板块", "板块热度", "板块排名", "板块内排名",
]
DISPLAY_15 = ["时刻", *DISPLAY_5]

CSS = """
:root{--bg:#f1f5f9;--panel:#fff;--ink:#0f172a;--muted:#64748b;--line:#e2e8f0;--brand:#0f172a;--accent:#2563eb;--up:#d9001b;--down:#00a05a;--radius:12px;--shadow:0 6px 18px rgba(15,23,42,.08)}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif}
header.brand{background:var(--brand);color:#fff;padding:16px 24px;display:flex;align-items:baseline;gap:14px}
header.brand .logo{font-size:20px;font-weight:800;letter-spacing:.12em}
header.brand .sub{color:#94a3b8;font-size:13px}
nav{background:#1e293b;display:flex;gap:4px;padding:8px 16px;overflow-x:auto;white-space:nowrap}
nav a{color:#cbd5e1;text-decoration:none;padding:8px 14px;border-radius:8px;font-weight:600}
nav a:hover{background:#334155;color:#fff}
nav a.on{background:var(--accent);color:#fff}
main{padding:18px 20px 40px}
.toolbar{display:flex;align-items:center;gap:12px;margin-bottom:12px;flex-wrap:wrap}
.toolbar input{flex:1;min-width:240px;padding:10px 14px;border:1px solid var(--line);border-radius:10px;background:var(--panel);font-size:14px}
.toolbar .count{color:var(--muted)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:var(--radius);box-shadow:var(--shadow);overflow:hidden}
.table-wrap{overflow:auto;max-height:72vh}
table{border-collapse:collapse;width:100%;font-size:13px}
thead th{position:sticky;top:0;z-index:2;background:#f8fafc;color:#475569;text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);white-space:nowrap}
tbody td{padding:9px 12px;border-bottom:1px solid #f1f5f9;white-space:nowrap}
tbody tr:hover{background:#f8fafc}
tbody tr.slot-row td{background:linear-gradient(90deg,#e0f2fe,#f8fafc);font-weight:800;color:#0369a1;position:sticky;left:0}
tbody tr.detail-row td{background:#f8fafc;white-space:normal;color:var(--muted);font-size:12px}
.up{color:var(--up);font-weight:700}
.down{color:var(--down);font-weight:700}
a.stock-link{color:var(--accent);text-decoration:none;font-weight:700}
button.detail-btn{border:1px solid var(--line);background:#fff;border-radius:6px;cursor:pointer;padding:3px 8px;color:var(--muted)}
.pager{display:flex;align-items:center;justify-content:center;gap:10px;margin-top:16px}
.pager button{border:1px solid var(--line);background:#fff;border-radius:8px;padding:7px 14px;cursor:pointer}
.pager button:disabled{opacity:.45;cursor:not-allowed}
footer{border-top:1px solid var(--line);padding:18px 24px;color:var(--muted);background:#fff}
footer a{color:var(--accent);text-decoration:none;margin:0 8px}
.foot-status{display:flex;gap:24px;flex-wrap:wrap;justify-content:center;margin-bottom:12px;font-size:13px}
.foot-status .beat{display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--up);margin-right:6px;animation:pulse 1.6s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.25}}
.foot-status b{color:var(--ink);font-variant-numeric:tabular-nums}
.foot-conds{max-width:960px;margin:0 auto;text-align:left;border-top:1px dashed var(--line);padding-top:12px}
.foot-conds h4{margin:8px 0 4px;font-size:13px;color:var(--ink)}
.foot-conds p{margin:0 0 6px;font-size:12px;line-height:1.7;color:var(--muted)}
.foot-conds .common{margin-top:10px;padding-top:8px;border-top:1px solid #f1f5f9;color:#94a3b8}
.hot-sector{max-width:960px;margin:0 auto 18px;padding:12px 14px;border:1px solid var(--line);border-radius:10px;background:#f8fafc}
.hot-sector h3{margin:0 0 10px;font-size:14px;color:var(--ink)}
.hot-col{margin-bottom:12px}
.hot-col:last-child{margin-bottom:0}
.hot-col h4{margin:0 0 6px;font-size:13px;color:var(--ink)}
.hot-table{width:100%;border-collapse:collapse;font-size:12px}
.hot-table th{text-align:left;padding:4px 6px;color:var(--muted);font-weight:500;border-bottom:1px solid var(--line);background:transparent}
.hot-table td{padding:4px 6px;border-bottom:1px solid #eef2f7;font-variant-numeric:tabular-nums}
.hot-table .rank{color:var(--muted);width:28px}
.hot-table .leader{color:var(--muted)}
@media(max-width:768px){main{padding:12px 8px 30px}header.brand{padding:12px}nav{padding:6px}table{font-size:12px}footer{padding:14px 10px}.foot-conds h4{font-size:12px}.hot-sector{padding:10px 8px}}
"""

JS_TEMPLATE = """
const PAGE_SIZE = __PAGE_SIZE__;
const tbody = document.getElementById('tbody');
const allRows = Array.from(tbody.querySelectorAll('tr'));
const dataRows = allRows.filter(r => r.classList.contains('data-row'));
const q = document.getElementById('q');
const count = document.getElementById('count');
const prev = document.getElementById('prev');
const next = document.getElementById('next');
const info = document.getElementById('pageinfo');
let page = 1;

function helpers(r){
  const slot = r.previousElementSibling && r.previousElementSibling.classList.contains('slot-row') ? r.previousElementSibling : null;
  const detail = r.nextElementSibling && r.nextElementSibling.classList.contains('detail-row') ? r.nextElementSibling : null;
  return [slot, detail].filter(Boolean);
}
function apply(){
  const term = q.value.trim().toLowerCase();
  const matched = dataRows.filter(r => !term || r.dataset.search.toLowerCase().includes(term));
  const pages = Math.max(1, Math.ceil(matched.length / PAGE_SIZE));
  if (page > pages) page = pages;
  const slice = matched.slice((page-1)*PAGE_SIZE, page*PAGE_SIZE);
  const visible = new Set();
  slice.forEach(r => { visible.add(r); helpers(r).forEach(x => visible.add(x)); });
  allRows.forEach(r => {
    if (!visible.has(r)) { r.style.display = 'none'; return; }
    if (r.classList.contains('detail-row')) {
      r.style.display = r.dataset.open === '1' ? '' : 'none';
    } else {
      r.style.display = '';
    }
  });
  count.textContent = matched.length + ' 条记录';
  info.textContent = page + ' / ' + pages;
  prev.disabled = page <= 1;
  next.disabled = page >= pages;
}
q.addEventListener('input', () => { page = 1; apply(); });
prev.addEventListener('click', () => { if (page > 1) { page--; apply(); } });
next.addEventListener('click', () => { page++; apply(); });
document.querySelectorAll('.detail-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    const row = btn.closest('tr').nextElementSibling;
    if (row && row.classList.contains('detail-row')) {
      row.dataset.open = row.dataset.open === '1' ? '0' : '1';
      row.style.display = row.dataset.open === '1' ? '' : 'none';
    }
  });
});
function openQuote(code, link){
  const c = String(code).padStart(6,'0');
  const sh = /^[569]/.test(c);
  const mobile = /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent);
  link.href = mobile
    ? 'https://wap.eastmoney.com/quote/stock/' + (sh ? '1' : '0') + '.' + c + '.html'
    : 'https://quote.eastmoney.com/' + (sh ? 'sh' : 'sz') + c + '.html';
  return true;
}
apply();

// 页面活跃时钟：让访问者直观看到页面定时器在运行（每秒跳动一次）。
function pad(n){ return String(n).padStart(2,'0'); }
function fmt(dt){ return dt.getFullYear()+'-'+pad(dt.getMonth()+1)+'-'+pad(dt.getDate())+' '+pad(dt.getHours())+':'+pad(dt.getMinutes())+':'+pad(dt.getSeconds()); }
const clockEl = document.getElementById('clock');
const countdownEl = document.getElementById('countdown');
let remain = __REFRESH_SEC__;
function heartbeat(){
  clockEl.textContent = fmt(new Date());
  remain = remain <= 1 ? __REFRESH_SEC__ : remain - 1;
  const m = Math.floor(remain / 60), s = remain % 60;
  countdownEl.textContent = pad(m) + ':' + pad(s) + ' 后自动刷新';
}
heartbeat();
setInterval(heartbeat, 1000);
// 自动刷新时带时间戳参数绕过 GitHub Pages / 浏览器 CDN 缓存，确保拿到刚部署的最新页。
setTimeout(() => {
  const u = new URL(location.href);
  u.searchParams.set('_t', Date.now());
  location.href = u.toString();
}, __REFRESH_SEC__ * 1000);
"""

TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Cache-Control" content="no-cache, no-store, must-revalidate">
<meta http-equiv="Pragma" content="no-cache">
<meta http-equiv="Expires" content="0">
<title>__TITLE__</title><style>__CSS__</style></head><body>
<header class="brand"><div class="logo">MONITOR</div><div class="sub">A/B/C 条件监控</div></header>
<nav>__NAV__</nav>
<main><div class="toolbar"><input id="q" placeholder="搜索代码 / 名称 / 板块 / 日期"><span class="count" id="count"></span></div>
<div class="panel"><div class="table-wrap"><table><thead>__HEAD__</thead><tbody id="tbody">__BODY__</tbody></table></div></div>
<div class="pager"><button id="prev">上一页</button><span id="pageinfo"></span><button id="next">下一页</button></div></main>
<footer>__FOOTER__</footer><script>__JS__</script></body></html>
"""


def esc(value) -> str:
    return html.escape(str(value if value not in (None, "") else "—"), quote=True)


def css_class(value) -> str:
    try:
        number = float(str(value).replace("%", "").replace(",", ""))
    except ValueError:
        return ""
    return "up" if number > 0 else "down" if number < 0 else ""


def stock_link(code: str, name: str) -> str:
    code = str(code).zfill(6)
    return (
        f'<a class="stock-link" data-code="{esc(code)}" href="#" '
        f'onclick="return openQuote(\'{esc(code)}\', this)">{esc(name)}</a>'
    )


def detail_row(row: dict, columns: int) -> str:
    pairs = "".join(f"<div><b>{esc(k)}</b>: {esc(v)}</div>" for k, v in row.items())
    return f'<tr class="detail-row" data-open="0" style="display:none"><td colspan="{columns}"><div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:6px">{pairs}</div></td></tr>'


def sort_rows(rows: list[dict], is_15: bool) -> list[dict]:
    time_field = "时刻" if is_15 else "首次入选时间"
    ordered = sorted(rows, key=lambda r: (str(r.get(time_field) or ""), str(r.get("代码") or "")))
    return sorted(ordered, key=lambda r: str(r.get("记录日期") or ""), reverse=True)


def last_data_time(rows: list[dict], is_15: bool) -> str:
    """从 CSV 数据里取最新的时间戳，作为"数据最后更新"的直观证据。"""
    best = ""
    time_key = "时刻" if is_15 else "最近入选时间"
    for row in rows:
        day = str(row.get("记录日期") or "")
        tm = str(row.get(time_key) or "")
        value = f"{day} {tm}".strip()
        if value > best:
            best = value
    return best or "—（暂无数据）"


def build_footer(csv_name: str, label: str, rows: list[dict], is_15: bool) -> str:
    condition = label[0] if label else "A"
    generated = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
    last_update = last_data_time(rows, is_15)
    cond_blocks = []
    for key in ("A", "B", "C", "D"):
        current = "　◀ 当前页" if key == condition else ""
        cond_blocks.append(
            f'<h4>条件 {key}{current}</h4><p>{esc(CONDITIONS_TEXT.get(key, ""))}</p>'
        )
    conds = (
        '<div class="foot-conds"><h4>📋 选股条件说明</h4>'
        + "".join(cond_blocks)
        + f'<p class="common">{esc(COMMON_EXCLUDE)}</p>'
        + f'<p class="common">扫描节奏：交易日 09:30–15:00 共 {len(TICKS_50)} 刻，每 {TICK_MINUTES} 分钟一刻。</p>'
        + "</div>"
    )
    status = (
        '<div class="foot-status">'
        f'<span><span class="beat"></span>页面时钟 <b id="clock">--:--:--</b></span>'
        f'<span><b id="countdown">--:-- 后自动刷新</b></span>'
        f'<span>数据最后更新 <b>{esc(last_update)}</b></span>'
        f'<span>页面生成于 <b>{esc(generated)}</b></span>'
        "</div>"
    )
    source = f'<div style="margin-top:10px">数据源：<a href="./{esc(csv_name)}">{esc(csv_name)}</a></div>'
    return status + conds + source


def build_hot_sector_block() -> str:
    """今日热点板块区块（概念资金流 TOP + 行业资金流 TOP）。

    用户需求：知道「哪个板块有人炒起来」，好据此决定关注方向。
    数据来自 core/sector.py：
      - 概念题材榜：同花顺概念资金流（387 个概念，一次全拿，0.84 秒）
      - 行业热度榜：同花顺行业资金流（90 个行业，0.38 秒）
    两者都含「净额 / 涨跌幅 / 领涨股」，直接回答"谁在被炒"。
    """
    try:
        from core import sector as sector_mod
        hot = sector_mod.fetch_hot_concepts(15)
        heat = sector_mod.fetch_industry_heat()
    except Exception:  # noqa: BLE001
        return ""
    if not hot and not heat:
        return ""

    parts = ['<section class="hot-sector"><h3>🔥 今日热点板块</h3>']

    # 概念题材榜（按资金净额）
    if hot:
        rows = []
        for item in hot:
            net = item.get("净额")
            net_txt = f"{net/1e8:+.2f}亿" if net is not None else "—"
            pct = item.get("涨跌幅")
            pct_txt = f"{pct:+.2f}%" if isinstance(pct, (int, float)) else "—"
            leader = item.get("领涨股") or "—"
            lead_pct = item.get("领涨股涨幅")
            lead_txt = f"{leader} {lead_pct:+.1f}%" if leader != "—" and isinstance(lead_pct, (int, float)) else leader
            rows.append(
                f'<tr><td>{esc(item.get("板块", ""))}</td>'
                f'<td class="{css_class(pct)}">{pct_txt}</td>'
                f'<td class="{css_class(net)}">{net_txt}</td>'
                f'<td class="leader">{esc(str(lead_txt))}</td></tr>'
            )
        parts.append(
            '<div class="hot-col"><h4>题材概念（按资金净额）</h4><table class="hot-table">'
            "<thead><tr><th>板块</th><th>涨跌幅</th><th>资金净额</th><th>领涨股</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>"
        )

    # 行业热度榜（同花顺 90 个细分行业，按资金净额）
    ranked = sorted(
        [v for v in heat.values() if v.get("净额") is not None],
        key=lambda x: x["净额"], reverse=True,
    )[:15]
    if ranked:
        rows = []
        for i, item in enumerate(ranked, 1):
            pct = item.get("涨跌幅")
            net = item.get("净额")
            leader = item.get("领涨股") or "—"
            pct_cell = (f'<td class="{css_class(pct)}">{pct:+.2f}%</td>'
                        if isinstance(pct, (int, float)) else "<td>—</td>")
            net_cell = (f'<td class="{css_class(net)}">{net/1e8:+.2f}亿</td>'
                        if net is not None else "<td>—</td>")
            rows.append(
                f'<tr><td class="rank">{i}</td>'
                f'<td>{esc(item.get("名称", ""))}</td>'
                f'{pct_cell}{net_cell}'
                f'<td class="leader">{esc(leader)}</td></tr>'
            )
        parts.append(
            '<div class="hot-col"><h4>细分行业（按资金净额）</h4><table class="hot-table">'
            "<thead><tr><th>#</th><th>行业</th><th>涨跌幅</th><th>资金净额</th><th>领涨股</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div>"
        )

    parts.append("</section>")
    return "".join(parts)


def render_table(file_name: str, csv_name: str, label: str, is_15: bool) -> str:
    raw_rows = read_csv(DATA_DIR / csv_name)
    rows = sort_rows(raw_rows, is_15)
    columns = DISPLAY_15 if is_15 else DISPLAY_5
    head = "".join(f"<th>{esc(c)}</th>" for c in columns) + "<th>操作</th>"
    body_parts: list[str] = []
    current_slot = None
    for row in rows:
        if is_15:
            slot = row.get("时刻", "")
            if slot != current_slot:
                current_slot = slot
                body_parts.append(f'<tr class="slot-row"><td colspan="{len(columns)+1}">⏱ {esc(slot)}</td></tr>')
        cells = []
        for col in columns:
            value = row.get(col, "—")
            if col == "名称":
                cells.append(f"<td>{stock_link(row.get('代码',''), value)}</td>")
            elif col in {"当日涨幅(%)", "高于基准(%)", "涨速(%)", "MACD", "15分钟MACD", "5分钟MACD"}:
                cells.append(f'<td class="{css_class(value)}">{esc(value)}</td>')
            else:
                cells.append(f"<td>{esc(value)}</td>")
        search_text = " ".join(str(row.get(c, "")) for c in columns)
        cells.append(f'<td><button class="detail-btn">详情</button></td>')
        body_parts.append(f'<tr class="data-row" data-search="{esc(search_text)}">{"".join(cells)}</tr>')
        body_parts.append(detail_row(row, len(columns) + 1))
    nav = "".join(
        f'<a href="{esc(href)}" class="{"on" if href == file_name else ""}">{esc(text)}</a>'
        for href, text in NAV_ITEMS
    )
    footer = build_footer(csv_name, label, raw_rows, is_15)
    js = (
        JS_TEMPLATE.replace("__PAGE_SIZE__", str(PAGE_SIZE))
        .replace("__REFRESH_SEC__", str(PAGE_REFRESH_SECONDS))
    )
    # 热点板块区块只在首页（A 页）展示，避免 6 个页面重复。
    hot_block = build_hot_sector_block() if file_name == "indexA.html" else ""
    return (
        TEMPLATE.replace("__TITLE__", esc(label))
        .replace("__CSS__", CSS)
        .replace("__NAV__", nav)
        .replace("__HEAD__", head)
        .replace("__BODY__", hot_block + "".join(body_parts))
        .replace("__FOOTER__", footer)
        .replace("__JS__", js)
    )


def render_all() -> None:
    WEB_DIR.mkdir(parents=True, exist_ok=True)
    for file_name, csv_name, _, label, _, _ in PAGES:
        content = render_table(file_name, csv_name, label, is_15="15" in label)
        (WEB_DIR / file_name).write_text(content, encoding="utf-8")
        if file_name == "indexA.html":
            (WEB_DIR / "index.html").write_text(content, encoding="utf-8")
