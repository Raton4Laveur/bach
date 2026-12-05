"""Platform-independent parts of the portal driver. Nothing here knows a selector.

Everything that needs a real page lives in a platform module and comes from a recording made by
the review author (plan H1). Playwright is imported lazily, so the rest of the package and the
tests work without it installed.
"""

import json
import random
import re
import time
from pathlib import Path

from lit_search import config

AUTH_DIR = config.PROJECT_ROOT / ".auth"  # browser profile with the logged-in session: never commit

_BLOCK_PATTERNS = [
    r"captcha", r"unusual traffic", r"verify you are (?:a )?human", r"access denied",
    r"too many requests", r"rate limit", r"temporarily blocked", r"suspicious activity",
    r"automated (?:access|queries)",
]
_LOGIN_URL_HINTS = ("login", "signin", "sign-in", "sso", "shibboleth", "idp", "auth", "ivanti", "saml")


class Blocked(Exception):
    """The platform shows a captcha, a block page or a rate-limit message. Stop; do not retry."""


class LoginTimeout(Blocked):
    """Nobody finished the login within the time limit."""


class ReconcileError(Exception):
    """The platform reported N hits but the exported files contain a different number."""


class NotConfigured(Exception):
    """The platform driver has no recording of the real page yet (plan H1)."""


def detect_block(text="", url=""):
    """Reason string if the page looks like a block / captcha page, else None."""
    hay = f"{url}\n{text}".lower()
    for pat in _BLOCK_PATTERNS:
        if re.search(pat, hay):
            return pat
    return None


def looks_like_login(url):
    u = (url or "").lower()
    return any(h in u for h in _LOGIN_URL_HINTS)


def human_pause(lo=2.0, hi=6.0, sleep=time.sleep, uniform=random.uniform):
    """Random pause between actions, so the session behaves like a person reading."""
    d = uniform(lo, hi)
    sleep(d)
    return d


def plan_slices(counts_by_year, cap):
    """Group consecutive years so each export has <= `cap` records (platform export limit).

    counts_by_year: {year: hits}. A single year above the cap cannot be split by year: it is
    returned alone and flagged, so the author can add another filter by hand.
    """
    slices, cur, total = [], [], 0
    for y in sorted(counts_by_year):
        n = counts_by_year[y]
        if cur and total + n > cap:
            slices.append({"years": (cur[0], cur[-1]), "records": total, "over_cap": total > cap})
            cur, total = [], 0
        cur.append(y)
        total += n
    if cur:
        slices.append({"years": (cur[0], cur[-1]), "records": total, "over_cap": total > cap})
    return slices


class State:
    """Resume file: which slices are already exported (so a stopped run continues, not restarts)."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {"done": []}

    def is_done(self, key):
        return key in self.data["done"]

    def mark(self, key):
        if key not in self.data["done"]:
            self.data["done"].append(key)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.data, indent=2), encoding="utf-8")


def launch(platform, headless=False):  # pragma: no cover - needs a real browser
    """Persistent, visible browser context so the human login survives between runs."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit("playwright is not installed: pip install -r scrappy/requirements-portal.txt && playwright install chromium")
    pw = sync_playwright().start()
    ctx = pw.chromium.launch_persistent_context(str(AUTH_DIR / platform), headless=headless)
    return pw, ctx


def ensure_logged_in(page, is_logged_in, timeout=600, poll=2.0, sleep=time.sleep, clock=time.monotonic, announce=print):
    """Wait, without touching the page, until a HUMAN has logged in (SSO / MFA).

    `is_logged_in(page) -> bool` is platform-specific (it comes from the recording) and is passed
    in, so this function has no selectors. Returns when it flips to True, else raises LoginTimeout.
    """
    deadline = clock() + timeout
    told = False
    while not is_logged_in(page):
        if not told:
            announce("Log in in the browser window (SSO / MFA). The script waits and does not touch the page.")
            told = True
        if clock() >= deadline:
            raise LoginTimeout(f"not logged in after {timeout:.0f}s; log in and run again")
        sleep(poll)


def check_page(page):
    """Raise Blocked if the current page looks like a captcha / block / rate-limit page."""
    reason = detect_block(page.inner_text("body")[:5000], page.url)
    if reason:
        raise Blocked(f"block page detected ({reason}); stopping, nothing is retried")


def plan_chunks(hits, cap):
    """(first, last) record numbers, 1-based and inclusive, so every record is exported exactly once."""
    if hits < 0 or cap < 1:
        raise ValueError("hits must be >= 0 and cap >= 1")
    return [(a, min(a + cap - 1, hits)) for a in range(1, hits + 1, cap)]


def reconcile(hits, parsed):
    """The number the platform reported must equal the number of records parsed from the exports."""
    if hits != parsed:
        raise ReconcileError(f"platform reported {hits} hits but the exports hold {parsed} records")


def write_portal_log(path, **fields):
    """One JSON record per export run (date, platform, query, hits, files): PRISMA-S evidence."""
    from datetime import datetime, timezone

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(
        json.dumps({"date": datetime.now(timezone.utc).isoformat(), **fields}, indent=2), encoding="utf-8"
    )
