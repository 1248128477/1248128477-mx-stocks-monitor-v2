"""akshare compatibility layer with retry, cache and source fallback."""

from __future__ import annotations

import concurrent.futures as cf
import json
import os
import pickle
import time
from datetime import datetime
from functools import wraps
from pathlib import Path

import akshare as ak
import pandas as pd
import requests

from config.settings import CACHE_DIR, CST, MIN_CACHE_TTL, SPOT_CACHE_TTL

# 全局 Session：复用 TCP 连接（Keep-Alive），批量请求时省去反复握手；配正常 UA。
# requests 的 Session 本身线程安全用于只读 GET 的场景在实践中可用；这里每个线程
# 只用 headers 不同的 GET，不共享可变状态。
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "Mozilla/5.0", "Referer": "https://gu.qq.com/"})


def _http_get(url: str, **kwargs):
    """统一走全局 Session，带浏览器 UA；调用方仍可覆盖 headers。"""
    return _SESSION.get(url, **kwargs)


def _first_callable(*names):
    for name in names:
        fn = getattr(ak, name, None)
        if callable(fn):
            return fn
    return None


SPOT_SINA = _first_callable("stock_zh_a_spot_sina", "stock_zh_a_spot")
# 日线走腾讯（stock_zh_a_hist_tx），新浪直连兜底。
HIST_DAILY_TX = _first_callable("stock_zh_a_hist_tx")
# 东财财报（datacenter-web 通道，实测稳定 1.0s/只）——**唯一保留的东财接口**。
FIN_ABSTRACT = _first_callable("stock_financial_abstract")

# ------------------------------------------------------------------
# 已移除的东财 push2 系接口（实测 push2his/push2 全部 Push2RateLimitError，
# 且其内部 py_mini_racer 在并发 enrich 线程中触发 Segmentation fault）：
#   stock_zh_a_spot_em          全市场快照  → 改用新浪 _spot_sina_full + 腾讯补量比
#   stock_zh_a_hist_em          日线        → 改用腾讯 / 新浪 / eltdx 批量
#   stock_zh_a_hist_min_em      分钟线      → 改用腾讯 mkline / 新浪直连 / eltdx 批量
#   stock_cyq_em                筹码分布    → 改用 core/chip_estimate.py 本地估算
#   stock_fund_flow_individual_hist_em 资金流 → 改用 core/fund_flow_batch.py 同花顺全市场批量
# 详见 docs/数据源选型.md（scripts/bench_sources.py 可复现）。
# ------------------------------------------------------------------


def market_of(code: str) -> str:
    code = str(code).zfill(6)
    if code.startswith(("5", "6", "9")):
        return "sh"
    return "sz"


# 东财 clist 直连：akshare 的 stock_zh_a_spot_em 底层写死 push2.eastmoney.com，
# 该主域在实网/Actions 常返回 502；而 82.push2.eastmoney.com 子域可用。
# 直连一次拿全市场全字段快照，含 akshare 封装拿不到的：
#   f22 涨速 / f62 主力净流入-净额 / f184 主力净占比 / f100 所属行业
# —— 这四个正是项目表头里长期为空（恒「—」）的字段。
_EM_SPOT_HOSTS = ("82.push2.eastmoney.com", "push2.eastmoney.com")
_EM_SPOT_FIELDS = {
    "f12": "代码", "f14": "名称", "f2": "最新价", "f3": "涨跌幅",
    "f4": "涨跌额", "f5": "成交量", "f6": "成交额", "f7": "振幅",
    "f8": "换手率", "f10": "量比", "f9": "市盈率-动态", "f23": "市净率",
    "f20": "总市值", "f21": "流通市值", "f17": "今开", "f18": "昨收",
    "f22": "涨速", "f62": "主力净流入-净额", "f184": "主力净占比",
    "f100": "所属行业",
}
_EM_SPOT_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"  # 沪深主板+创业+科创，排除北证


