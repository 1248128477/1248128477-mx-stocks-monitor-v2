#!/usr/bin/env python3
"""探测 eltdx 在当前环境（尤其 GitHub Actions）能否连通并正确取数。

退出码：0 = 全部通过；1 = 不可用/失败。供 CI 与本地复用。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import eltdx_source as ex  # noqa: E402


def main() -> int:
    print(f"[probe] eltdx installed: {ex.available()}  version: {ex.version()}")
    if not ex.available():
        print("[probe] FAIL: eltdx 未安装（pip install eltdx==3.3.8）")
        return 1

    # 1) 连接
    try:
        client = ex._get_client()
        print("[probe] connect OK")
    except Exception as e:  # noqa: BLE001
        print(f"[probe] FAIL: 连接失败 {type(e).__name__}: {e}")
        print("[probe] 若跑在 GitHub Actions：境外 runner 可能连不通国内通达信服务器，请改用本地/飞牛 NAS。")
        return 1

    # 2) 日线批量（真实成交额 + qfq）
    try:
        r = ex.fetch_daily_batch(["600519", "000001", "601318"], count=5)
        for code, df in r.items():
            last = df.iloc[-1]
            print(f"[probe] daily {code}: rows={len(df)} last_date={last.get('日期')} "
                  f"close={last.get('收盘')} amount={last.get('成交额')}")
        if len(r) < 3:
            print(f"[probe] WARN: 只取到 {len(r)}/3 只日线")
    except Exception as e:  # noqa: BLE001
        print(f"[probe] FAIL: 日线取数失败 {type(e).__name__}: {e}")
        return 1

    # 3) 分钟线（MACD 口径需要 >=30 根）
    try:
        r5 = ex.fetch_min_batch(["600519"], "5m", count=120)
        r15 = ex.fetch_min_batch(["600519"], "15m", count=120)
        n5 = len(r5.get("600519", []))
        n15 = len(r15.get("600519", []))
        print(f"[probe] minute: 5m rows={n5} 15m rows={n15}")
        if n5 < 30 or n15 < 30:
            print("[probe] FAIL: 分钟线不足 30 根，MACD 无法计算")
            return 1
    except Exception as e:  # noqa: BLE001
        print(f"[probe] FAIL: 分钟线取数失败 {type(e).__name__}: {e}")
        return 1

    ex.close()
    print("[probe] PASS: eltdx 在本环境完全可用，可放心接入批量扫描。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
