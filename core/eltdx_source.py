"""eltdx 批量 K 线源 —— 一次性拉全市场日线/分钟线，替代逐只 HTTP 请求。

设计目标（对齐 NiuCap 的 sources/eltdx_source.py，但精简到 monitor 需要的三类 K 线）：
  - 批量：一次请求拉 N 只票，绕开腾讯 400ms/只 的硬节流。
  - 兼容：输出 DataFrame 的列与 akshare_client 的 normalize 结果一致
    （日线：日期/开盘/收盘/最高/最低/成交量/成交额/涨跌幅；分钟线：时间/收盘/涨跌幅），
    这样 run_scan.enrich() 几乎不用改就能消费。
  - 可降级：仅 import eltdx 于本文件；未安装/连不上时抛 EltdxUnavailable，
    调用方回落到原来的 fetch_daily / fetch_min。

⚠️ 许可证：eltdx 走通达信 7709 非公开协议，ELTDX Research-Only License
    仅允许个人学习/研究/非商业用途。个人自用 + 推飞书在允许范围内；
    禁止商业服务/数据转售/自动交易。对外收费服务请勿启用。

接口：
    available() -> bool
    enabled()   -> bool    # 环境变量 ELTDX_ENABLED=1 才启用
    fetch_bars_batch(codes, period, count, adjust=None, end=None) -> dict[str, DataFrame]
    fetch_daily_batch(codes, count=250, end=None) -> dict[str, DataFrame]
    fetch_min_batch(codes, period, count=400, end=None) -> dict[str, DataFrame]
    close()

codes 接受 6 位数字代码（如 "600519"），内部自动加 sh/sz/bj 前缀。
"""

from __future__ import annotations

import os
import socket
import threading
from typing import Dict, Iterable, List, Optional, Sequence

import pandas as pd

try:
    import eltdx  # type: ignore
    _IMPORT_ERR = ""
except Exception as e:  # pragma: no cover
    eltdx = None  # type: ignore
    _IMPORT_ERR = f"{type(e).__name__}: {e}"

# ---------------- 配置（全部可用环境变量覆盖，便于在 Actions 里调参） ----------------

def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except (TypeError, ValueError):
        return default

SERVER_COUNT = _env_int("ELTDX_SERVERS", 4)
CONN_PER_SERVER = _env_int("ELTDX_CONNS", 6)
BATCH_SIZE = _env_int("ELTDX_BATCH", 200)
DAY_COUNT = _env_int("ELTDX_DAY_COUNT", 250)      # 日线根数（MACD/MA5/涨停次数够用）
MIN_COUNT = _env_int("ELTDX_MIN_COUNT", 400)     # 分钟线根数（MACD(12,26,9) 需 >=30）
DAY_ADJUST = os.environ.get("ELTDX_DAY_ADJUST", "qfq")   # 日线必须显式 qfq，否则除权偏差
MIN_ADJUST = os.environ.get("ELTDX_MIN_ADJUST", "none")  # 分钟线看真实价，不复权
DROP_SUSPENDED = os.environ.get("ELTDX_KEEP_SUSPENDED", "0") not in ("1", "true", "True")

PAGE_MAX = 800  # eltdx 服务端单次请求硬上限

# 连接超时（秒）：境外 runner 连国内服务器可能长时间挂起，必须设硬上限，
# 否则 2 分钟一刻的扫描会被连接卡死。连接失败后在本次进程内熔断，不再重试。
CONNECT_TIMEOUT = float(os.environ.get("ELTDX_CONNECT_TIMEOUT", "15"))


class EltdxUnavailable(RuntimeError):
    """eltdx 不可用（未安装 / 连接失败 / 取数失败）。调用方据此降级。"""


def available() -> bool:
    """eltdx 是否已安装。注意不代表能连上服务器，连接问题在调用时暴露。"""
    return eltdx is not None


def enabled() -> bool:
    """是否启用 eltdx 批量源。默认关闭，须显式 ELTDX_ENABLED=1。"""
    return os.environ.get("ELTDX_ENABLED", "").strip().lower() in {"1", "true", "yes"}


def version() -> str:
    if eltdx is None:
        return "-"
    return str(getattr(eltdx, "__version__", "?"))


# ---------------- 连接管理（惰性 + 复用 + 线程安全） ----------------

_client = None
_client_lock = threading.Lock()
_circuit_open = False  # 熔断标志：连不上时本次进程内不再重试
_circuit_reason = ""


def circuit_open() -> bool:
    """本次进程内是否已因连接失败而熔断。"""
    return _circuit_open


def _get_client():
    global _client, _circuit_open, _circuit_reason
    if eltdx is None:
        raise EltdxUnavailable(f"eltdx 未安装：{_IMPORT_ERR}")
    if _circuit_open:
        raise EltdxUnavailable(f"eltdx 已熔断（本次不再重试）：{_circuit_reason}")
    if _client is not None:
        return _client
    with _client_lock:
        if _client is not None:
            return _client
        if _circuit_open:
            raise EltdxUnavailable(f"eltdx 已熔断（本次不再重试）：{_circuit_reason}")
        # 用 socket 默认超时兜底：eltdx 的 connect() 未暴露 timeout 参数，
        # 境外连国内可能 TCP 握手长期挂起。设全局默认超时后 connect 会抛超时异常。
        old_timeout = socket.getdefaulttimeout()
        socket.setdefaulttimeout(CONNECT_TIMEOUT)
        try:
            c = eltdx.TdxClient.from_hosts(
                server_count=SERVER_COUNT, connections_per_server=CONN_PER_SERVER
            )
            c.connect()
        except Exception as e:  # noqa: BLE001
            _circuit_open = True
            _circuit_reason = f"{type(e).__name__}: {e}"
            raise EltdxUnavailable(
                f"eltdx 连接失败（{CONNECT_TIMEOUT}s 超时/异常，已熔断）：{_circuit_reason}"
            ) from e
        finally:
            socket.setdefaulttimeout(old_timeout)
        _client = c
        return _client


