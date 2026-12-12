"""补充字段批量源：涨停池 / 龙虎榜 / 大宗交易 / 北向持股。

背景
----
项目表头 `MAIN_FIELDS` 共 57 个字段，其中原先有 6 个恒为「—」（从未赋值）：
    主力净占比(%) / 涨速(%) / 所属行业 / 北向资金 / 龙虎榜 / 大宗交易
另有 3 个字段稀疏（近3日涨停次数 19%、上市板块 31%、成本区间 56%）。

本模块用**全市场/区间批量接口**一次性补齐这些字段——都是按日期或按代码
批量拉取，不做逐只请求，因此整轮开销只有数秒。

各接口与耗时（本机实测 2026-12-13）：
    涨停池     stock_zt_pool_em(date)            0.65s / 天（可拉多天）
    昨涨停池   stock_zt_pool_previous_em(date)   0.69s / 天
    龙虎榜     stock_lhb_detail_em(区间)         1.5s / 区间
    大宗交易   stock_dzjy_mrmx(symbol='A股')     0.88s / 区间
    北向持股   stock_hsgt_individual_em(symbol)  2.84s / 只（逐只，见下）

说明：
- 涨停池 / 龙虎榜 / 大宗交易 都是**按日期区间**的，一次覆盖全市场，
  按「代码」建索引即可，无需逐只调用。
- 北向持股 `stock_hsgt_individual_em` 签名是**逐只**（symbol=代码），
  且返回该股近 1683 个交易日的持股明细。逐只会很慢，因此**默认不启用**，
  仅在需要「北向资金」字段且候选池不大时按需调用（见 fetch_northbound）。
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta

import pandas as pd

from core import akshare_client as client

# 缓存 TTL（秒）：涨停/龙虎榜按交易日变化，缓存到当天收盘后失效即可。
_TTL_INTRADAY = 300      # 盘中 5 分钟
_TTL_DAILY = 6 * 3600    # 收盘后数据不再变，缓存 6 小时


def _cache_key(name: str) -> str:
    return f"extra_{name}"


def _read(name: str, ttl: int):
    return client.read_cache(_cache_key(name), ttl)


def _write(name: str, value) -> None:
    client.write_cache(_cache_key(name), value)


def _dt(d: str) -> str:
    return d.replace("-", "")


def fetch_zt_pool(date_str: str) -> dict[str, dict]:
    """涨停池：{代码: {封板资金, 首次封板时间, 连板数, 涨停统计, ...}}。

    date_str 形如 "20261211"。返回空 dict 表示该日无涨停或接口不可用。
    """
    name = f"zt_{date_str}"
    cached = _read(name, _TTL_DAILY)
    if cached is not None:
        return cached
    fn = getattr(client.ak, "stock_zt_pool_em", None)
    if not callable(fn):
        return {}
    try:
        df = fn(date=_dt(date_str))
    except Exception as exc:  # noqa: BLE001
        print(f"[extra] zt_pool {date_str} failed: {type(exc).__name__}: {str(exc)[:90]}")
        return {}
    if df is None or df.empty:
        _write(name, {})
        return {}
    out: dict[str, dict] = {}
    for _, row in df.iterrows():
        code = str(row.get("代码", "")).strip().zfill(6)
        if not code or code == "000000":
            continue
        out[code] = {k: row.get(k) for k in df.columns if k != "代码"}
    _write(name, out)
    print(f"[extra] zt_pool {date_str}: {len(out)} codes")
    return out


def fetch_zt_pool_series(end_date: str, days: int = 3) -> dict[str, int]:
    """近 N 个自然日的涨停次数：{代码: 次数}。

    用于 B 条件的「近 3 日无涨停」判定——比用日线涨幅近似更准确
    （能识别 ST 的 5% 涨停、一字板的封板时间等）。
    """
    base = datetime.strptime(end_date, "%Y-%m-%d")
    counts: dict[str, int] = {}
    hit_days = 0
    for offset in range(1, days + 1):
        day = base - timedelta(days=offset)
        pool = fetch_zt_pool(day.strftime("%Y%m%d"))
        if not pool:
            continue
        hit_days += 1
        for code in pool:
            counts[code] = counts.get(code, 0) + 1
    print(f"[extra] zt series {end_date} 近{days}日: {len(counts)} codes, 有效日 {hit_days}")
    return counts


def fetch_lhb(start_date: str, end_date: str) -> dict[str, dict]:
    """龙虎榜：{代码: {上榜原因, 龙虎榜净买额, 上榜日, ...}}。

    start/end 形如 "20261201" / "20261212"。
    """
    name = f"lhb_{start_date}_{end_date}"
    cached = _read(name, _TTL_DAILY)
    if cached is not None:
        return cached
    fn = getattr(client.ak, "stock_lhb_detail_em", None)
    if not callable(fn):
        return {}
    try:
        df = fn(start_date=_dt(start_date), end_date=_dt(end_date))
    except Exception as exc:  # noqa: BLE001
        print(f"[extra] lhb failed: {type(exc).__name__}: {str(exc)[:90]}")
        return {}
    if df is None or df.empty:
        _write(name, {})
        return {}
    out: dict[str, dict] = {}
    for _, row in df.iterrows():
        code = str(row.get("代码", "")).strip().zfill(6)
        if not code or code == "000000":
            continue
        item = {k: row.get(k) for k in df.columns if k != "代码"}
        # 同一只票可能多日上榜，保留最近一条 + 累计上榜次数
        if code in out:
            out[code]["上榜次数"] = out[code].get("上榜次数", 1) + 1
        else:
            item["上榜次数"] = 1
            out[code] = item
    _write(name, out)
    print(f"[extra] lhb {start_date}~{end_date}: {len(out)} codes")
    return out


def fetch_dzjy(start_date: str, end_date: str) -> dict[str, dict]:
    """大宗交易：{代码: {成交额, 成交价, 折溢率, 交易日期, ...}}。"""
    name = f"dzjy_{start_date}_{end_date}"
    cached = _read(name, _TTL_DAILY)
    if cached is not None:
        return cached
    fn = getattr(client.ak, "stock_dzjy_mrmx", None)
    if not callable(fn):
        return {}
    try:
        df = fn(symbol="A股", start_date=_dt(start_date), end_date=_dt(end_date))
    except Exception as exc:  # noqa: BLE001
        print(f"[extra] dzjy failed: {type(exc).__name__}: {str(exc)[:90]}")
        return {}
    if df is None or df.empty:
        _write(name, {})
        return {}
    out: dict[str, dict] = {}
    for _, row in df.iterrows():
        code = str(row.get("证券代码", "")).strip().zfill(6)
        if not code or code == "000000":
            continue
        item = {k: row.get(k) for k in df.columns if k != "证券代码"}
        out.setdefault(code, item)
    _write(name, out)
    print(f"[extra] dzjy {start_date}~{end_date}: {len(out)} codes")
    return out


def fetch_northbound(code: str) -> dict | None:
    """北向持股（逐只，较慢，仅按需调用）。

    返回该股最近一期的北向持股明细；接口不可用返回 None。
    """
    fn = getattr(client.ak, "stock_hsgt_individual_em", None)
    if not callable(fn):
        return None
    key = f"nb_{code}"
    cached = client.read_cache(key, _TTL_DAILY)
    if cached is not None:
        return cached
    try:
        df = fn(symbol=code)
    except Exception as exc:  # noqa: BLE001
        print(f"[extra] northbound {code} failed: {type(exc).__name__}: {str(exc)[:70]}")
        return None
    if df is None or df.empty:
        client.write_cache(key, {})
        return {}
    row = df.iloc[-1]
    out = {
        "持股日期": row.get("持股日期"),
        "持股数量": row.get("持股数量"),
        "持股市值": row.get("持股市值"),
        "今日增持资金": row.get("今日增持资金"),
        "今日增持股数": row.get("今日增持股数"),
        "持股数量占A股百分比": row.get("持股数量占A股百分比"),
    }
    client.write_cache(key, out)
    return out


def is_northbound_enabled() -> bool:
    """北向持股逐只较慢（~2.8s/只），默认关闭；候选池小时可开启。"""
    return os.environ.get("NORTHBOUND_ENABLED", "0").strip().lower() in {"1", "true", "yes"}


# 申万一级行业代码（31 个，2021 版；801020 采掘已于 2021-12 废止）。
# 用于建立「个股 → 所属行业」映射。
_SW_LEVEL1 = [
    "801010.SI",  # 农林牧渔
    "801030.SI",  # 基础化工
    "801040.SI",  # 钢铁
    "801050.SI",  # 有色金属
    "801080.SI",  # 电子
    "801110.SI",  # 家用电器
    "801120.SI",  # 食品饮料
    "801130.SI",  # 纺织服饰
    "801140.SI",  # 轻工制造
    "801150.SI",  # 医药生物
    "801160.SI",  # 公用事业
    "801170.SI",  # 交通运输
    "801180.SI",  # 房地产
    "801200.SI",  # 商贸零售
    "801210.SI",  # 社会服务
    "801230.SI",  # 综合
    "801710.SI",  # 建筑材料
    "801720.SI",  # 建筑装饰
    "801730.SI",  # 电力设备
    "801740.SI",  # 国防军工
    "801750.SI",  # 计算机
    "801760.SI",  # 传媒
    "801770.SI",  # 通信
    "801780.SI",  # 银行
    "801790.SI",  # 非银金融
    "801880.SI",  # 汽车
    "801890.SI",  # 机械设备
    "801950.SI",  # 煤炭
    "801960.SI",  # 石油石化
    "801970.SI",  # 环保
    "801980.SI",  # 美容护理
]


def fetch_industry_map(force: bool = False) -> dict[str, str]:
    """个股 → 申万一级行业：{"600519": "食品饮料"}。

    ⚠️ 该接口**必须串行**调用（并发 8 会触发源站限流，只成功 1/31），
    31 个行业串行约 60~80 秒。因此**不放进扫描关键路径**：
      - 扫描时只读缓存（首次缺失就返回空，字段留「—」）；
      - 需要时手动跑 `python scripts/build_industry_map.py` 预热一次（缓存 24 小时）。
    """
    cached = None if force else _read("industry_map", _TTL_DAILY)
    if cached is not None:
        return cached
    fn = getattr(client.ak, "index_third_cons_sw", None)
    if not callable(fn):
        return {}
    out: dict[str, str] = {}
    for sym in _SW_LEVEL1:
        try:
            df = fn(symbol=sym)
        except Exception:  # noqa: BLE001
            continue
        if df is None or df.empty or "申万1级" not in df.columns:
            continue
        industry = str(df.iloc[0]["申万1级"]).strip()
        for _, row in df.iterrows():
            code = str(row.get("股票代码", "")).split(".")[0].strip().zfill(6)
            if code and code != "000000":
                out.setdefault(code, industry)
    if out:
        _write("industry_map", out)
    print(f"[extra] industry map: {len(out)} codes across {len(_SW_LEVEL1)} SW industries")
    return out


def read_industry_map() -> dict[str, str]:
    """只读缓存的行业映射（扫描关键路径用，不触发网络请求）。"""
    return _read("industry_map", _TTL_DAILY) or {}


def fetch_speed_batch(codes: list[str], end: str) -> dict[str, float]:
    """涨速：最近 3 分钟的价格变化率（%）。

    用 eltdx 1 分钟线批量算： (最新价 / 3分钟前价 - 1) * 100。
    end 形如 "2026-12-11 15:00"。
    """
    if not codes:
        return {}
    try:
        from core import eltdx_source as ex
        maps = ex.fetch_min_batch(codes, "1m", count=60, end=end)
    except Exception as exc:  # noqa: BLE001
        print(f"[extra] speed batch failed: {type(exc).__name__}: {exc}")
        return {}
    out: dict[str, float] = {}
    for code, df in maps.items():
        if df is None or getattr(df, "empty", True) or "收盘" not in df.columns:
            continue
        closes = [c for c in df["收盘"].tolist() if c is not None]
        if len(closes) < 4:
            continue
        latest, prev = closes[-1], closes[-4]
        if prev:
            out[code] = round((latest / prev - 1) * 100, 3)
    return out
