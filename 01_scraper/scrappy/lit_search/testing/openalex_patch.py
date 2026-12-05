"""Patch requests.Session so Client/retries run, but api.openalex.org never leaves the box."""

from __future__ import annotations

import json
from contextlib import contextmanager, nullcontext
from unittest.mock import patch

import requests

from lit_search.http import RateLimiter
from lit_search.testing.openalex_api import MockOpenAlex

OPENALEX_HOST = "api.openalex.org"


def _as_response(url: str, status: int, body: dict) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(body).encode("utf-8")
    r.headers["Content-Type"] = "application/json"
    r.url = url
    r.encoding = "utf-8"
    r.reason = {429: "Too Many Requests", 403: "Forbidden", 503: "Service Unavailable"}.get(
        status, "OK"
    )
    return r


def _url_of(url: str) -> str:
    return url if isinstance(url, str) else str(url)


@contextmanager
def openalex_mock(
    api: MockOpenAlex | None = None,
    *,
    freeze_wait: bool = True,
    block_other_hosts: bool = True,
):
    """
    Intercept api.openalex.org. With block_other_hosts=True (tests), any other
    host raises so pytest cannot spend live quota by accident.
    """
    api = api or MockOpenAlex()

    def fake_request(self, method, url, **kw):
        u = _url_of(url)
        if OPENALEX_HOST not in u:
            if block_other_hosts:
                raise RuntimeError(
                    f"OpenAlex mock is active; blocked live HTTP {method} {u}. "
                    "Do not hit production APIs from the mock workflow."
                )
            return requests.sessions.Session.request.__wrapped__(self, method, url, **kw)  # type: ignore
        merged = {}
        merged.update(getattr(self, "headers", {}) or {})
        merged.update(kw.get("headers") or {})
        status, body = api.handle(method, u, headers=merged, params=kw.get("params"))
        return _as_response(u, status, body)

    wait_patch = (
        patch.object(RateLimiter, "wait", lambda self: None) if freeze_wait else nullcontext()
    )
    sleep_patch = patch("time.sleep", lambda *_a, **_k: None) if freeze_wait else nullcontext()

    with patch.object(requests.Session, "request", fake_request), wait_patch, sleep_patch:
        yield api