def close() -> None:
    global _client
    with _client_lock:
        if _client is not None:
            try:
                _client.close()
            except Exception:  # noqa: BLE001
                pass
            _client = None


# ---------------- 代码与行格式转换 ----------------

def _prefix(code: str) -> str:
    """6 位代码 → 带交易所前缀（sh/sz/bj）。"""
    c = "".join(ch for ch in str(code) if ch.isdigit()).zfill(6)
    if c.startswith(("5", "6", "9")):
        return "sh" + c
    if c.startswith(("4", "8")):
        return "bj" + c
    return "sz" + c


def _is_suspended(o, c, h, l, v) -> bool:
    """停牌占位行：volume==0 且 OHLC 四价全等。"""
    if v is None or v > 0:
        return False
    if None in (o, c, h, l):
        return False
    return o == c == h == l


def _num(value):
    if value is None:
        return None
    try:
        f = float(value)
        return None if f != f else f
    except (TypeError, ValueError):
        return None


def _bars_to_frame(bars, period: str, end: Optional[str]) -> Optional[pd.DataFrame]:
    """把 eltdx KlineBar 列表转成下游兼容的 DataFrame。"""
    rows = []
    intraday = period != "day"
    for b in bars or []:
        t = getattr(b, "time", None)
        if t is None:
            continue
        try:
            date_str = t.strftime("%Y-%m-%d %H:%M") if intraday else t.strftime("%Y-%m-%d")
        except Exception:  # noqa: BLE001
            date_str = str(t)[:16] if intraday else str(t)[:10]
        o, c, h, l = _num(getattr(b, "open", None)), _num(getattr(b, "close", None)), \
            _num(getattr(b, "high", None)), _num(getattr(b, "low", None))
        v, amt = _num(getattr(b, "volume_lots", None)), _num(getattr(b, "amount", None))
        if DROP_SUSPENDED and _is_suspended(o, c, h, l, v):
            continue
        rows.append({
            "时间" if intraday else "日期": date_str,
            "开盘": o, "收盘": c, "最高": h, "最低": l,
            "成交量": v, "成交额": amt,
        })
    if not rows:
        return None
    df = pd.DataFrame(rows)
    close = pd.to_numeric(df["收盘"], errors="coerce")
    df["涨跌幅"] = (close.pct_change() * 100).round(4)
    # 回放历史刻时截断到 end，避免用到未来 K 线（与 akshare_client._normalize_min 一致）
    if end:
        key = "时间" if intraday else "日期"
        try:
            df = df[pd.to_datetime(df[key], errors="coerce") <= pd.to_datetime(end)].copy()
        except Exception:  # noqa: BLE001
            pass
    return df if not df.empty else None


# ---------------- 批量取数核心 ----------------

def fetch_bars_batch(
    codes: Sequence[str], period: str = "day", count: int = 250,
    adjust: Optional[str] = None, end: Optional[str] = None,
) -> Dict[str, pd.DataFrame]:
    """一次批量拉多只票的 K 线。

    period: 'day' / '5m' / '15m' / '30m' / '60m'（数字在前 m 在后）
    adjust: 日线默认 qfq，分钟线默认 none
    end:    可选，'YYYY-MM-DD HH:MM'，分钟线按当前刻截断
    返回 {原始6位代码: DataFrame}；取不到的代码不出现在结果里。
    """
    codes = [str(c).zfill(6) for c in (codes or []) if c]
    if not codes:
        return {}
    intraday = period != "day"
    if adjust is None:
        adjust = MIN_ADJUST if intraday else DAY_ADJUST
    count = min(int(count), PAGE_MAX)

    client = _get_client()
    # 6位代码 ↔ 带前缀代码 双向映射
    prefixed = [_prefix(c) for c in codes]
    code_by_prefixed = dict(zip(prefixed, codes))

    try:
        series_map = client.bars.get(
            prefixed, period=period, start=0, count=count,
            adjust=adjust, batch_size=BATCH_SIZE,
        )
    except Exception as e:  # noqa: BLE001
        raise EltdxUnavailable(f"eltdx 取数失败（{period}）：{type(e).__name__}: {e}") from e

    out: Dict[str, pd.DataFrame] = {}
    for pcode, series in (series_map or {}).items():
        raw = code_by_prefixed.get(pcode)
        if raw is None:
            # eltdx 可能返回去掉前缀或不同大小写的 key，兜底再匹配一次
            digits = "".join(ch for ch in pcode if ch.isdigit()).zfill(6)
            raw = digits if digits in codes else None
        if raw is None:
            continue
        bars = getattr(series, "bars", None)
        frame = _bars_to_frame(bars, period, end)
        if frame is not None:
            out[raw] = frame
    return out


def fetch_daily_batch(codes: Sequence[str], count: Optional[int] = None,
                      end: Optional[str] = None) -> Dict[str, pd.DataFrame]:
    return fetch_bars_batch(codes, "day", count or DAY_COUNT, DAY_ADJUST, end)


def fetch_min_batch(codes: Sequence[str], period: str, count: Optional[int] = None,
                    end: Optional[str] = None) -> Dict[str, pd.DataFrame]:
    return fetch_bars_batch(codes, period, count or MIN_COUNT, MIN_ADJUST, end)
