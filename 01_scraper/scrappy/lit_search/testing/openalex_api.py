"""In-process OpenAlex: same endpoints, query params, and envelopes as production."""

from __future__ import annotations

import re
from collections import defaultdict
from urllib.parse import parse_qs, urlparse

from lit_search.testing.openalex_corpus import BROAD_429, RATE_LIMIT, WORKS, default_works, slim


def count_boolean_operators(q: str) -> int:
    return len(re.findall(r"\b(?:AND|OR|NOT)\b", q, flags=re.I))


def _params(url: str, params) -> dict[str, str]:
    parsed = urlparse(url)
    out = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
    if not params:
        return out
    if hasattr(params, "items"):
        items = params.items()
    else:
        items = params
    for k, v in items:
        out[str(k)] = str(v)
    return out


class MockOpenAlex:
    """Serves GET /rate-limit and GET /works the way api.openalex.org does."""

    def __init__(
        self,
        works: list[dict] | None = None,
        *,
        daily_remaining_usd: float = 0.75,
        daily_budget_usd: float = 1.0,
        search_cost: float = 0.001,
        max_per_page: int = 100,
        extra_unyearned: int = 1,
        broad_mode: str = "once",
        fail_year: int | None = None,
        require_auth: bool = True,
    ):
        self.works = list(works if works is not None else default_works())
        self.daily_remaining_usd = daily_remaining_usd
        self.daily_budget_usd = daily_budget_usd
        self.search_cost = search_cost
        self.max_per_page = max_per_page
        self.extra_unyearned = extra_unyearned
        # once | never | always  — "once" matches live: 429 then pages still arrive
        self.broad_mode = broad_mode
        self.fail_year = fail_year
        self.require_auth = require_auth
        self.calls: list[tuple[str, dict]] = []
        self._broad_hits: set[str] = set()

    def handle(self, method: str, url: str, *, headers=None, params=None) -> tuple[int, dict]:
        headers = headers or {}
        p = _params(url, params)
        path = urlparse(url).path.rstrip("/") or "/"
        self.calls.append((f"{method.upper()} {path}", dict(p)))

        if self.require_auth:
            auth = headers.get("Authorization") or headers.get("authorization") or ""
            if not str(auth).startswith("Bearer "):
                return 403, {"error": "Unauthorized", "message": "Missing API key"}

        if path.endswith("/rate-limit"):
            return 200, self._rate_limit()
        if path.endswith("/works"):
            return self._works(p)
        return 404, {"error": "Not Found"}

    def _rate_limit(self) -> dict:
        used = self.daily_budget_usd - self.daily_remaining_usd
        return {
            "api_key": "mock",
            "is_grandfathered": False,
            "rate_limit": {
                "daily_budget_usd": self.daily_budget_usd,
                "daily_used_usd": used,
                "daily_remaining_usd": self.daily_remaining_usd,
                "prepaid_balance_usd": 0,
                "prepaid_remaining_usd": 0,
                "prepaid_expires_at": None,
                "resets_at": "2099-01-01T00:00:00.000Z",
                "resets_in_seconds": 86400,
                "endpoint_costs_usd": {
                    "singleton": 0,
                    "list": 0.0001,
                    "search": self.search_cost,
                    "search_rerank": 0.002,
                    "rerank_extra": 0.001,
                    "content": 0.01,
                    "semantic": 0.001,
                    "text": 0.01,
                },
                "credits_limit": 10000,
                "credits_used": int(used / self.search_cost) if self.search_cost else 0,
                "credits_remaining": int(self.daily_remaining_usd / self.search_cost)
                if self.search_cost
                else 0,
            },
        }

    def _works(self, p: dict) -> tuple[int, dict]:
        filt = p.get("filter", "")
        n_ops = count_boolean_operators(filt)
        if n_ops > 5 and self.broad_mode != "never":
            key = f"{filt}|{p.get('group_by','')}|{p.get('cursor','')}|{p.get('per_page','')}"
            first = key not in self._broad_hits
            self._broad_hits.add(key)
            if self.broad_mode == "always" or (self.broad_mode == "once" and first):
                body = {
                    "error": "Rate limit exceeded",
                    "message": BROAD_429["message"].format(n=n_ops),
                }
                return 429, body

        by_year: dict[int, list] = defaultdict(list)
        for w in self.works:
            y = w.get("publication_year")
            if isinstance(y, int):
                by_year[y].append(w)

        if p.get("group_by") == "publication_year":
            total = len(self.works) + self.extra_unyearned
            return 200, {
                "meta": {"count": total, "db_response_time_ms": 1, "page": 1, "per_page": 0},
                "results": [],
                "group_by": [
                    {"key": str(y), "key_display_name": str(y), "count": len(rows)}
                    for y, rows in sorted(by_year.items())
                ],
            }

        year = None
        m = re.search(r"publication_year:(\d+)", filt)
        if m:
            year = int(m.group(1))
            if year == self.fail_year:
                return 503, {"error": "upstream timeout"}
            pool = list(by_year.get(year, []))
        else:
            pool = list(self.works)

        try:
            per_page = min(int(p.get("per_page", 25)), self.max_per_page)
        except ValueError:
            per_page = min(25, self.max_per_page)
        cursor = p.get("cursor") or "*"
        offset = 0 if cursor == "*" else int(cursor.split("-")[-1])
        chunk = pool[offset : offset + per_page]
        nxt = None
        if offset + per_page < len(pool):
            nxt = f"mock-cursor-{offset + per_page}"
        select = p.get("select")
        return 200, {
            "meta": {
                "count": len(pool),
                "db_response_time_ms": 1,
                "page": None,
                "per_page": per_page,
                "next_cursor": nxt,
            },
            "results": [slim(w, select) for w in chunk],
            "group_by": [],
        }


__all__ = ["MockOpenAlex", "count_boolean_operators", "RATE_LIMIT", "WORKS"]
