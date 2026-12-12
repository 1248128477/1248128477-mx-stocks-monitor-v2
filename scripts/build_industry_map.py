#!/usr/bin/env python3
"""预热「个股 → 申万一级行业」映射。

为什么单独一个脚本
------------------
申万行业成分接口（`index_third_cons_sw`）**必须串行**调用——实测并发 8 会触发
源站限流，31 个行业只有 1 个成功；串行 31 个约 60~80 秒。
行业分类一天只变一次，所以不该占用每 2 分钟一轮的扫描时间，改为离线预热：

    python scripts/build_industry_map.py

结果写入 cache/extra_industry_map.pkl（TTL 24 小时），扫描时只读缓存，0 成本。
若缓存缺失，扫描时「所属板块 / 板块热度」会留空（不影响选股判定）。

用法：
    python scripts/build_industry_map.py          # 增量补齐（已有缓存只补缺的）
    python scripts/build_industry_map.py --force  # 强制重建
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core import akshare_client as client  # noqa: E402
from core.sector import SW_LEVEL1_NAMES  # noqa: E402


def main() -> int:
    force = "--force" in sys.argv
    cache_key = "extra_industry_map"
    existing = {} if force else (client.read_cache(cache_key, 24 * 3600) or {})
    if existing and not force:
        print(f"[industry] cached {len(existing)} codes, rebuilding (--force to skip)")
        existing = {}

    fn = getattr(client.ak, "index_third_cons_sw", None)
    if not callable(fn):
        print("[industry] index_third_cons_sw unavailable")
        return 1

    out: dict[str, str] = {}
    t0 = time.time()
    for i, code in enumerate(SW_LEVEL1_NAMES, 1):
        name = SW_LEVEL1_NAMES[code]
        try:
            df = fn(symbol=f"{code}.SI")
        except Exception as exc:  # noqa: BLE001
            print(f"[industry] {i:2d}/31 {code} {name:<8s} FAIL {type(exc).__name__}")
            continue
        if df is None or df.empty or "股票代码" not in df.columns:
            print(f"[industry] {i:2d}/31 {code} {name:<8s} EMPTY")
            continue
        col = "申万1级" if "申万1级" in df.columns else None
        industry = str(df.iloc[0][col]).strip() if col else name
        cnt = 0
        for _, row in df.iterrows():
            stock = str(row.get("股票代码", "")).split(".")[0].strip().zfill(6)
            if stock and stock != "000000":
                out.setdefault(stock, industry)
                cnt += 1
        print(f"[industry] {i:2d}/31 {code} {name:<8s} -> {industry:<8s} {cnt:4d} stocks "
              f"({time.time()-t0:.0f}s)")

    if out:
        client.write_cache(cache_key, out)
        print(f"\n[industry] DONE: {len(out)} codes cached (24h TTL) in {time.time()-t0:.0f}s")
        return 0
    print(f"\n[industry] FAILED: no data collected ({time.time()-t0:.0f}s)")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
