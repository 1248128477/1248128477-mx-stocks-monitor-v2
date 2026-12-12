"""板块（申万一级行业）归属与热度。

用户需求（2026-12-13）：
    「行业改成板块吧？我要知道股大概是哪个板块，哪个板块有人炒起来。我好决定。」

因此把原来的「所属行业」升级为「所属板块 + 板块热度」两层：

1. **所属板块**：申万一级行业（31 个），粒度正好是「大概的板块」。
   个股→板块映射来自申万行业成分表，**必须串行**拉（并发会触发源站限流，
   实测并发 8 只成功 1/31），31 个行业约 60~80 秒，因此**离线预热**：
   `python scripts/build_industry_map.py`，结果缓存 24 小时。

2. **板块热度**：申万一级行业的实时行情（`index_spot_sw('一级行业')`，
   1.04 秒拿到全部 31 个行业的昨收/今开/最新价/成交额），由此算出
   当日涨跌幅、成交额，并给出**在 31 个行业里的涨跌排名**——
   这就是「哪个板块有人炒起来」的直接答案。

3. **今日热点榜**：概念板块资金流（`stock_fund_flow_concept_ths`，
   387 个概念 / 0.84 秒），含净额、涨跌幅、领涨股 —— 题材维度的热度。
"""

from __future__ import annotations

import os

import pandas as pd

from core import akshare_client as client

# 申万一级行业：代码 → 名称（与 index_spot_sw 返回的指数代码一致）
SW_LEVEL1_NAMES = {
    "801010": "农林牧渔", "801030": "基础化工", "801040": "钢铁", "801050": "有色金属",
    "801080": "电子", "801110": "家用电器", "801120": "食品饮料", "801130": "纺织服饰",
    "801140": "轻工制造", "801150": "医药生物", "801160": "公用事业", "801170": "交通运输",
    "801180": "房地产", "801200": "商贸零售", "801210": "社会服务", "801230": "综合",
    "801710": "建筑材料", "801720": "建筑装饰", "801730": "电力设备", "801740": "国防军工",
    "801750": "计算机", "801760": "传媒", "801770": "通信", "801780": "银行",
    "801790": "非银金融", "801880": "汽车", "801890": "机械设备", "801950": "煤炭",
    "801960": "石油石化", "801970": "环保", "801980": "美容护理",
}

_TTL = 300  # 盘中 5 分钟


def _to_yuan(text, default_unit: str = "亿") -> float | None:
    """金额 → 元。

    同花顺不同表的金额格式不一样，必须区别处理：
      - **行业/概念资金流表**：`流入资金/流出资金/净额/成交额` 是**纯数字，单位亿**
        （如 净额 -1.87 表示 -1.87 亿）→ default_unit="亿"
      - **个股资金流表**：带单位后缀（'9549.06万' / '1.95亿'）→ 按后缀换算

    之前两种表共用「无后缀按元处理」的逻辑，导致行业表净额被当成 1.87 元，
    页面显示成 +0.00亿。
    """
    if text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text) * (1e8 if default_unit == "亿" else 1.0)
    s = str(text).strip().replace(",", "")
    if not s or s in {"-", "—"}:
        return None
    mult = 1.0
    if s.endswith("亿"):
        mult, s = 1e8, s[:-1]
    elif s.endswith("万"):
        mult, s = 1e4, s[:-1]
    else:
        mult = 1e8 if default_unit == "亿" else 1.0
    try:
        return float(s) * mult
    except ValueError:
        return None


