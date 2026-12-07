#!/usr/bin/env python3
"""Rebuild the six static pages from CSV files."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.renderer import render_all  # noqa: E402

if __name__ == "__main__":
    render_all()
    print("[pages] rendered 6 pages into web/")
