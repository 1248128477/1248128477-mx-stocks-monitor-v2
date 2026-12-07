"""akshare compatibility layer with retry, cache and source fallback."""

from __future__ import annotations

import pickle
import time
from datetime import datetime
from functools import wraps
from pathlib import Path

import akshare as ak
import pandas as pd

from config.settings import CACHE_DIR, CST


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
HIST_MIN_EM = _first_callable("stock_zh_a_hist_min_em")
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
    return "RateLimit" in text or "限流" in text or "断开" in text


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


@retry_on_rate_limit()
def fetch_min(code: str, period: str, start: str, end: str) -> pd.DataFrame | None:
    key = f"min_{period}_{code}_{start}"
    cached = read_cache(key, 900)
    if cached is not None:
        return cached.copy()
    if HIST_MIN_EM is None:
        return None
    try:
        df = HIST_MIN_EM(symbol=code, period=period, start_date=start, end_date=end, adjust="")
        if df is not None and not df.empty:
            write_cache(key, df)
            return df
    except Exception:  # noqa: BLE001
        pass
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