def _spot_em_direct() -> pd.DataFrame | None:
    """直连东财可用子域分页拉全市场快照，映射成 akshare spot_em 的中文列名。"""
    fields = ",".join(_EM_SPOT_FIELDS)
    for host in _EM_SPOT_HOSTS:
        rows: list[dict] = []
        total = 0
        empty_pages = 0
        for pn in range(1, 60):
            diff = None
            # 东财偶发 502/空响应：单页重试 3 次，仍失败则跳过该页，不让整批前功尽弃。
            for attempt in range(3):
                try:
                    resp = _http_get(
                        f"https://{host}/api/qt/clist/get",
                        params={
                            "pn": pn, "pz": 100, "po": 1, "np": 1,
                            "fltt": 2, "invt": 2, "fid": "f3",
                            "fs": _EM_SPOT_FS, "fields": fields,
                        },
                        headers={"User-Agent": "Mozilla/5.0"},
                        timeout=20,
                    )
                    payload = resp.json()
                    data = payload.get("data") or {}
                    diff = data.get("diff") or []
                    total = int(data.get("total", 0) or 0)
                    break
                except Exception as exc:  # noqa: BLE001
                    if attempt == 2:
                        print(f"[akshare] direct spot {host} page {pn} failed: {type(exc).__name__}")
                    time.sleep(1)
            if not diff:
                empty_pages += 1
                # 连续 2 页拿不到数据视为到底/被限流，停止翻页（total 有时返回 0）。
                if empty_pages >= 2:
                    break
                continue
            empty_pages = 0
            rows.extend(diff)
            if total and len(rows) >= total:
                break
        if rows:
            df = pd.DataFrame(rows).rename(columns=_EM_SPOT_FIELDS)
            # fltt=2 下停牌/无值字段可能是 "-"；统一转数值，缺失留 NaN。
            for col in ("最新价", "涨跌幅", "换手率", "量比", "振幅",
                        "总市值", "流通市值", "今开", "成交额", "主力净流入-净额"):
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors="coerce")
            print(f"[akshare] direct spot ok via {host}: {len(df)}/{total} rows")
            return df
    return None


