#!/usr/bin/env python3
"""Rebuild the static pages (A/B/C/D 各 5 分钟页 + 15 分钟页) from CSV files."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config.settings import PAGES  # noqa: E402
from core.renderer import render_all  # noqa: E402

if __name__ == "__main__":
    render_all()
    print(f"[pages] rendered {len(PAGES)} pages into web/")
