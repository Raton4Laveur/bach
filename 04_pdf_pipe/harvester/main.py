"""CLI entry point:  python -m harvester [run|ingest|resolve|download|report|status] [options]"""
from __future__ import annotations

import sys
from typing import Optional

from .config import load_config
from .pipeline import run_stage


def main(argv: Optional[list] = None) -> int:
    stage, cfg = load_config(argv)
    return run_stage(stage, cfg)


if __name__ == "__main__":
    sys.exit(main())
