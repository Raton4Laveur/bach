"""Download ONE url to a temp file: streaming, validated, size/time limited, abortable."""
from __future__ import annotations

import hashlib
import os
import threading
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urljoin

import urllib3
from urllib3.util import Retry

from .config import Config, BLOCKED_HOST_PARTS
from .http import retry_after_seconds
from .util import extract_pdf_link, host_of, is_http_url, looks_like_html

# error kinds that say something about the HOST's health (feed the circuit breaker)
BLOCKING_KINDS = {"timeout", "conn_error", "empty_reply", "http_429", "http_5xx", "http_403", "truncated"}
# error kinds that say the network/server is overloaded (feed adaptive concurrency)
LOAD_KINDS = {"timeout", "conn_error", "http_429", "http_5xx"}

_NO_RETRY = Retry(total=None, connect=0, read=0, status=0, other=0, redirect=5, raise_on_redirect=True)
_HTML_LIMIT = 2_000_000


@dataclass
class FetchResult:
    ok: bool = False
    sha256: str = ""
    size: int = 0
    error: str = ""
    permanent: bool = False
    retry_after: float = 0.0
    stopped: bool = False
    warn: str = ""
    final_host: str = ""


def _fail(kind: str, permanent: bool, retry_after: float = 0.0) -> FetchResult:
    return FetchResult(error=kind, permanent=permanent, retry_after=retry_after)


def _classify_exc(e: BaseException, streaming: bool = False) -> FetchResult:
    reason = getattr(e, "reason", None) or e
    if isinstance(e, urllib3.exceptions.NewConnectionError) or isinstance(reason, urllib3.exceptions.NewConnectionError):
        return _fail("conn_error", False)
    if isinstance(reason, (urllib3.exceptions.TimeoutError, TimeoutError)) or isinstance(e, urllib3.exceptions.TimeoutError):
        return _fail("timeout", False)
    if isinstance(e, urllib3.exceptions.MaxRetryError) and "redirect" in str(reason).lower():
        return _fail("too_many_redirects", True)
    if streaming and isinstance(e, (urllib3.exceptions.ProtocolError, urllib3.exceptions.IncompleteRead)):
        return _fail("truncated", False)                     # connection died / fewer bytes than promised
    if not streaming and "RemoteDisconnected" in (repr(e) + repr(reason)):
        return _fail("empty_reply", False)                   # server accepted the request and sent 0 bytes
    if isinstance(e, urllib3.exceptions.LocationValueError):
        return _fail("bad_url", True)
    if isinstance(e, urllib3.exceptions.SSLError) or isinstance(reason, urllib3.exceptions.SSLError):
        return _fail("ssl_error", True)
    return _fail("conn_error", False)


def _final_url(resp, url: str) -> str:
    """URL after redirects (urllib3's resp.url is only the request path, so rebuild it from the history)."""
    cur = url
    hist = getattr(getattr(resp, "retries", None), "history", None) or ()
    for h in hist:
        if getattr(h, "redirect_location", None):
            cur = urljoin(cur, h.redirect_location)
    return cur


def fetch_pdf(pool, url: str, tmp_path: str, cfg: Config, stop: threading.Event, depth: int = 0) -> FetchResult:
    """Fetch `url` into `tmp_path`. On success the file at tmp_path is a complete PDF."""
    if not is_http_url(url):
        return _fail("bad_url", True)
    if any(b in host_of(url) for b in BLOCKED_HOST_PARTS):
        return _fail("blocked_host", True)
    deadline = time.monotonic() + cfg.total_timeout
    resp = None
    complete = False
    try:
        try:
            resp = pool.request("GET", url, preload_content=False, redirect=True, retries=_NO_RETRY,
                                headers={"Accept": "application/pdf,*/*;q=0.8", "Accept-Encoding": "identity"})
        except (urllib3.exceptions.HTTPError, OSError, ValueError) as e:
            return _classify_exc(e)

        st = resp.status
        if st != 200:
            if st == 429 or st == 503:
                return _fail("http_429" if st == 429 else "http_5xx", False, retry_after_seconds(resp.headers))
            if st >= 500:
                return _fail("http_5xx", False)
            if st in (401, 403):
                return _fail(f"http_{st}", True)            # blocked by the publisher: do not retry
            return _fail(f"http_{st}", True)

        final_url = _final_url(resp, url)
        final_host = host_of(final_url)
        ctype = resp.headers.get("Content-Type", "")
        cl_raw = resp.headers.get("Content-Length", "")
        clen = int(cl_raw) if cl_raw.isdigit() else None
        if clen is not None and clen > cfg.max_file_bytes:
            return _fail("too_large", True)

        it = resp.stream(cfg.chunk_size, decode_content=False)
        head = b""
        try:
            while len(head) < 1024:                        # need the first KB to sniff the format
                if stop.is_set():
                    return FetchResult(stopped=True, error="stopped")
                chunk = next(it, None)
                if chunk is None:
                    break
                head += chunk
        except (urllib3.exceptions.HTTPError, OSError) as e:
            return _classify_exc(e, streaming=True)

        pos = head[:1024].find(b"%PDF-")
        if pos < 0:
            # Landing page? Look for <meta name="citation_pdf_url"> once.
            if depth == 0 and looks_like_html(head, ctype):
                page = head
                try:
                    for chunk in it:
                        page += chunk
                        if len(page) > _HTML_LIMIT:
                            break
                except (urllib3.exceptions.HTTPError, OSError) as e:
                    return _classify_exc(e, streaming=True)
                link = extract_pdf_link(page, final_url)
                complete = True
                resp.release_conn()
                resp = None
                if link and link != url:
                    return fetch_pdf(pool, link, tmp_path, cfg, stop, depth=1)
                return _fail("html_no_pdf_link", True)
            return _fail("not_pdf", True)

        h = hashlib.sha256()
        written = 0
        received = len(head)
        with open(tmp_path, "wb") as f:
            first = head[pos:]
            f.write(first)
            h.update(first)
            written += len(first)
            tail = first[-4096:]
            try:
                for chunk in it:
                    if stop.is_set():
                        return FetchResult(stopped=True, error="stopped")
                    received += len(chunk)
                    if received > cfg.max_file_bytes:
                        return _fail("too_large", True)
                    if time.monotonic() > deadline:
                        return _fail("deadline", False)
                    f.write(chunk)
                    h.update(chunk)
                    written += len(chunk)
                    tail = (tail + chunk)[-4096:]
            except (urllib3.exceptions.HTTPError, OSError) as e:
                return _classify_exc(e, streaming=True)
            f.flush()
            if cfg.fsync:
                os.fsync(f.fileno())
        complete = True
        resp.release_conn()
        resp = None

        if clen is not None and received != clen:
            return _fail("truncated", False)
        if written < cfg.min_file_bytes:
            return _fail("too_small", True)
        return FetchResult(ok=True, sha256=h.hexdigest(), size=written, final_host=final_host,
                           warn="" if b"%%EOF" in tail else "no_eof_marker")
    finally:
        if resp is not None:
            try:
                resp.close() if not complete else resp.release_conn()
            except Exception:
                pass
