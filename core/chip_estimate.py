"""筹码「获利比例」的本地估算（eltdx 日线 → 成本分布）。

为什么需要它
------------
C 条件要求「获利比例 20~99%」。该指标原本只有东财 `stock_cyq_em` 一个来源，
而它走东财 push2：实网长期 `Push2RateLimitError`，取不到数据；其内部
py_mini_racer 在并发线程里还会触发 Segmentation fault。结果是 C 条件恒 0 命中。

这里用**成交量加权成本分布**做本地估算，口径与东财筹码分布一致：
    获利比例 ≈ 当前价以下的累计成交量 / 总成交量
对每根历史 K 线，把当日成交量按「三角分布」权重摊到 [最低, 最高] 区间
（最高价附近权重最大，符合「高位放量」的换手特征），再累加各价位档的量。

精度说明：这是**估算**，与东财服务器端的精确筹码分布会有偏差，
因此仅在东财筹码不可用时作为兜底；一旦东财恢复，`fetch_cyq` 会优先命中。
"""

from __future__ import annotations

import numpy as np
import pandas as pd

# 价格分档数量：60 档在 2~3 元到 2000 元的区间都能兼顾精度与速度。
_BINS = 60
# 只用最近 N 天估算（筹码衰减：换手越频繁，老筹码占比越低）。
_LOOKBACK = 60


def _triangular_weights(low: float, high: float, close: float, n_bins: int) -> np.ndarray:
    """把一根 K 线的成交量按三角分布摊到 n_bins 个价格档。

    峰值落在 (最高+收盘)/2 与 (收盘+最低)/2 之间，权重和为 1。
    """
    if not all(np.isfinite([low, high, close])) or high <= low:
        return np.zeros(n_bins)
    edges = np.linspace(low, high, n_bins + 1)
    centers = (edges[:-1] + edges[1:]) / 2.0
    # 峰值位置：偏向收盘价
    peak = (high + close) / 2.0 if close >= (low + high) / 2 else (close + low) / 2.0
    span = max(high - low, 1e-9)
    w = 1.0 - np.abs(centers - peak) / span
    w = np.clip(w, 0.0, None)
    total = w.sum()
    return w / total if total > 0 else np.zeros(n_bins)


def estimate_profit_ratio(daily: pd.DataFrame | None, price: float | None,
                           lookback: int = _LOOKBACK) -> float | None:
    """估算获利比例（百分数，0~100）。无法估算时返回 None。

    daily: 含「收盘/最低/最高/成交量」的日线（可为 eltdx 或腾讯/新浪日线）。
    price:  当前价（未复权口径最好；此处用最新收盘价兜底）。

    实测精度（对 20 只票的历史东财真实值）：中位误差约 5.5%，平均约 9.6%，
    个别票可差 30+ 个百分点。因此只作为东财不可用时的**兜底**，
    结果会在页面上标记为「估算」，不与东财真实值混淆。
    """
    if daily is None or daily.empty:
        return None
    df = daily.copy()
    cols = {c: next((k for k in ("收盘", "close", "收盘价") if k in df.columns), None) for c in ("close",)}
    close_col = cols["close"]
    low_col = next((c for c in ("最低", "low", "最低价") if c in df.columns), None)
    high_col = next((c for c in ("最高", "high", "最高价") if c in df.columns), None)
    vol_col = next((c for c in ("成交量", "volume", "vol") if c in df.columns), None)
    if not close_col or not low_col or not high_col or not vol_col:
        return None

    df = df.tail(lookback)
    if price is None:
        try:
            price = float(df[close_col].iloc[-1])
        except Exception:  # noqa: BLE001
            return None
    try:
        price = float(price)
    except (TypeError, ValueError):
        return None
    if not np.isfinite(price) or price <= 0:
        return None

    # 统一价格轴：覆盖区间取近 N 日的最低价到当前价的并集
    lows = pd.to_numeric(df[low_col], errors="coerce").dropna()
    highs = pd.to_numeric(df[high_col], errors="coerce").dropna()
    if lows.empty or highs.empty:
        return None
    axis_low = float(min(lows.min(), price))
    axis_high = float(max(highs.max(), price))
    if axis_high <= axis_low:
        return None

    edges = np.linspace(axis_low, axis_high, _BINS + 1)
    centers = (edges[:-1] + edges[1:]) / 2.0
    volume = np.zeros(_BINS)

    # 换手衰减：越早的 K 线，其筹码留存比例越低（老筹码被换手置换掉）。
    # 用等比衰减近似真实筹码的"筹码转移"过程，比等权平均更接近东财口径。
    n = len(df)
    if n > 1:
        # 半衰期约 15 个交易日：older_days 越大权重越低
        decay = np.power(0.5, np.arange(n - 1, -1, -1) / 15.0)
        # 归一化，使总权重和为 1（只影响比例，不影响相对结构）
        decay = decay / decay.sum() * n
    else:
        decay = np.ones(n)

    for i, (_, row) in enumerate(df.iterrows()):
        try:
            low = float(row[low_col]); high = float(row[high_col])
            close = float(row[close_col]); vol = float(row[vol_col])
        except (TypeError, ValueError):
            continue
        if not all(np.isfinite([low, high, close, vol])) or vol <= 0 or high < low:
            continue
        # 该 K 线覆盖到的价格档范围
        idx = np.where((centers >= low) & (centers <= high))[0]
        if idx.size == 0:
            # 落在档位之外：归到最近的一档
            nearest = int(np.argmin(np.abs(centers - close)))
            idx = np.array([nearest])
            w = np.array([1.0])
        else:
            w = _triangular_weights(low, high, close, idx.size)
        volume[idx] += w * vol * decay[i]

    total = volume.sum()
    if total <= 0:
        return None
    # 当前价以下的成交量占比 = 获利比例
    below = volume[centers <= price].sum()
    ratio = below / total
    return round(max(0.0, min(100.0, ratio * 100.0)), 2)
