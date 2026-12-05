"""Local fake publisher + fake OpenAlex / Europe PMC / Unpaywall for tests."""
from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse


def make_pdf(n: int, size: int = 4000) -> bytes:
    body = b"%PDF-1.4\n% paper " + str(n).encode() + b"\n" + (b"x" * size) + b"\n%%EOF\n"
    return body


class State:
    def __init__(self):
        self.hits = Counter()
        self.lock = threading.Lock()
        self.rate_limited_once = set()
        self.max_parallel = 0
        self._cur = 0
        self.openalex_calls = 0
        self.epmc_calls = 0
        self.unpaywall_calls = 0
        self.delay = 0.0
        # doi -> list of locations the fake OpenAlex returns
        self.openalex: dict = {}
        self.epmc: dict = {}        # doi -> pmcid
        self.unpaywall: dict = {}   # doi -> list of pdf urls


STATE = State()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/pdf", headers=None, length=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        path, q = u.path, parse_qs(u.query)
        with STATE.lock:
            STATE.hits[path + ("?" + u.query if path.startswith("/render") else "")] += 1
            STATE._cur += 1
            STATE.max_parallel = max(STATE.max_parallel, STATE._cur)
        try:
            if STATE.delay:
                time.sleep(STATE.delay)
            self._route(path, q)
        finally:
            with STATE.lock:
                STATE._cur -= 1

    def _route(self, path, q):
        m = re.match(r"^/pdf/(\d+)$", path)
        if m:
            return self._send(200, make_pdf(int(m.group(1))))
        m = re.match(r"^/dup/(\d+)$", path)            # different URLs, identical bytes
        if m:
            return self._send(200, make_pdf(9999))
        if path.startswith("/render"):                  # europe pmc render: ?accid=PMC123
            acc = q.get("accid", [""])[0]
            n = int(re.sub(r"\D", "", acc) or 0)
            if n % 100 == 0:
                return self._send(404, b"nope", "text/plain")
            return self._send(200, make_pdf(n))
        if path == "/landing/1":
            html = b'<html><head><meta name="citation_pdf_url" content="/pdf/777"></head></html>'
            return self._send(200, html, "text/html")
        if path == "/notpdf":
            return self._send(200, b"<html><body>Please log in</body></html>", "text/html")
        if path == "/forbidden":
            return self._send(403, b"no", "text/plain")
        if path == "/missing":
            return self._send(404, b"no", "text/plain")
        if path == "/flaky":                            # 429 once, then ok
            with STATE.lock:
                first = "flaky" not in STATE.rate_limited_once
                STATE.rate_limited_once.add("flaky")
            if first:
                return self._send(429, b"slow down", "text/plain", {"Retry-After": "1"})
            return self._send(200, make_pdf(555))
        if path == "/server_error":
            return self._send(500, b"boom", "text/plain")
        if path == "/truncated":                        # promises more bytes than it sends
            body = make_pdf(1, 3000)
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(body) + 5000))
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            self.close_connection = True
            return
        if path == "/huge":
            return self._send(200, make_pdf(2, 3_000_000))
        if path == "/redirect":
            return self._send(302, b"", "text/plain", {"Location": "/pdf/321"})
        if path == "/slow":
            time.sleep(1.5)
            return self._send(200, make_pdf(88))
        # ---- fake APIs -------------------------------------------------------------
        if path == "/openalex":
            with STATE.lock:
                STATE.openalex_calls += 1
            flt = q.get("filter", [""])[0]
            dois = re.findall(r"https://doi\.org/([^|]+)", flt)
            results = []
            for d in dois:
                if d in STATE.openalex:
                    results.append({"doi": "https://doi.org/" + d, "locations": STATE.openalex[d],
                                    "best_oa_location": (STATE.openalex[d] or [None])[0]})
            return self._send(200, json.dumps({"results": results}).encode(), "application/json")
        if path == "/epmc":
            with STATE.lock:
                STATE.epmc_calls += 1
            qq = q.get("query", [""])[0]
            dois = re.findall(r'DOI:"([^"]+)"', qq)
            res = [{"doi": d, "pmcid": STATE.epmc[d], "isOpenAccess": "Y", "inEPMC": "Y"} for d in dois if d in STATE.epmc]
            return self._send(200, json.dumps({"resultList": {"result": res}}).encode(), "application/json")
        m = re.match(r"^/unpaywall/(.+)$", path)
        if m:
            with STATE.lock:
                STATE.unpaywall_calls += 1
            from urllib.parse import unquote
            d = unquote(m.group(1))
            if d in STATE.unpaywall:
                locs = [{"is_oa": True, "url_for_pdf": u, "url": u} for u in STATE.unpaywall[d]]
                return self._send(200, json.dumps({"best_oa_location": locs[0], "oa_locations": locs}).encode(), "application/json")
            return self._send(404, b"{}", "application/json")
        return self._send(404, b"unknown", "text/plain")


def start():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    srv.handle_error = lambda *a, **k: None          # killed clients cause harmless broken pipes
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"
