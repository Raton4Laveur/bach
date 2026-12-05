import contextlib
import hashlib
import json
import random
import re
import threading
import time

import requests

_print_lock = threading.Lock()

# Counters for search_log.json (plan C3.5: measure, do not guess where the time goes).
STATS = {"http_calls": 0, "cache_hits": 0}
_stats_lock = threading.Lock()


def reset_stats():
    with _stats_lock:
        STATS.update(http_calls=0, cache_hits=0)


def snapshot_stats():
    with _stats_lock:
        return dict(STATS)


def _bump(key):
    with _stats_lock:
        STATS[key] += 1


_quiet = threading.local()
_IMPORTANT = re.compile(r"WARNING|FAILED|refus|HTTP|incomplete|budget|limit|resum|error|SKIPPED|progress|learned|STOPPED|deferred|stopped", re.I)


@contextlib.contextmanager
def quiet():
    """Inside a long run of small batches routine lines (page counters, per-batch filters) are not printed;
    warnings, failures, limits and the progress lines still are."""
    prev = getattr(_quiet, "on", False)
    _quiet.on = True
    try:
        yield
    finally:
        _quiet.on = prev


def log(src, msg):
    if getattr(_quiet, "on", False) and not _IMPORTANT.search(str(msg)):
        return
    with _print_lock:
        print(f"[{src}] {msg}", flush=True)


class Skip(Exception):
    """Raised by an adapter that cannot run (e.g. missing API key)."""


class Defer(Exception):
    """The source cannot continue NOW (daily budget used up) but nothing is wrong: what is finished stays
    saved and the same search, run again later, continues."""


# --- on-disk cache (idempotent GET only) -----------------------------------------------------
def _cfg():
    from lit_search import config  # late import: tests monkeypatch config

    return config


def cache_key(method, url, params=None, body=None):
    """SHA-256 over method, URL, sorted params (and body, for explicitly cached POSTs)."""
    items = sorted((str(k), str(v)) for k, v in (params or {}).items())
    if isinstance(body, dict):
        body = sorted((str(k), str(v)) for k, v in body.items())
    raw = json.dumps([method.upper(), url, items, body], ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _cache_path(key):
    return _cfg().CACHE_DIR / key[:2] / f"{key}.json"


def cache_get(key):
    cfg = _cfg()
    p = _cache_path(key)
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() - d.get("saved", 0) > cfg.CACHE_TTL_HOURS * 3600:
        return None
    r = requests.Response()
    r.status_code = d["status"]
    r._content = d["body"].encode("utf-8")
    r.headers["Content-Type"] = d.get("ctype", "application/json")
    r.encoding = "utf-8"
    r.url = d.get("url", "")
    r.from_cache = True
    return r


def cache_put(key, resp, url):
    p = _cache_path(key)
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "saved": time.time(),
                    "status": resp.status_code,
                    "ctype": resp.headers.get("Content-Type", "application/json"),
                    "url": url,
                    "body": resp.text,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp.replace(p)
    except (OSError, AttributeError, TypeError):
        pass  # a cache that cannot be written must never break a search


class RateLimiter:
    """Thread-safe spacing of request starts; adapts on HTTP 429."""

    def __init__(self, rate):
        self.base = 1.0 / rate
        self.interval = self.base
        self.lock = threading.Lock()
        self.next_slot = 0.0
        self.last_slow = 0.0

    def wait(self):
        with self.lock:
            now = time.monotonic()
            slot = max(now, self.next_slot)
            self.next_slot = slot + self.interval
        time.sleep(max(0.0, slot - now))

    def slow_down(self):
        with self.lock:
            now = time.monotonic()
            if now - self.last_slow < 1.0:
                return None
            self.last_slow = now
            self.interval = min(self.interval * 2, 5.0)
            return 1.0 / self.interval

    def speed_up(self):
        with self.lock:
            self.interval = max(self.base, self.interval * 0.9)


class Client:
    """Per-API client: rate limiter, thread-local sessions, retries with backoff, disk cache.

    `auth` (optional): an auth.TokenProvider. The client sends its bearer token and, on HTTP 401,
    asks it for a fresh token and retries once instead of failing a long harvest half-way.
    """

    def __init__(self, name, rate, headers=None, auth=None):
        self.name, self.headers = name, dict(headers or {})
        self.auth = auth
        if auth is not None:
            self.headers.update(auth.header())
        self.limiter = RateLimiter(rate)
        self._explained = False
        self._local = threading.local()

    def request(self, method, url, ok=(200,), cache=None, **kw):
        """cache=None: cache GET only. True: also cache this (idempotent!) POST. False: never.
        attempts=N (default 6): how often a transient failure (429, 5xx, network) is retried; query probes
        use 2 so that a query the server cannot handle fails in seconds instead of after ~70 s."""
        attempts = kw.pop("attempts", 6)
        use_cache = _cfg().CACHE_ENABLED and (cache is True or (cache is None and method.upper() == "GET"))
        key = None
        if use_cache:
            key = cache_key(method, url, kw.get("params"), kw.get("data") or kw.get("json"))
            hit = cache_get(key)
            if hit is not None and hit.status_code in ok:
                _bump("cache_hits")
                return hit
        resp = self._send(method, url, ok, attempts=attempts, **kw)
        if use_cache and resp.status_code == 200:
            cache_put(key, resp, url)
        return resp

    def _send(self, method, url, ok=(200,), attempts=6, **kw):
        r = None
        refreshed = False
        for attempt in range(attempts):
            self.limiter.wait()
            try:
                if not hasattr(self._local, "s"):
                    self._local.s = requests.Session()
                _bump("http_calls")
                r = self._local.s.request(method, url, headers=self.headers, timeout=90, **kw)
            except requests.RequestException as e:
                r, reason = None, type(e).__name__
            else:
                if r.status_code in ok:
                    self.limiter.speed_up()
                    return r
                # OpenAIRE answers an invalid/expired token with 403 "Token invalid" (its docs),
                # most other APIs with 401: refresh once on either.
                if r.status_code in (401, 403) and self.auth is not None and not refreshed:
                    refreshed = True
                    log(self.name, f"HTTP {r.status_code}: token rejected or expired, refreshing it")
                    self.headers.update(self.auth.header(force=True))
                    continue
                if r.status_code not in (429, 500, 502, 503, 504):
                    raise RuntimeError(f"{self.name}: HTTP {r.status_code}: {r.text[:300]}")
                reason = f"HTTP {r.status_code}"
                if r.status_code == 429:
                    try:
                        err_json = r.json()
                        if err_json.get("reason") == "broad_boolean_query":
                            ra = err_json.get("retryAfter", 1)
                            time.sleep(ra)
                            continue
                    except Exception:
                        pass
                    new_rate = self.limiter.slow_down()
                    if new_rate:
                        log(self.name, f"429 received, throttling to ~{new_rate:.1f} req/s")
            wait = 2**attempt + random.random()
            if r is not None and r.headers.get("Retry-After", "").isdigit():
                ra = int(r.headers["Retry-After"])
                if ra > 300:
                    raise RuntimeError(
                        f"{self.name}: {reason}, server asks to wait {ra}s "
                        f"(daily quota used up?). {r.text[:200]}"
                    )
                wait = max(wait, ra)
            note = ""
            if r is not None and not self._explained:
                self._explained = True
                note = f" | server says: {r.text[:700]!r}"
            log(self.name, f"{reason}, retry {attempt + 1}/{attempts} in {wait:.0f}s{note}")
            time.sleep(wait)
        raise RuntimeError(
            f"{self.name}: failed after retries "
            f"({'no response' if r is None else r.status_code})"
        )
