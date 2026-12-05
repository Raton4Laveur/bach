"""Load the project's `.env`. Secrets are only ever read from environment variables; this module
never prints values.

Layout (v3):   _BACHELORARBEIT/.env          <- the ONE file that is read
               _BACHELORARBEIT/01_scraper/   <- this project (run.py, scrappy/, docs/ ...)
v1/v2 also looked inside 01_scraper/ and 01_scraper/scrappy/, which picked up the wrong files.
Set LIT_SEARCH_ENV to point somewhere else.
"""

import os
from pathlib import Path


def project_root():
    return Path(__file__).resolve().parents[2]


def env_file():
    override = (os.environ.get("LIT_SEARCH_ENV") or "").strip()
    return Path(override) if override else project_root().parent / ".env"


def bootstrap():
    """Load the .env into os.environ. Returns the project root (01_scraper)."""
    from dotenv import load_dotenv

    path = env_file()
    if path.is_file():
        load_dotenv(path)
    else:
        print(f"NOTE: no .env found at {path} (expected in the folder that contains 01_scraper).")
    return project_root()


def reload(keys=()):
    """Re-read the .env for `keys` (or all). Returns the NAMES that changed, never their values."""
    from dotenv import dotenv_values

    path = env_file()
    changed = []
    if not path.is_file():
        return changed
    for k, v in dotenv_values(path).items():
        k = (k or "").strip()
        if v is None or (keys and k not in keys):
            continue
        if os.environ.get(k) != v:
            os.environ[k] = v
            changed.append(k)
    return changed