def fetch_sw_industry_spot() -> dict[str, dict]:
    """申万一级行业实时行情 + 热度排名。

    返回 {代码: {"名称","涨跌幅","成交额(元)","排名","总数","领涨"}}。
    """
    cached = client.read_cache("sw_industry_spot", _TTL)
    if cached is not None:
        return cached
    fn = getattr(client.ak, "index_spot_sw", None)
    if not callable(fn):
        return {}
    try:
        df = fn(symbol="一级行业")
    except Exception as exc:  # noqa: BLE001
        print(f"[sector] sw spot failed: {type(exc).__name__}: {str(exc)[:90]}")
        return {}
    if df is None or df.empty:
        return {}
    rows = []
    for _, r in df.iterrows():
        code = str(r.get("指数代码", "")).strip()
        prev = r.get("昨收盘")
        last = r.get("最新价")
        try:
            pct = (float(last) / float(prev) - 1) * 100 if float(prev) else None
        except (TypeError, ValueError):
            pct = None
        rows.append({
            "代码": code,
            "名称": str(r.get("指数名称", "")).strip() or SW_LEVEL1_NAMES.get(code, ""),
            "涨跌幅": round(pct, 2) if pct is not None else None,
            # 申万指数的成交额量级与同花顺不同（原始单位，未做换算，仅备用参考）
            "成交额": _to_yuan(r.get("成交额"), default_unit=""),
        })
    # 排名：按涨跌幅从高到低
    ranked = sorted([r for r in rows if r["涨跌幅"] is not None],
                    key=lambda x: x["涨跌幅"], reverse=True)
    total = len(ranked)
    for i, r in enumerate(ranked, 1):
        r["排名"] = i
        r["总数"] = total
    for r in rows:
        r.setdefault("排名", None)
        r.setdefault("总数", total)
    out = {r["代码"]: r for r in rows}
    client.write_cache("sw_industry_spot", out)
    top = ", ".join(f"{r['名称']}{r['涨跌幅']:+.2f}%" for r in ranked[:3])
    print(f"[sector] sw industry spot: {len(out)} industries, top3: {top}")
    return out


def fetch_industry_heat() -> dict[str, dict]:
    """同花顺 90 个行业的热度（涨跌幅 / 净流入 / 领涨股），按行业名索引。

    0.38 秒一次拿到全市场行业——这是「哪个板块有人炒」最直接的答案。
    """
    cached = client.read_cache("ths_industry_heat", _TTL)
    if cached is not None:
        return cached
    fn = getattr(client.ak, "stock_fund_flow_industry_ths", None)
    if not callable(fn):
        return {}
    try:
        df = fn(symbol="即时")
    except Exception as exc:  # noqa: BLE001
        print(f"[sector] ths industry heat failed: {type(exc).__name__}: {str(exc)[:90]}")
        return {}
    if df is None or df.empty:
        return {}
    out: dict[str, dict] = {}
    for _, r in df.iterrows():
        name = str(r.get("行业", "")).strip()
        if not name:
            continue
        out[name] = {
            "名称": name,
            "涨跌幅": r.get("行业-涨跌幅"),
            "净额": _to_yuan(r.get("净额")),
            "公司家数": r.get("公司家数"),
            "领涨股": str(r.get("领涨股", "") or "").strip(),
            "领涨股涨幅": r.get("领涨股-涨跌幅"),
        }
    client.write_cache("ths_industry_heat", out)
    print(f"[sector] ths industry heat: {len(out)} industries")
    return out


def read_industry_map() -> dict[str, str]:
    """只读缓存的「个股 → 行业」映射（不触发网络请求）。

    主路径是**东财直连快照的 f100（所属行业）**，已由
    core/akshare_client.py 的 _merge_em_extras 合进 base，无需额外映射表。
    本函数仅作离线预热的备用（scripts/build_industry_map.py，申万口径）。
    """
    return client.read_cache("extra_industry_map", 24 * 3600) or {}


def fetch_hot_concepts(top_n: int = 20) -> list[dict]:
    """今日热点概念榜（按资金净额排序）。

    同花顺概念资金流：387 个概念一次全拿到（~0.84 秒），
    含「净额/涨跌幅/领涨股/领涨股涨幅」，是题材维度的热度榜。
    """
    cached = client.read_cache("hot_concepts", _TTL)
    if cached is not None:
        return cached[:top_n]
    fn = getattr(client.ak, "stock_fund_flow_concept_ths", None)
    if not callable(fn):
        return []
    try:
        df = fn(symbol="即时")
    except Exception as exc:  # noqa: BLE001
        print(f"[sector] hot concepts failed: {type(exc).__name__}: {str(exc)[:90]}")
        return []
    if df is None or df.empty:
        return []
    out = []
    for _, r in df.iterrows():
        out.append({
            "板块": str(r.get("行业", "")).strip(),
            "涨跌幅": r.get("行业-涨跌幅"),
            "净额": _to_yuan(r.get("净额")),
            "公司家数": r.get("公司家数"),
            "领涨股": str(r.get("领涨股", "") or "").strip(),
            "领涨股涨幅": r.get("领涨股-涨跌幅"),
        })
    # 按净额降序；净额缺失按涨跌幅排
    out.sort(key=lambda x: (x["净额"] is not None, x["净额"] or -1e18), reverse=True)
    client.write_cache("hot_concepts", out)
    return out[:top_n]


