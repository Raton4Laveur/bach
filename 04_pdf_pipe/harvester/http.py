"""HTTP plumbing: shared urllib3 pool + JSON API client with retries and budgets."""
from __future__ import annotations

import json
import random
import threading
import time
from typing import Optional

import urllib3
from urllib3.util import Timeout

from .config import Config
from .db import Database
from .ratelimit import TokenBucket


class ApiError(Exception):
    def __init__(self, msg: str, temporary: bool = True):
        super().__init__(msg)
        self.temporary = temporary


class BudgetExhausted(ApiError):
    def __init__(self, name: str):
        super().__init__(f"daily budget for {name} used up", temporary=True)


def make_pool(cfg: Config, maxsize: int = 8) -> urllib3.PoolManager:
    kw = {}
    try:
        import certifi
        kw["ca_certs"] = certifi.where()
    except ImportError:  # system CA store
        pass
    return urllib3.PoolManager(
        num_pools=256, maxsize=maxsize, block=False,
        timeout=Timeout(connect=cfg.connect_timeout, read=cfg.read_timeout),
        headers={"User-Agent": cfg.user_agent}, **kw)


def retry_after_seconds(headers, default: float = 5.0) -> float:
    v = headers.get("Retry-After") if headers else None
    if v and str(v).strip().isdigit():
        return min(float(v), 600.0)
    return default


class ApiClient:
    """GET -> parsed JSON with token bucket, daily budget, Retry-After and backoff."""

    def __init__(self, pool, db: Database, stop: threading.Event):
        self.pool, self.db, self.stop = pool, db, stop

    def get_json(self, url: str, params: Optional[dict], bucket: TokenBucket,
                 budget: Optional[str] = None, budget_limit: int = 0, tries: int = 4,
                 headers: Optional[dict] = None):
        """Returns parsed JSON, or None on 404. Raises ApiError (temporary or permanent)."""
        return self._json("GET", url, bucket, params=params, headers=headers,
                          budget=budget, budget_limit=budget_limit, tries=tries)

    def post_json(self, url: str, body: dict, bucket: TokenBucket, headers: Optional[dict] = None,
                  budget: Optional[str] = None, budget_limit: int = 0, tries: int = 4):
        """POST JSON and return the parsed body (object or list), or None on 404."""
        return self._json("POST", url, bucket, body=body, headers=headers,
                          budget=budget, budget_limit=budget_limit, tries=tries)

    def _json(self, method: str, url: str, bucket: TokenBucket, params: Optional[dict] = None,
              body: Optional[dict] = None, headers: Optional[dict] = None,
              budget: Optional[str] = None, budget_limit: int = 0, tries: int = 4):
        hdrs = {"Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        payload = None
        if body is not None:
            hdrs["Content-Type"] = "application/json"
            payload = json.dumps(body).encode()
        last = "unknown"
        for attempt in range(tries):
            if self.stop.is_set():
                raise ApiError("stopped")
            if budget and self.db.budget_used(budget) >= budget_limit:
                raise BudgetExhausted(budget)
            if not bucket.acquire(stop=self.stop):
                raise ApiError("stopped")
            if budget:
                self.db.budget_add(budget)
            try:
                r = self.pool.request(method, url, fields=params, body=payload, headers=hdrs,
                                      retries=False, preload_content=True)
            except (urllib3.exceptions.HTTPError, OSError) as e:
                last = f"conn:{type(e).__name__}"
                self._sleep(min(2 ** attempt + random.random(), 20))
                continue
            if r.status == 200:
                try:
                    return json.loads(r.data)
                except ValueError:
                    last = "bad_json"
                    self._sleep(1 + attempt)
                    continue
            if r.status == 404:
                return None
            if r.status == 429 or r.status >= 500:
                last = f"http_{r.status}"
                self._sleep(retry_after_seconds(r.headers, min(2 ** attempt * 2, 30)) + random.random())
                continue
            raise ApiError(f"http_{r.status}", temporary=False)
        raise ApiError(last, temporary=True)

    def _sleep(self, s: float) -> None:
        self.stop.wait(s)
