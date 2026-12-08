"""东方财富妙想选股 MCP 客户端（一次请求拿服务端筛选结果，替代逐只取全市场快照）。

设计目标：把原来"新浪全量 5582 只快照 + 逐只取 6 类数据（约 600 次 HTTP）"改成
"妙想 API 一次请求拿候选（服务端已按涨幅/量比/换手/市值/排除条件粗筛）+ 腾讯批量
补齐缺失字段 + 本地只对候选算 MACD（几十只）"，请求量降一个数量级。

授权：EM_API_KEY 从环境变量读取（GitHub Actions 里配在 Secrets）。本地可从
~/.mx-skills/em_api_key 读取。无 key 时抛 MissingApiKey，由调用方回退到旧的新浪源。

字段：妙想返回英文/中文动态列，按 displayName 映射成 run_scan.make_base 需要的
中文列名；缺失字段（振幅/成交额/流通市值/今开）由腾讯批量快照补齐。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import requests

MCP_URL = "https://ai-saas.eastmoney.com/proxy/b/mcp/tool/selectSecurity"

# A/B/C 三套条件的真正并集下限（宽松粗筛）：服务端只按「三套都要满足」的
# 公共条件捞候选，本地再用 core/conditions.py 严格判定 A/B/C。
#
# 关键：不能把 B 专有门槛（净利润>0、负债率<70%）前置到服务端——A/C 条件
# 并不要求利润/负债率，前置会误杀「符合 A/C 但利润为负或负债高」的票，违背
# 「符合 A 写 csvA、符合 B 写 csvB、符合 C 写 csvC」的口径。这些判定只在本地
# conditions.py 的 B 分支里做。
QUERY = (
    "A股，剔除北交所、科创板、创业板，剔除ST股和退市股，"
    "涨跌幅在1%到5%之间，量比大于1.2，换手率在3%到12%之间，"
    "总市值在20亿到200000亿之间，"
    # B 条件专属字段：让妙想一次返回，避免再靠 akshare 逐只接口抓（那些接口
    # 在 Actions 里失败/限流会让 B 专属字段全变「—」，导致 B 恒不选）。
    # 实测这些列妙想都能返回：振幅/流通市值/主力净额/扣非净利润/资产负债率/
    # 今开(开盘价)/5日均线。A/C 不用这些字段，取不到也不影响。
    "列出代码、名称、最新价、涨跌幅、量比、换手率、振幅、流通市值、"
    "主力净额、扣非净利润、资产负债率、开盘价、5日均线、总市值、成交额"
)

# 妙想显示名前缀 -> make_base 源字段。
# 真实返回的列名带日期后缀（如「最新价(元)-2026.12.08」），所以用前缀匹配，
# 而不是精确全名。值即 run_scan.make_base 读取的字段名。
_MX_FIELD_MAP = {
    "代码": "代码",
    "证券代码": "代码",
    "名称": "名称",
    "股票简称": "名称",
    "上市板块": "上市板块",
    "最新价": "最新价",
    "涨跌幅": "涨跌幅",
    "量比": "量比",
    "换手率": "换手率",
    "振幅": "振幅",
    "成交额": "成交额",
    "总市值": "总市值",
    "流通市值": "流通市值",
    "今开": "今开",
    "开盘价": "今开",  # 妙想列名是「开盘价(日线不复权)(元)-...」
    "市盈率": "市盈率-动态",
    "市净率": "市净率",
    # ↓ B 条件专属字段：由妙想直接供数，避免依赖 akshare 东财逐只接口（易失败）
    "主力净额": "主力净额",                       # 主力净流入(元)，含中文单位
    "主力净流入": "主力净额",                     # 同义列名
    "扣除非经常性损益后归属于母公司股东的净利润": "扣非净利润",  # 含「|报告期」后缀
    "扣非净利润": "扣非净利润",
    "资产负债率": "资产负债率",                   # 含「|报告期」后缀，单位%
    "5日均线": "MA5",                             # 均价，元
    "ma5": "MA5",
}


class MissingApiKey(RuntimeError):
    """无可用 EM_API_KEY，调用方应回退到旧数据源。"""


class ApiKeyExpired(RuntimeError):
    """EM_API_KEY 失效（401），调用方应告警并回退。"""


def _load_api_key() -> str:
    key = (os.environ.get("EM_API_KEY") or "").strip()
    if key:
        return key
    p = Path.home() / ".mx-skills" / "em_api_key"
    if p.exists():
        k = p.read_text(encoding="utf-8", errors="replace").strip()
        if k:
            return k
    return ""


def mcp_call(query: str, api_key: str, timeout: float = 40.0) -> dict:
    meta = {
        "query": query,
        "selectType": "A股",
        "toolContext": {
            "callId": f"call_{uuid.uuid4().hex[:8]}",
            "userInfo": {"userId": f"user_{uuid.uuid4().hex[:8]}"},
        },
    }
    resp = requests.post(
        MCP_URL,
        json=meta,
        headers={
            "Content-Type": "application/json",
            "em_api_key": api_key,
            "x-open-id-vendor": "tencent",
            "x-open-id-app": "workbuddy",
        },
        timeout=timeout,
    )
    if resp.status_code == 401:
        raise ApiKeyExpired("EM_API_KEY 失效 (HTTP 401)")
    payload = resp.json()
    if payload.get("status") in (-1, "-1") or payload.get("code") in (401, "401"):
        raise ApiKeyExpired(f"EM_API_KEY 失效: {payload.get('message')}")
    if payload.get("code") not in (0, "0", 200, "200", None):
        raise RuntimeError(f"妙想 API 业务错误: {payload.get('message')}")
    data = payload.get("data") or {}
    if not data:
        raise RuntimeError("妙想 API 返回空数据")
    return data


def parse_rows(data: dict) -> list[dict]:
    """把妙想返回的候选解析成中文列名 dict 列表。

    兼容三种已知返回结构（真机实测 + 历史文档）：
      1. MCP 工具格式：data 是 list，元素含 columns(list[str]) + items(list[list])
         —— 这是 https://ai.eastmoney.com/skills 选股工具当前真实返回格式，
            列名带日期后缀（如「最新价(元)-2026.12.08」）。
      2. dataList + columns：data.allResults.result 或 data 本身，columns 为
         list[dict]（field/displayName）或 list[str]，dataList 为 list[dict]。
      3. 顶层直接是 list[dict]。
    """
    if not data:
        return []

    # ---- 结构 1：list of {columns, items}（二维表） ----
    if isinstance(data, list):
        return _parse_table_list(data)

    # dataList 可能嵌在 allResults.result，也可能直接在 data 下
    node = (data.get("allResults") or {}).get("result") or data
    data_list = node.get("dataList") if isinstance(node, dict) else None
    columns = node.get("columns") if isinstance(node, dict) else None
    if data_list is None and isinstance(data, dict):
        data_list = data.get("dataList")
        columns = columns or data.get("columns")

    # ---- 结构 3：顶层 list[dict] ----
    if isinstance(data_list, list) and data_list and isinstance(data_list[0], dict) and not columns:
        return [_clean_row(r) for r in data_list if isinstance(r, dict)]

    # ---- 结构 2：dataList(list[dict]) + columns ----
    if isinstance(data_list, list) and data_list and isinstance(data_list[0], dict):
        col_map: dict[str, str] = {}
        order: list[str] = []
        for c in columns or []:
            if isinstance(c, dict):
                en = c.get("field") or c.get("name") or c.get("key")
                cn = c.get("displayName") or c.get("title") or c.get("label") or en
            else:
                en = cn = str(c)
            if en is not None and cn is not None:
                col_map[str(en)] = str(cn)
                order.append(str(en))
        rows: list[dict] = []
        for raw in data_list:
            if not isinstance(raw, dict):
                continue
            cn_row: dict[str, object] = {}
            for en in order:
                if en in raw:
                    cn_row[col_map[en]] = _cell(raw[en])
            # columns 缺失或与 dataList 键不一致时，退回原始键
            if not cn_row:
                cn_row = _clean_row(raw)
            rows.append(cn_row)
        return rows

    # columns + items 直接挂在 data 顶层
    if isinstance(columns, list) and isinstance(data.get("items"), list):
        return _parse_table_list([{"columns": columns, "items": data["items"]}])
    return []


def _cell(v: object) -> str:
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def _clean_row(raw: dict) -> dict[str, str]:
    return {str(k): _cell(v) for k, v in raw.items()}


def _parse_table_list(tables: list) -> list[dict]:
    """解析 [{columns:[str], items:[[...]]}, ...] 二维表结构。"""
    rows: list[dict] = []
    for tbl in tables:
        if not isinstance(tbl, dict):
            continue
        columns = tbl.get("columns") or []
        items = tbl.get("items") or []
        names: list[str] = []
        for c in columns:
            if isinstance(c, dict):
                names.append(str(c.get("displayName") or c.get("title") or c.get("field") or ""))
            else:
                names.append(str(c))
        for item in items:
            if not isinstance(item, (list, tuple)):
                continue
            row: dict[str, str] = {}
            for i, name in enumerate(names):
                if name and i < len(item):
                    row[name] = _cell(item[i])
            if row:
                rows.append(row)
    return rows


def _find_col(headers: list[str], key: str) -> str | None:
    for h in headers:
        if h == key or h.startswith(key):
            return h
    return None


def fetch_candidates(query: str = QUERY) -> list[dict]:
    """返回妙想粗筛后的候选（已映射成 make_base 源字段的中文列名 dict 列表）。"""
    api_key = _load_api_key()
    if not api_key:
        raise MissingApiKey("无 EM_API_KEY，回退新浪源")
    data = mcp_call(query, api_key)
    rows = parse_rows(data)
    print(f"[mx] parsed {len(rows)} rows from API response")
    if not rows:
        return []
    headers = list(rows[0].keys())
    # 列名带日期后缀，用前缀匹配（_find_col 已支持 startswith），并对多个候选
    # 前缀取第一个命中的；同时兼容"名称/股票简称"这种同义列。
    src: dict[str, str | None] = {}
    for cn in _MX_FIELD_MAP:
        hit = _find_col(headers, cn)
        if hit is None:
            # 尝试去掉括号内容再匹配，如「最新价(元)-2026.12.08」->「最新价」
            continue
        # 同名映射只保留首次命中（如 代码/证券代码 都指向"代码"字段）
        src.setdefault(_MX_FIELD_MAP[cn], hit)
    # 代码必须存在
    code_col = src.get("代码")
    if not code_col:
        raise RuntimeError(f"妙想返回缺少代码列，实际列：{headers[:12]}")

    out: list[dict] = []
    for r in rows:
        code = (r.get(code_col) or "").strip()
        # 去掉可能附加的交易所后缀，保留 6 位数字
        code = "".join(ch for ch in code if ch.isdigit())[:6]
        if not code:
            continue
        item: dict[str, object] = {}
        for field, col in src.items():
            item[field] = (r.get(col) or "").strip() if col else ""
        item["代码"] = code
        out.append(item)
    return out