def is_hot_sector_enabled() -> bool:
    """概念热点榜是否启用（默认开，0.84 秒成本很低）。"""
    return os.environ.get("HOT_SECTOR", "1").strip().lower() in {"1", "true", "yes"}


def compute_leader_ranks(spot_df=None) -> dict[str, dict]:
    """算「板块当日排名」与「个股在板块内排名」。

    返回 {代码: {"板块排名": int|None, "板块内排名": int|None, "板块": 行业名}}。

    数据来源：
      - 行业归属：东财直连快照的 f100（已在 base 里），或申万映射缓存
      - 个股涨幅：全市场快照（新浪/东财）
      - 板块热度排名：申万一级行业实时行情 index_spot_sw('一级行业')（31 个）

    「板块内排名」= 该股在同板块所有股票里按当日涨幅的名次（1=领涨）。
    """
    import pandas as pd

    # 1) 板块归属
    industry_map = read_industry_map()

    # 2) 全市场个股涨幅（快照）
    if spot_df is None:
        try:
            from core import akshare_client as client_mod
            spot_df = client_mod.normalize_spot(client_mod.fetch_spot())
        except Exception:  # noqa: BLE001
            return {}
    if spot_df is None or spot_df.empty or "代码" not in spot_df.columns:
        return {}

    pct_col = next((c for c in ("涨跌幅", "当日涨幅(%)") if c in spot_df.columns), None)
    ind_col = next((c for c in ("所属行业", "所属板块") if c in spot_df.columns), None)
    if not pct_col:
        return {}

    rows = []
    for _, r in spot_df.iterrows():
        code = str(r.get("代码", "")).strip().zfill(6)
        if not code or code == "000000":
            continue
        pct = _to_float(r.get(pct_col))
        if pct is None:
            continue
        sector = ""
        if ind_col:
            sector = str(r.get(ind_col, "") or "").strip()
        if not sector:
            sector = industry_map.get(code, "")
        rows.append({"代码": code, "涨幅": pct, "板块": sector})

    if not rows:
        return {}
    df = pd.DataFrame(rows)

    # 3) 板块内排名（按涨幅降序）
    df = df.sort_values(["板块", "涨幅"], ascending=[True, False])
    df["板块内排名"] = df.groupby("板块").cumcount() + 1
    df = df[df["板块"] != ""]

    # 4) 板块当日排名（申万 31 个行业的涨幅排名；拿不到则留空）
    sector_rank = {}
    spot_ind = fetch_sw_industry_spot()
    for item in spot_ind.values():
        if item.get("排名"):
            sector_rank[item["名称"]] = item["排名"]
    if not sector_rank:
        # 退回用同花顺行业热度按涨幅排名（90 个细分行业）
        heat = fetch_industry_heat()
        ranked = sorted(
            [v for v in heat.values() if isinstance(v.get("涨跌幅"), (int, float))],
            key=lambda x: x["涨跌幅"], reverse=True,
        )
        for i, v in enumerate(ranked, 1):
            sector_rank[v["名称"]] = i

    out: dict[str, dict] = {}
    for _, r in df.iterrows():
        out[r["代码"]] = {
            "板块": r["板块"],
            "板块内排名": int(r["板块内排名"]),
            "板块排名": sector_rank.get(r["板块"]),
        }
    return out


def _to_float(value):
    try:
        if value is None or value == "" or value == "—":
            return None
        return float(str(value).replace("%", "").replace(",", ""))
    except (TypeError, ValueError):
        return None
