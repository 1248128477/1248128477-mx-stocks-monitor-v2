"""akshare compatibility layer with retry, cache and source fallback."""

from __future__ import annotations

import pickle
import time
from datetime import datetime
from functools import wraps
from pathlib import Path

import akshare as ak
import pandas as pd

from config.settings import CACHE_DIR, CST, MIN_CACHE_TTL


def _first_callable(*names):
    for name in names:
        fn = getattr(ak, name, None)
        if callable(fn):
            return fn
    return None


SPOT_EM = _first_callable("stock_zh_a_spot_em")
SPOT_SINA = _first_callable("stock_zh_a_spot_sina", "stock_zh_a_spot")
HIST_DAILY_EM = _first_callable("stock_zh_a_hist_em", "stock_zh_a_hist")
HIST_DAILY_TX = _first_callable("stock_zh_a_hist_tx")
# 分钟线统一走新浪：东财 push2（stock_zh_a_hist_min_em）在实网与沙箱均被限流，
# 且单日 15 分钟线只有 16 根、不够 macd() 的 30 根门槛。新浪 stock_zh_a_minute
# 一次返回数百根跨日分钟线，天然够算 5/15 分钟 MACD；最后一根为当前进行中的
# K 线，收盘价随行情实时变动，正好满足"50 刻动态刷新"的语义。
HIST_MIN_SINA = _first_callable("stock_zh_a_minute")
CYQ = _first_callable("stock_cyq_em")
FUND_FLOW = _first_callable("stock_fund_flow_individual_hist_em", "stock_individual_fund_flow")
FIN_ABSTRACT = _first_callable("stock_financial_abstract")


def market_of(code: str) -> str:
    code = str(code).zfill(6)
    if code.startswith(("5", "6", "9")):
        return "sh"
    return "sz"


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


@retry_on_rate_limit()
def fetch_spot() -> pd.DataFrame:
    cached = read_cache("spot_em", 600)
    if cached is not None:
        return cached.copy()
    if SPOT_EM is not None:
        try:
            df = SPOT_EM()
            if df is not None and not df.empty:
                write_cache("spot_em", df)
                return df
        except Exception as exc:  # noqa: BLE001
            print(f"[akshare] spot_em unavailable: {type(exc).__name__}")
    if SPOT_SINA is not None:
        print("[akshare] fallback to Sina spot (missing ratio/turnover/market-cap fields)")
        df = SPOT_SINA()
        if df is not None and not df.empty:
            codes = df["代码"].astype(str).str.extract(r"(\d{6})")[0]
            df = df.assign(代码=codes)
            # 新浪源没有量比/换手率/市值/振幅。若直接放行，run_scan 的 prefilter 会因为
            # 这些字段全为空而把候选全部过滤掉，表面"无信号"实为"数据缺失"。这里显式
            # 打上标记，让上层识别并跳过本刻，避免把数据故障误判成选股结果。
            df = df.assign(_degraded=True)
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


@retry_on_rate_limit()
def fetch_daily(code: str, start_date: str, end_date: str) -> pd.DataFrame | None:
    key = f"daily_{code}_{start_date}_{end_date}"
    cached = read_cache(key, 3600)
    if cached is not None:
        return cached.copy()
    if HIST_DAILY_EM is not None:
        try:
            df = HIST_DAILY_EM(symbol=code, period="daily", start_date=start_date, end_date=end_date, adjust="qfq")
            if df is not None and not df.empty:
                write_cache(key, df)
                return df
        except Exception:  # noqa: BLE001
            pass
    if HIST_DAILY_TX is not None:
        try:
            df = HIST_DAILY_TX(symbol=f"{market_of(code)}{code}", start_date=start_date, end_date=end_date, adjust="qfq")
            if df is not None and not df.empty:
                write_cache(key, df)
                return df
        except Exception:  # noqa: BLE001
            pass
    return None


# 新浪分钟线返回英文小写列名；映射成 run_scan.enrich 能识别的中文列名。
_SINA_MIN_COLS = {
    "day": "时间",
    "open": "开盘",
    "high": "最高",
    "low": "最低",
    "close": "收盘",
    "volume": "成交量",
    "amount": "成交额",
}


def _normalize_min_sina(df: pd.DataFrame, end: str) -> pd.DataFrame | None:
    """把新浪分钟线规整为下游统一口径：中文列名 + 补涨跌幅 + 按当前刻截断。"""
    out = df.rename(
        columns={k: v for k, v in _SINA_MIN_COLS.items() if k in df.columns}
    ).copy()
    if "收盘" not in out.columns:
        return None
    # 新浪不返回涨跌幅列；用相邻收盘价变化率补上，供 5/15 分钟涨跌幅字段使用。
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


@retry_on_rate_limit()
def fetch_min(code: str, period: str, start: str, end: str) -> pd.DataFrame | None:
    """用新浪分钟线取代东财 push2。

    start 参数仅为兼容旧调用签名而保留——新浪 stock_zh_a_minute 返回最近数百根
    分钟线（跨多日），无需指定起始日；用 end 截断到当前刻即可。
    """
    # key 必须包含 end（当前刻），否则 50 刻之间会复用同一份缓存，拿到的始终是
    # 第一刻的陈旧快照，导致每刻的 5/15 分钟 MACD 与收盘价完全相同。
    key = f"min_sina_{period}_{code}_{end}"
    cached = read_cache(key, MIN_CACHE_TTL)
    if cached is not None:
        return cached.copy()
    if HIST_MIN_SINA is None:
        return None
    try:
        df = HIST_MIN_SINA(symbol=f"{market_of(code)}{code}", period=period, adjust="")
        if df is None or df.empty:
            return None
        out = _normalize_min_sina(df, end)
        if out is not None and not out.empty:
            write_cache(key, out)
            return out
    except Exception as exc:  # noqa: BLE001
        print(f"[akshare] sina min failed {code}/{period}: {type(exc).__name__}")
    return None


@retry_on_rate_limit()
def fetch_cyq(code: str) -> pd.DataFrame | None:
    key = f"cyq_{code}"
    cached = read_cache(key, 3600)
    if cached is not None:
        return cached.copy()
    if CYQ is None:
        return None
    try:
        df = CYQ(symbol=code, adjust="")
        if df is not None and not df.empty:
            write_cache(key, df)
            return df
    except Exception:  # noqa: BLE001
        pass
    return None


@retry_on_rate_limit()
def fetch_fund_flow(code: str) -> pd.DataFrame | None:
    key = f"fund_{code}"
    cached = read_cache(key, 3600)
    if cached is not None:
        return cached.copy()
    if FUND_FLOW is None:
        return None
    try:
        df = FUND_FLOW(symbol=code, market=market_of(code))
        if df is not None and not df.empty:
            write_cache(key, df)
            return df
    except Exception:  # noqa: BLE001
        try:
            df = FUND_FLOW(symbol=code)
            if df is not None and not df.empty:
                write_cache(key, df)
                return df
        except Exception:  # noqa: BLE001
            pass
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