def _daily_sina_direct(code: str, start_date: str, end_date: str) -> pd.DataFrame | None:
    """新浪日线直连兜底：东财 push2his(502)/腾讯 qfq(501) 全挂时仍能算日线 MACD。"""
    symbol = f"{market_of(code)}{code}"
    data = None
    for attempt in range(3):
        try:
            resp = _http_get(
                "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData",
                params={"symbol": symbol, "scale": 240, "ma": "no", "datalen": 320},
                headers={"User-Agent": "Mozilla/5.0"},
                timeout=20,
            )
            text = resp.text
            s, e = text.find("(["), text.rfind("])")
            if s >= 0 and e >= 0:
                data = json.loads(text[s + 1:e + 1])
            if data:
                break
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                print(f"[akshare] direct daily sina {code} failed: {type(exc).__name__}")
            time.sleep(1)
    if not data:
        return None
    try:
        df = pd.DataFrame(data).rename(columns={
            "day": "日期", "open": "开盘", "high": "最高",
            "low": "最低", "close": "收盘", "volume": "成交量",
        })
        for col in ("开盘", "最高", "最低", "收盘", "成交量"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        # start_date/end_date 为 YYYYMMDD，按字符串比较过滤即可。
        df["日期"] = df["日期"].astype(str).str.replace("-", "")
        df = df[(df["日期"] >= start_date) & (df["日期"] <= end_date)].copy()
        return df if not df.empty else None
    except Exception as exc:  # noqa: BLE001
        print(f"[akshare] direct daily sina {code} failed: {type(exc).__name__}")
        return None


def _spot_sina_full() -> pd.DataFrame | None:
    """新浪全量快照直连（稳定源）。字段比 akshare 的 spot_sina 封装全：
    现价/涨幅/换手/总市值/流通市值/今开/昨收/最高/最低/市盈率/市净率都有，
    唯独缺量比——由 _patch_ratio_tencent() 对候选批量补齐。"""
    rows: list[dict] = []
    url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "Market_Center.getHQNodeData")
    headers = {"Referer": "https://finance.sina.com.cn", "User-Agent": "Mozilla/5.0"}

    def _fetch_page(page: int) -> list[dict]:
        for attempt in range(3):
            try:
                resp = _http_get(
                    url,
                    params={"page": page, "num": 80, "sort": "changepercent",
                            "asc": 0, "node": "hs_a"},
                    headers=headers, timeout=20,
                )
                got = resp.json()
                return got or []
            except Exception as exc:  # noqa: BLE001
                if attempt == 2:
                    print(f"[akshare] sina full page {page} failed: {type(exc).__name__}")
                time.sleep(1)
        return []

    # 并发翻页（实测 16 线程：串行 ~25s → 并发 ~2s）。map 保持页号顺序，
    # 结果与串行完全一致；空页说明到末尾，后续页自然为空，不影响拼接。
    workers = max(4, min(24, int(os.environ.get("SINA_PAGE_WORKERS", "16"))))
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for got in ex.map(_fetch_page, range(1, 80)):
            if got:
                rows.extend(got)
    if not rows:
        return None
    df = pd.DataFrame(rows)
    rename = {
        "code": "代码", "name": "名称", "trade": "最新价",
        "changepercent": "涨跌幅", "open": "今开", "settlement": "昨收",
        "high": "最高", "low": "最低", "volume": "成交量",
        "amount": "成交额", "per": "市盈率-动态", "pb": "市净率",
        "mktcap": "总市值", "nmc": "流通市值", "turnoverratio": "换手率",
    }
    df = df.rename(columns=rename)
    # 新浪市值单位是万元；转成元，与 akshare spot_em/东财直连口径一致（下游 /1e8 得亿）。
    for col in ("总市值", "流通市值"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce") * 1e4
    for col in ("最新价", "涨跌幅", "换手率", "今开", "昨收", "最高", "最低",
                "成交额", "市盈率-动态", "市净率"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    # 振幅 = (最高-最低)/昨收*100，新浪不直接给。
    if all(c in df.columns for c in ("最高", "最低", "昨收")):
        df["振幅"] = ((df["最高"] - df["最低"]) / df["昨收"] * 100).round(4)
    df["代码"] = df["代码"].astype(str).str.zfill(6)
    print(f"[akshare] sina full spot ok: {len(df)} rows")
    return df


def _patch_ratio_tencent(df: pd.DataFrame) -> pd.DataFrame:
    """用腾讯批量快照给全量数据补量比（新浪源唯一缺的字段）。腾讯 qt.gtimg.cn
    按 `q=sz002959,sh600000,...` 批量返回，字段 [49] 是量比。只对涨幅 1-6
    的候选补，减少请求量；其它票量比留空不影响 prefilter（它们本就会被过滤）。"""
    if df is None or df.empty:
        return df
    out = df.copy()
    out["量比"] = pd.NA
    try:
        pct = pd.to_numeric(out.get("涨跌幅"), errors="coerce")
        candidates = out[(pct >= 0.9) & (pct <= 6.5)].copy()
    except Exception:  # noqa: BLE001
        candidates = out.copy()
    if candidates.empty:
        return out
    ratio_map: dict[str, float] = {}
    syms = [f"{market_of(c)}{c}" for c in candidates["代码"].tolist()]
    batch = 80
    for i in range(0, len(syms), batch):
        chunk = syms[i:i + batch]
        try:
            resp = _http_get(
                "https://qt.gtimg.cn/q=" + ",".join(chunk),
                headers={"User-Agent": "Mozilla/5.0"}, timeout=20,
            )
            text = resp.content.decode("gbk", errors="replace")
            for line in text.split(";"):
                if "=" not in line or '"' not in line:
                    continue
                parts = line.split('"')[1].split("~")
                if len(parts) > 49:
                    code = parts[2]
                    try:
                        ratio_map[code] = float(parts[49])
                    except (ValueError, TypeError):
                        pass
        except Exception as exc:  # noqa: BLE001
            print(f"[akshare] tencent ratio batch {i // batch} failed: {type(exc).__name__}")
    if ratio_map:
        out["量比"] = out["代码"].map(ratio_map)
        print(f"[akshare] tencent ratio patched: {len(ratio_map)} stocks")
    return out


def _is_rate_limit(exc: Exception) -> bool:
    text = f"{type(exc).__name__} {exc}"
    # 新浪源网络抖动常表现为 Connection/Disconnected/Timeout，也应触发退避重试。
    return any(k in text for k in (
        "RateLimit", "限流", "断开", "Disconnected", "Connection", "Timeout", "timeout",
    ))


def retry_on_rate_limit(attempts: int = 3, delays=(5, 15, 30)):
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            last = None
            for i in range(attempts):
                try:
                    return fn(*args, **kwargs)
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    if _is_rate_limit(exc) and i < attempts - 1:
                        time.sleep(delays[min(i, len(delays) - 1)])
                        continue
                    raise
            raise last
        return wrapper
    return decorator


def _cache_file(key: str) -> Path:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in key)
    return CACHE_DIR / f"{safe}.pkl"


def read_cache(key: str, max_age_seconds: int = 900):
    path = _cache_file(key)
    if not path.exists():
        return None
    age = time.time() - path.stat().st_mtime
    if age > max_age_seconds:
        return None
    try:
        with path.open("rb") as fh:
            return pickle.load(fh)
    except Exception:  # noqa: BLE001
        return None


def write_cache(key: str, value) -> None:
    try:
        with _cache_file(key).open("wb") as fh:
            pickle.dump(value, fh)
    except Exception:  # noqa: BLE001
        pass


def _tencent_enrich_candidates(df: pd.DataFrame) -> pd.DataFrame:
    """用腾讯批量快照给妙想候选补齐：今开/振幅/成交额/流通市值/量比。

    妙想返回代码/名称/现价/涨幅/量比/换手/总市值，但 make_base 还需要今开
    （基准价）、振幅、成交额、流通市值。腾讯 qt.gtimg.cn 一次批量查多只，
    字段索引：3现价 4昨收 5今开 33最高 34最低 37成交额(万) 44流通市值(亿)
    45总市值(亿) 49量比。注意 43 是流通股本(亿股)不是市值，别用错。"""
    out = df.copy()
    if out.empty:
        return out
    syms = [f"{market_of(c)}{c}" for c in out["代码"].tolist()]
    data: dict[str, tuple] = {}
    batch = 80
    for i in range(0, len(syms), batch):
        chunk = syms[i:i + batch]
        try:
            resp = _http_get(
                "https://qt.gtimg.cn/q=" + ",".join(chunk),
                headers={"User-Agent": "Mozilla/5.0"}, timeout=20,
            )
            text = resp.content.decode("gbk", errors="replace")
            for line in text.split(";"):
                if "=" not in line or '"' not in line:
                    continue
                f = line.split('"')[1].split("~")
                if len(f) <= 49:
                    continue
                try:
                    code = f[2]
                    prev, openp = float(f[4]), float(f[5])
                    high, low = float(f[33]), float(f[34])
                    amount = float(f[37])       # 万元
                    flow_cap = float(f[44])     # 流通市值(亿)
                    total_cap = float(f[45])    # 总市值(亿)
                    ratio = float(f[49])
                    amp = round((high - low) / prev * 100, 4) if prev else 0.0
                    data[code] = (openp, amp, amount, flow_cap * 1e8, total_cap * 1e8, ratio)
                except (ValueError, TypeError, IndexError):
                    continue
        except Exception as exc:  # noqa: BLE001
            print(f"[akshare] tencent enrich batch {i // batch} failed: {type(exc).__name__}")
    if not data:
        return out
    codes = out["代码"].tolist()
    out["今开"] = [data.get(c, (None,))[0] for c in codes]
    out["振幅"] = [data.get(c, (None, None))[1] for c in codes]

    def _merge_from_tencent(col: str, idx: int):
        """腾讯有值用腾讯，没值保留妙想原始值（单位同为元），避免漏票时变 NaN。"""
        if col not in out.columns:
            out[col] = [data.get(c, (None,) * (idx + 1))[idx] for c in codes]
            return
        merged = []
        for c, old in zip(codes, out[col].tolist()):
            tv = data.get(c)
            if tv and len(tv) > idx and tv[idx] is not None:
                merged.append(tv[idx])
            else:
                merged.append(old)
        out[col] = merged

    _merge_from_tencent("成交额", 2)
    _merge_from_tencent("流通市值", 3)
    _merge_from_tencent("总市值", 4)
    # 妙想的量比为准，腾讯量比兜底（妙想字段缺失时）
    if "量比" not in out.columns:
        out["量比"] = [data.get(c, (None, None, None, None, None))[5] for c in codes]
    print(f"[akshare] tencent enriched {len(data)} mx candidates")
    return out


def _cn_money_to_yuan(v) -> float:
    """把「201.85亿」「11.59亿」「753.76万」等中文金额字符串转成「元」数值。

    妙想选股接口返回的市值/成交额带中文单位，直接 pd.to_numeric 会变 NaN，
    导致 prefilter 误杀候选。这里先解析单位再转元，与下游 make_base /1e8 得亿
    的口径一致。纯数字按「元」原样返回。
    """
    if v is None:
        return float("nan")
    s = str(v).strip().replace(",", "")
    if not s:
        return float("nan")
    mult = 1.0
    if s.endswith("万亿"):
        mult, s = 1e12, s[:-2]
    elif s.endswith("亿"):
        mult, s = 1e8, s[:-1]
    elif s.endswith("万"):
        mult, s = 1e4, s[:-1]
    try:
        return float(s) * mult
    except ValueError:
        return float("nan")


def fetch_spot_mx() -> pd.DataFrame | None:
    """妙想 API 主源：一次请求拿粗筛候选，腾讯批量补齐缺失字段。

    失败（无 key / 401 / 网络）返回 None，由 fetch_spot 回退到新浪全量源。
    """
    try:
        from core.mx_client import fetch_candidates
        rows = fetch_candidates()
    except Exception as exc:  # noqa: BLE001
        print(f"[akshare] mx spot unavailable: {type(exc).__name__}: {exc}")
        return None
    if not rows:
        print("[akshare] mx spot returned 0 candidates")
        return None
    df = pd.DataFrame(rows)
    # 普通数值字段（无单位）
    for col in ("最新价", "涨跌幅", "量比", "换手率"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    # 带中文单位的金额字段：先解析单位成「元」，不要直接 to_numeric（会变 NaN）
    for col in ("总市值", "流通市值", "成交额"):
        if col in df.columns:
            df[col] = df[col].map(_cn_money_to_yuan)
    df = _tencent_enrich_candidates(df)
    print(f"[akshare] mx spot ok: {len(df)} candidates")
    return df


@retry_on_rate_limit()
def _merge_em_extras(df: pd.DataFrame) -> pd.DataFrame:
    """把东财直连的**补充字段**合并进新浪主源快照。

    新浪快照缺 4 个表头字段（长期恒「—」）：
        涨速(f22) / 主力净流入-净额(f62) / 主力净占比(f184) / 所属行业(f100)
    东财 82.push2 子域直连一次能拿全市场这些字段（约 4 秒）。

    设计取舍：**新浪仍是主干**（稳定），东财只做"字段增强"——
    直连失败就静默跳过，不影响主流程；成功则把这 4 个字段按代码合进去。
    """
    if df is None or df.empty or "代码" not in df.columns:
        return df
    # 已缓存的东财补充字段（TTL 5 分钟），避免每刻重复直连
    extra = read_cache("spot_em_extra", SPOT_CACHE_TTL)
    if extra is None:
        try:
            em = _spot_em_direct()
        except Exception:  # noqa: BLE001
            em = None
        if em is None or em.empty:
            write_cache("spot_em_extra", {})
            return df
        extra = {}
        for _, row in em.iterrows():
            code = str(row.get("代码", "")).strip().zfill(6)
            if not code or code == "000000":
                continue
            extra[code] = {
                "涨速": row.get("涨速"),
                "主力净流入-净额": row.get("主力净流入-净额"),
                "主力净占比": row.get("主力净占比"),
                "所属行业": row.get("所属行业"),
            }
        write_cache("spot_em_extra", extra)
        print(f"[akshare] merged eastmoney extra fields: {len(extra)} codes")
    if not extra:
        return df

    out = df.copy()
    codes = out["代码"].astype(str).str.strip().str.zfill(6)
    for col in ("涨速", "主力净流入-净额", "主力净占比", "所属行业"):
        if col not in out.columns:
            out[col] = None
        fill = codes.map(lambda c: (extra.get(c) or {}).get(col))
        out[col] = out[col].where(out[col].notna(), fill)
    return out


def fetch_spot() -> pd.DataFrame:
    cached = read_cache("spot_em", SPOT_CACHE_TTL)
    if cached is not None:
        return cached.copy()

    # 主源默认：新浪免费全量快照（0 积分，并发翻页实测 ~2s，字段最全，
    # 量比由腾讯批量补齐）——见下方 _spot_sina_full 分支。
    # 妙想 API 降为可选：需显式 MX_ENABLED=1 才启用，会按调用扣积分；默认关闭，
    # 彻底不扣积分。妙想命中时不写 spot_em 缓存（它是"当前刻"实时快照，
    # 写缓存会让同进程后续刻复用第一刻价格）。
    if os.environ.get("MX_ENABLED", "0") == "1":
        mx = fetch_spot_mx()
        if mx is not None and not mx.empty:
            return mx

    cached = read_cache("spot_em", SPOT_CACHE_TTL)
    if cached is not None:
        return cached.copy()

    # 主源：新浪全量快照（稳定，字段全；量比由腾讯对候选批量补齐）。
    # 东财 push2 在实网/Actions 频繁 502，不能再作为唯一来源——之前 akshare
    # spot_em(502) → 东财直连(502) → 新浪封装(缺字段) → _degraded → 整刻跳过，
    # 造成"Actions 天天 success 却零产出"。
    df = _spot_sina_full()
    if df is not None and not df.empty:
        df = _patch_ratio_tencent(df)
        # 量比全缺失说明腾讯也挂了，此时 prefilter 会清空候选，明确跳过本刻。
        if "量比" in df.columns and df["量比"].notna().sum() == 0:
            print("[akshare] tencent ratio unavailable, mark degraded")
            df = df.assign(_degraded=True)
        df = _merge_em_extras(df)
        write_cache("spot_em", df)
        return df

    # 兜底 1：东财可用子域直连（全字段，含量比/涨速/主力净流入/行业）。
    df = _spot_em_direct()
    if df is not None and not df.empty:
        write_cache("spot_em", df)
        return df

    # 最后兜底：新浪封装（缺量比/换手/市值）——打标记让上层跳过，避免误判无信号。
    if SPOT_SINA is not None:
        print("[akshare] fallback to Sina spot (missing ratio/turnover/market-cap fields)")
        df = SPOT_SINA()
        if df is not None and not df.empty:
            codes = df["代码"].astype(str).str.extract(r"(\d{6})")[0]
            df = df.assign(代码=codes, _degraded=True)
            return df
    raise RuntimeError("no usable spot source")


def normalize_spot(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if "代码" not in out.columns and SPOT_SINA is not None:
        sina = SPOT_SINA()
        codes = sina["代码"].astype(str).str.extract(r"(\d{6})")[0]
        sina = sina.assign(代码=codes)
        out = sina
    if "代码" in out.columns:
        out["代码"] = out["代码"].astype(str).str.extract(r"(\d{6})")[0].str.zfill(6)
    return out


# 腾讯 stock_zh_a_hist_tx 返回英文列名(date/open/close/...)，东财/新浪返回中文列名。
# 下游 enrich/limit_up_count 硬编码中文"日期/收盘"，若不统一，腾讯路径会在
# sort_values("日期") 处抛 KeyError:'日期'，导致每只票 enrich 失败、整刻 0 命中。
_DAILY_COL_MAP = {
    "date": "日期", "open": "开盘", "high": "最高", "low": "最低",
    "close": "收盘", "volume": "成交量", "amount": "成交额",
    "turnover": "换手率",
}


def _normalize_daily_columns(df: pd.DataFrame | None) -> pd.DataFrame | None:
    """把任意来源的日线统一为中文列名，保证含"日期""收盘"，供下游按名取列。"""
    if df is None or df.empty:
        return df
    out = df.rename(columns=_DAILY_COL_MAP).copy()
    if "日期" not in out.columns:
        return None
    out["日期"] = pd.to_datetime(out["日期"], errors="coerce").dt.strftime("%Y%m%d")
    out = out.dropna(subset=["日期"])
    return out if not out.empty else None


@retry_on_rate_limit()
def fetch_daily(code: str, start_date: str, end_date: str) -> pd.DataFrame | None:
    key = f"daily_{code}_{start_date}_{end_date}"
    cached = read_cache(key, 3600)
    if cached is not None:
        return cached.copy()
    # 日线不再先试东财 EM：其底层 push2his 在实网/Actions 常 502，慢失败一次要
    # 卡数秒，101 只票累加是主要耗时来源。直接用腾讯（快且稳，注意它是英文列名，
    # 由 _normalize_daily_columns 统一归一），腾讯挂了再走新浪直连兜底。
    if HIST_DAILY_TX is not None:
        try:
            df = HIST_DAILY_TX(symbol=f"{market_of(code)}{code}", start_date=start_date, end_date=end_date, adjust="qfq")
            df = _normalize_daily_columns(df)
            if df is not None and not df.empty:
                write_cache(key, df)
                return df
        except Exception:  # noqa: BLE001
            pass
    # 东财 push2his(502)/腾讯 qfq(501) 全挂时的最后兜底：新浪日线直连。
    # 没有它 macd_daily 恒为 None，A/B/C 条件里"日线MACD>0"永远不成立。
    df = _daily_sina_direct(code, start_date, end_date)
    if df is not None and not df.empty:
        write_cache(key, df)
        return df
    return None


# 分钟线（腾讯/新浪）统一返回英文小写列名；映射成 run_scan.enrich 能识别的中文列名。
_MIN_COLS = {
    "day": "时间",
    "open": "开盘",
    "high": "最高",
    "low": "最低",
    "close": "收盘",
    "volume": "成交量",
    "amount": "成交额",
}


def _normalize_min(df: pd.DataFrame, end: str) -> pd.DataFrame | None:
    """把分钟线规整为下游统一口径：中文列名 + 补涨跌幅 + 按当前刻截断。
    腾讯与新浪的英文列名一致，共用此归一化；end 为 'YYYY-MM-DD HH:MM:SS'。"""
    out = df.rename(
        columns={k: v for k, v in _MIN_COLS.items() if k in df.columns}
    ).copy()
    if "收盘" not in out.columns:
        return None
    # 数据源不强制返回涨跌幅列；用相邻收盘价变化率补上，供 5/15 分钟涨跌幅字段使用。
    close = pd.to_numeric(out["收盘"], errors="coerce")
    out["涨跌幅"] = (close.pct_change() * 100).round(4)
    # 只保留到当前刻为止的数据，避免 DRY_RUN 回放历史时刻时用到未来 K 线。
    if "时间" in out.columns:
        times = pd.to_datetime(out["时间"], errors="coerce")
        try:
            out = out[times <= pd.to_datetime(end)].copy()
        except Exception:  # noqa: BLE001
            pass
    return out


# 腾讯分钟线（web.ifzq.gtimg.cn 会 301 跳到无法解析的 web3 子域，必须用裸域
# ifzq.gtimg.cn）。mkline 一次返回 320 根跨日分钟线，天然够 macd() 的 30 根门槛。
# 关键：腾讯字段顺序是 [时间, 开, 收, 高, 低, 量, {}, 涨幅] —— 与新浪的
# [时间, 开, 高, 低, 收, 量] 不同！收=idx2、高=idx3、低=idx4；映射错会让
# MACD/收盘价全错。已用 320 根与新新浪同刻收盘价逐根交叉比对（完全一致）验证。
_MKLINE_HOST = "https://ifzq.gtimg.cn/appstock/app/kline/mkline"


def _min_tencent_direct(code: str, period: str) -> pd.DataFrame | None:
    """腾讯 mkline 分钟线直连，返回英文列 day/open/high/low/close/volume，
    供 _normalize_min 统一归一化（复用按当前刻截断 + 补涨跌幅逻辑）。"""
    symbol = f"{market_of(code)}{code}"
    p = "m" + str(period)  # 5 -> m5, 15 -> m15
    data = None
    for attempt in range(3):
        try:
            resp = _http_get(
                _MKLINE_HOST,
                params={"param": f"{symbol},{p},,320"},
                timeout=12,
                allow_redirects=False,  # 裸域直接 200；跟随重定向反而跳到坏掉的 web3
            )
            if resp.status_code != 200:
                raise RuntimeError(f"mkline HTTP {resp.status_code}")
            payload = resp.json()
            if payload.get("code") != 0:
                raise RuntimeError(f"mkline code={payload.get('code')}")
            node = payload.get("data", {}).get(symbol, {}) or {}
            data = node.get(p) or []
            if data:
                break
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                print(f"[akshare] tencent min {code}/{period} failed: {type(exc).__name__}")
            time.sleep(1)
    if not data:
        return None
    try:
        rows = []
        for a in data:
            # a = [时间, 开, 收, 高, 低, 量, {}, 涨幅]
            day = pd.to_datetime(str(a[0]), format="%Y%m%d%H%M")
            rows.append({
                "day": day,
                "open": float(a[1]), "close": float(a[2]),
                "high": float(a[3]), "low": float(a[4]),
                "volume": float(a[5]) if len(a) > 5 else 0.0,
            })
        df = pd.DataFrame(rows)
        return df if not df.empty else None
    except Exception as exc:  # noqa: BLE001
        print(f"[akshare] tencent min parse {code}/{period} failed: {type(exc).__name__}")
        return None


def _min_sina_direct(code: str, period: str) -> pd.DataFrame | None:
    """新浪分钟线直连（不再依赖 akshare 的 stock_zh_a_minute）。

    akshare 1.20.x 已移除 stock_zh_a_minute，旧代码里 HIST_MIN_SINA=None 会让
    fetch_min 静默返回 None → 15 分钟 MACD 恒空 → A/B/C 全部落空 → CSV 永远零命中。
    这里直接用与日线同源的 getKLineData 接口，scale 传 5/15，datalen 跨多日，
    一次返回数百根，天然够 macd() 的 30 根门槛。
    """
    symbol = f"{market_of(code)}{code}"
    data = None
    for attempt in range(3):
        try:
            resp = _http_get(
                "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData",
                params={"symbol": symbol, "scale": str(period), "ma": "no", "datalen": 320},
                timeout=20,
            )
            text = resp.text
            s, e = text.find("(["), text.rfind("])")
            if s >= 0 and e >= 0:
                data = json.loads(text[s + 1:e + 1])
            if data:
                break
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                print(f"[akshare] direct min sina {code}/{period} failed: {type(exc).__name__}")
            time.sleep(1)
    if not data:
        return None
    try:
        df = pd.DataFrame(data)
        for col in ("open", "high", "low", "close", "volume"):
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")
        return df if not df.empty else None
    except Exception:  # noqa: BLE001
        return None


@retry_on_rate_limit()
def fetch_min(code: str, period: str, start: str, end: str) -> pd.DataFrame | None:
    """分钟线主源走腾讯 mkline（裸域），新浪直连兜底，akshare 封装再兜底。

    腾讯 mkline 一次返回 320 根跨日分钟线、裸域常年稳定、JSON 干净，比新浪
    getKLineData 更快更稳（新浪偶发返回畸形 JSON）。两者字段顺序不同，已在
    _min_tencent_direct 里各自映射正确，共用 _normalize_min 归一化。
    start 参数仅为兼容旧调用签名而保留——用 end 截断到当前刻即可。
    """
    # key 必须包含 end（当前刻），否则各刻之间会复用同一份缓存，拿到的始终是
    # 第一刻的陈旧快照，导致每刻的 5/15 分钟 MACD 与收盘价完全相同。
    key = f"min_{period}_{code}_{end}"
    cached = read_cache(key, MIN_CACHE_TTL)
    if cached is not None:
        return cached.copy()

    # 主源：腾讯 mkline（裸域 ifzq.gtimg.cn，320 根，快且稳）。
    df = _min_tencent_direct(code, period)
    if df is not None and not df.empty:
        out = _normalize_min(df, end)
        if out is not None and not out.empty:
            write_cache(key, out)
            return out

    # 兜底 1：新浪直连 getKLineData（腾讯挂了或畸形时）。
    df = _min_sina_direct(code, period)
    if df is not None and not df.empty:
        out = _normalize_min(df, end)
        if out is not None and not out.empty:
            write_cache(key, out)
            return out

    # 兜底 2：东财 push2 系（stock_zh_a_hist_min_em）已移除——实测限流，
    # 且单日 15 分钟线只有 16 根、不够 macd() 的 30 根门槛。主力是腾讯 mkline，
    # 兜底是新浪直连，eltdx 批量在 scan 层优先。
    return None


@retry_on_rate_limit()
def fetch_cyq(code: str) -> pd.DataFrame | None:
    """筹码分布（**只读缓存**）。

    东财 `stock_cyq_em` 走 push2，实测长期限流且会触发段错误，已彻底移除。
    现在只复用本地缓存（key=cyq_<code>，TTL 1 小时）；
    缓存没有时由 core/chip_estimate.py 用日线成交量加权成本分布本地估算。
    """
    key = f"cyq_{code}"
    cached = read_cache(key, 3600)
    if cached is not None:
        return cached.copy()
    return None


@retry_on_rate_limit()
def fetch_fund_flow(code: str) -> pd.DataFrame | None:
    """逐只资金流（**只读缓存**，东财直连已移除）。

    东财 `stock_fund_flow_individual_hist_em` 走 push2his，实测长期限流，
    且原代码传 `symbol=`（正确形参是 `stock=`）抛 TypeError 被吞 →
    「主力净流入」恒为「—」→ B 条件永远 0 命中。该接口已彻底移除。

    现在资金流主路径是 **同花顺全市场批量**（core/fund_flow_batch.py，
    一次拿 5220 只，约 9 秒），本函数仅复用本地缓存兜底。
    """
    key = f"fund_{code}"
    cached = read_cache(key, 3600)
    if cached is not None:
        return cached.copy()
    return None


def fetch_financial(code: str) -> pd.DataFrame | None:
    key = f"fin_{code}"
    cached = read_cache(key, 86400)
    if cached is not None:
        return cached.copy()
    if FIN_ABSTRACT is None:
        return None
    try:
        df = FIN_ABSTRACT(symbol=code)
        if df is not None and not df.empty:
            write_cache(key, df)
            return df
    except Exception:  # noqa: BLE001
        pass
    return None


def latest_report_value(df: pd.DataFrame | None, indicator: str) -> float | None:
    if df is None or df.empty or "指标" not in df.columns:
        return None
    row = df[df["指标"].astype(str) == indicator]
    if row.empty:
        return None
    date_cols = [c for c in df.columns if str(c).isdigit() and len(str(c)) == 8]
    if not date_cols:
        return None
    latest = max(date_cols)
    value = pd.to_numeric(row.iloc[0].get(latest), errors="coerce")
    return None if pd.isna(value) else float(value)
