#!/usr/bin/env python3
"""CLI entry point when run from the project root (recommended)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "scrappy"))

from lit_search.cli import main

if __name__ == "__main__":
    main()
