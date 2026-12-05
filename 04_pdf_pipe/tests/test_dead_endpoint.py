"""Regression: PMCID-seeded papers whose seeded endpoint is dead (0-byte reply) must fall back to OpenAlex."""
import csv, json, os, re, socket, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from harvester.config import Config          # noqa: E402
from harvester.db import Database            # noqa: E402
from harvester.pipeline import run_stage     # noqa: E402

PORT = {}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a): pass

    def _send(self, body, ctype):
        self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path); q = parse_qs(u.query)
        if u.path.startswith(("/render", "/s3")):          # dead backend: accept, send nothing, close
            self.close_connection = True
            try: self.connection.shutdown(socket.SHUT_RDWR)
            except OSError: pass
            return
        m = re.match(r"^/pdf/(\d+)$", u.path)
        if m:
            return self._send(b"%PDF-1.4\n% " + m.group(1).encode() + b"\n" + b"x" * 4000 + b"\n%%EOF\n", "application/pdf")
        if u.path == "/openalex":
            res = []
            for d in re.findall(r"https://doi\.org/([^|]+)", q.get("filter", [""])[0]):
                loc = {"is_oa": True, "pdf_url": f"http://localhost:{PORT['p']}/pdf/{d.split('/')[1]}"}
                res.append({"doi": "https://doi.org/" + d, "locations": [loc], "best_oa_location": loc})
            return self._send(json.dumps({"results": res}).encode(), "application/json")
        self.send_response(404); self.send_header("Content-Length", "0"); self.end_headers()


class DeadEndpointTest(unittest.TestCase):
    def test_fallback_when_seeded_endpoint_is_dead(self):
        srv = ThreadingHTTPServer(("0.0.0.0", 0), H); srv.daemon_threads = True
        srv.handle_error = lambda *a, **k: None
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        PORT["p"] = srv.server_address[1]
        base = f"http://127.0.0.1:{PORT['p']}"
        tmp = tempfile.mkdtemp()
        with open(f"{tmp}/in.csv", "w", newline="") as f:
            w = csv.writer(f); w.writerow(["doi", "pmcid"])
            for i in range(1, 31): w.writerow([f"10.1000/{i}", f"PMC{1000 + i}"])
        cfg = Config(csv_path=f"{tmp}/in.csv", pdf_dir=f"{tmp}/pdfs", db_path=f"{tmp}/h.db",
                     log_path=f"{tmp}/l.csv", review_path=f"{tmp}/r.csv", contact_email="t@example.org",
                     openalex_url=base + "/openalex", epmc_search_url=base + "/epmc",
                     epmc_render_url=base + "/render?accid={pmcid}", pmc_s3_url=base + "/s3/{pmcid}",
                     unpaywall_url=base + "/unpaywall/", progress=False, openalex_rps=500, epmc_rps=500,
                     unpaywall_rps=500, host_limits={}, max_runtime_minutes=2)
        run_stage("run", cfg)
        db = Database(cfg.db_path)
        self.assertEqual(db.counts()["downloaded"], 30)
        srv.shutdown()


if __name__ == "__main__":
    unittest.main()
