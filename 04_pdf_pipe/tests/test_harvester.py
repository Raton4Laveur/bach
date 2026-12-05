import csv
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(__file__))

import fakeserver as fs                                 # noqa: E402
from harvester.config import Config                     # noqa: E402
from harvester.db import Database                       # noqa: E402
from harvester.download import Downloader, Stats        # noqa: E402
from harvester.fetch import fetch_pdf                   # noqa: E402
from harvester.http import make_pool                    # noqa: E402
from harvester.ingest import ingest                     # noqa: E402
from harvester.pipeline import run_stage                # noqa: E402
from harvester.ratelimit import CircuitBreaker, HostGate, AdaptiveLimit, TokenBucket  # noqa: E402
from harvester.resolve import Resolver, parse_openalex_work  # noqa: E402
from harvester.storage import LocalStorage              # noqa: E402
from harvester.util import normalize_doi, normalize_pmcid, relpath_for, extract_pdf_link  # noqa: E402

SERVER, BASE = fs.start()


def mkcfg(tmp, rows, **kw):
    csvp = os.path.join(tmp, "in.csv")
    with open(csvp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["doi", "pmcid", "pmid", "oa_pdf_url", "title"])
        w.writerows(rows)
    cfg = Config(csv_path=csvp, pdf_dir=os.path.join(tmp, "pdfs"), db_path=os.path.join(tmp, "h.db"),
                 log_path=os.path.join(tmp, "log.csv"), review_path=os.path.join(tmp, "rev.csv"),
                 contact_email="t@example.org",
                 openalex_url=BASE + "/openalex", epmc_search_url=BASE + "/epmc",
                 epmc_render_url=BASE + "/render?accid={pmcid}", pmc_s3_url="", unpaywall_url=BASE + "/unpaywall/",
                 progress=False, openalex_rps=500, epmc_rps=500, unpaywall_rps=500,
                 default_host_delay=0.0, host_limits={}, backoff_base=0.2, retry_wait_max=5, concurrency=16,
                 min_concurrency=4)
    for k, v in kw.items():
        setattr(cfg, k, v)
    return cfg


class UtilTests(unittest.TestCase):
    def test_doi_normalisation(self):
        self.assertEqual(normalize_doi(" https://doi.org/10.1000/ABC.1 "), "10.1000/abc.1")
        self.assertEqual(normalize_doi("doi:10.1000/x"), "10.1000/x")
        self.assertEqual(normalize_doi("10.1000/x."), "10.1000/x")
        self.assertEqual(normalize_doi("nan"), "")
        self.assertEqual(normalize_doi("not a doi"), "")
        self.assertEqual(normalize_doi(None), "")

    def test_pmcid(self):
        self.assertEqual(normalize_pmcid("pmc123"), "PMC123")
        self.assertEqual(normalize_pmcid("123"), "PMC123")
        self.assertEqual(normalize_pmcid(""), "")

    def test_no_filename_collisions(self):
        a, b = relpath_for("10.1000/a_b"), relpath_for("10.1000/a.b")
        self.assertNotEqual(a, b)
        self.assertRegex(a, r"^[0-9a-f]{2}/[0-9a-f]{2}/[\w%.\-]+\.pdf$")
        self.assertLess(len(relpath_for("10.1000/" + "x" * 500)), 160)

    def test_meta_link(self):
        page = b'<meta name="citation_pdf_url" content="/files/a.pdf?x=1&amp;y=2">'
        self.assertEqual(extract_pdf_link(page, "https://ex.org/a/b"), "https://ex.org/files/a.pdf?x=1&y=2")

    def test_openalex_parse(self):
        w = {"best_oa_location": {"is_oa": True, "pdf_url": "https://a.org/1.pdf", "landing_page_url": "https://a.org/1"},
             "locations": [{"is_oa": True, "pdf_url": "https://b.org/2.pdf", "landing_page_url": None},
                           {"is_oa": False, "pdf_url": "https://c.org/3.pdf"},
                           {"is_oa": True, "pdf_url": "https://sci-hub.se/x.pdf"}]}
        urls = [c["url"] for c in parse_openalex_work(w)]
        self.assertEqual(urls, ["https://a.org/1.pdf", "https://b.org/2.pdf", "https://a.org/1"])


class LimiterTests(unittest.TestCase):
    def test_gate(self):
        g = HostGate(2, 0.0)
        self.assertTrue(g.try_acquire("h")); self.assertTrue(g.try_acquire("h"))
        self.assertFalse(g.try_acquire("h"))
        g.release("h"); self.assertTrue(g.try_acquire("h"))
        g.penalize("x", 5); self.assertFalse(g.try_acquire("x"))

    def test_breaker(self):
        b = CircuitBreaker(threshold=2, pause=0.05, max_pauses=2)
        b.failure("h"); b.failure("h")
        self.assertFalse(b.available("h")); time.sleep(0.06); self.assertTrue(b.available("h"))
        b.failure("h"); b.failure("h")
        self.assertTrue(b.dead("h"))

    def test_adaptive(self):
        a = AdaptiveLimit(2, 16, window=10)
        for _ in range(10): a.record(False)
        self.assertEqual(a.current, 8)
        for _ in range(10): a.record(True)
        self.assertEqual(a.current, 10)

    def test_bucket(self):
        t = TokenBucket(100, 1); t0 = time.monotonic()
        for _ in range(11): t.acquire()
        self.assertGreater(time.monotonic() - t0, 0.08)


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = mkcfg(self.tmp, [], max_file_mb=1.0, total_timeout=5)
        self.pool = make_pool(self.cfg)
        self.stop = threading.Event()

    def get(self, path):
        r = fetch_pdf(self.pool, BASE + path, os.path.join(self.tmp, "x.part"), self.cfg, self.stop)
        return r

    def test_ok_and_redirect(self):
        self.assertTrue(self.get("/pdf/5").ok)
        r = self.get("/redirect"); self.assertTrue(r.ok); self.assertEqual(r.size, len(fs.make_pdf(321)))

    def test_landing_page_meta(self):
        r = self.get("/landing/1"); self.assertTrue(r.ok)
        self.assertEqual(open(os.path.join(self.tmp, "x.part"), "rb").read(), fs.make_pdf(777))

    def test_failures(self):
        for path, err, perm in [("/notpdf", "html_no_pdf_link", True), ("/missing", "http_404", True),
                                ("/forbidden", "http_403", True), ("/server_error", "http_5xx", False),
                                ("/truncated", "truncated", False), ("/huge", "too_large", True)]:
            r = self.get(path)
            self.assertFalse(r.ok, path); self.assertEqual(r.error, err, path); self.assertEqual(r.permanent, perm, path)

    def test_429_retry_after(self):
        fs.STATE.rate_limited_once.discard("flaky")
        r = self.get("/flaky"); self.assertEqual(r.error, "http_429"); self.assertEqual(r.retry_after, 1.0)

    def test_connection_refused(self):
        r = fetch_pdf(self.pool, "http://127.0.0.1:9/x.pdf", os.path.join(self.tmp, "y"), self.cfg, self.stop)
        self.assertEqual(r.error, "conn_error"); self.assertFalse(r.permanent)

    def test_abort_on_stop(self):
        self.stop.set(); self.assertTrue(self.get("/pdf/1").stopped)


class IngestTests(unittest.TestCase):
    def test_ingest(self):
        tmp = tempfile.mkdtemp()
        rows = [["10.1000/A", "PMC1", "1", "", ""], ["https://doi.org/10.1000/a", "", "", "", ""],   # duplicate of first
                ["10.1000/b", "", "", "", ""], ["", "PMC9", "", "", ""], ["garbage", "", "", "", ""],
                ["", "", "", "", ""], ["10.1000/c", "", "", BASE + "/pdf/1", ""]]
        cfg = mkcfg(tmp, rows); db = Database(cfg.db_path)
        s = ingest(cfg, db); c = db.counts()
        self.assertEqual(s["rows"], 7); self.assertEqual(s["duplicates"], 1); self.assertEqual(s["invalid"], 2)
        self.assertEqual(c["resolved"], 3); self.assertEqual(c["pending"], 1); self.assertEqual(c["failed_perm"], 2)
        self.assertIsNotNone(db.get("pmcid:PMC9"))
        s2 = ingest(cfg, db)                                   # idempotent
        self.assertEqual(db.counts(), c); self.assertEqual(s2["added"], 0)
        ingest(mkcfg(tmp, rows, limit=2), db)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        fs.STATE.__init__()

    def run_pipeline(self, rows, stage="run", **kw):
        tmp = tempfile.mkdtemp()
        cfg = mkcfg(tmp, rows, **kw)
        run_stage(stage, cfg)
        return cfg, Database(cfg.db_path)

    def test_end_to_end(self):
        S = fs.STATE
        S.openalex["10.1000/oa1"] = [{"is_oa": True, "pdf_url": BASE + "/pdf/11"}]
        S.openalex["10.1000/oa2"] = [{"is_oa": True, "pdf_url": BASE + "/missing"}, {"is_oa": True, "pdf_url": BASE + "/pdf/12"}]
        S.openalex["10.1000/landing"] = [{"is_oa": True, "pdf_url": None, "landing_page_url": BASE + "/landing/1"}]
        S.epmc["10.1000/viaepmc"] = "PMC77"
        S.unpaywall["10.1000/viaupw"] = [BASE + "/pdf/13"]
        S.openalex["10.1000/dup1"] = [{"is_oa": True, "pdf_url": BASE + "/dup/1"}]
        S.openalex["10.1000/dup2"] = [{"is_oa": True, "pdf_url": BASE + "/dup/2"}]
        rows = [["10.1000/seed1", "PMC5", "", "", ""], ["10.1000/seed404", "PMC200", "", "", ""],       # PMC200 -> 404 -> fallback
                ["10.1000/oa1", "", "", "", ""], ["10.1000/oa2", "", "", "", ""], ["10.1000/landing", "", "", "", ""],
                ["10.1000/viaepmc", "", "", "", ""], ["10.1000/viaupw", "", "", "", ""], ["10.1000/nothing", "", "", "", ""],
                ["10.1000/dup1", "", "", "", ""], ["10.1000/dup2", "", "", "", ""], ["bad", "", "", "", ""],
                ["", "PMC6", "", "", ""]]
        S.openalex["10.1000/seed404"] = [{"is_oa": True, "pdf_url": BASE + "/pdf/14"}]
        cfg, db = self.run_pipeline(rows)
        st = {r["key"]: r for r in db.iter_rows()}
        for k in ("10.1000/seed1", "10.1000/seed404", "10.1000/oa1", "10.1000/oa2", "10.1000/landing", "10.1000/viaepmc",
                  "10.1000/viaupw", "10.1000/dup1", "10.1000/dup2", "pmcid:PMC6"):
            self.assertEqual(st[k]["status"], "downloaded", (k, st[k]["last_error"]))
            self.assertTrue(os.path.isfile(st[k]["file_path"]))
            self.assertTrue(open(st[k]["file_path"], "rb").read().startswith(b"%PDF-"))
        self.assertEqual(st["10.1000/nothing"]["status"], "no_oa")
        self.assertEqual(st["invalid:11"]["status"], "failed_perm")
        # duplicates share one file
        self.assertEqual(st["10.1000/dup1"]["file_path"], st["10.1000/dup2"]["file_path"])
        self.assertTrue("duplicate_of" in (st["10.1000/dup1"]["last_error"] or "") or "duplicate_of" in (st["10.1000/dup2"]["last_error"] or ""))
        # seeded rows needed NO api call for the happy path; fallback used the api only for the failing one
        self.assertEqual(fs.STATE.hits["/render?accid=PMC5"], 1)
        # no leftovers, reports written
        leftovers = [f for _, _, fl in os.walk(cfg.pdf_dir) for f in fl if f.endswith(".part")]
        self.assertEqual(leftovers, [])
        self.assertTrue(os.path.isfile(cfg.log_path) and os.path.isfile(cfg.review_path))
        self.assertEqual(sum(db.counts()[s] for s in ("pending", "resolved", "downloading", "failed_temp")), 0)
        # openalex was batched: 8 DOIs -> 1 call (not 8)
        self.assertLessEqual(fs.STATE.openalex_calls, 3)

    def test_temp_failure_retries_then_succeeds(self):
        fs.STATE.rate_limited_once.discard("flaky")
        fs.STATE.openalex["10.1000/flaky"] = [{"is_oa": True, "pdf_url": BASE + "/flaky"}]
        cfg, db = self.run_pipeline([["10.1000/flaky", "", "", "", ""]])
        r = db.get("10.1000/flaky")
        self.assertEqual(r["status"], "downloaded", r["last_error"])

    def test_gives_up_on_permanent_errors(self):
        fs.STATE.openalex["10.1000/f"] = [{"is_oa": True, "pdf_url": BASE + "/forbidden"}, {"is_oa": True, "pdf_url": BASE + "/notpdf"}]
        fs.STATE.openalex["10.1000/e"] = [{"is_oa": True, "pdf_url": BASE + "/server_error"}]
        cfg, db = self.run_pipeline([["10.1000/f", "", "", "", ""], ["10.1000/e", "", "", "", ""]], retry_wait_max=0.1)
        f, e = db.get("10.1000/f"), db.get("10.1000/e")
        self.assertEqual(f["status"], "failed_perm"); self.assertIn("http_403", f["last_error"])
        self.assertIn(e["status"], ("failed_temp", "failed_perm")); self.assertIn("http_5xx", e["last_error"])

    def test_max_downloads_exact(self):
        rows = [[f"10.1000/p{i}", f"PMC{i + 1}", "", "", ""] for i in range(1, 40) if (i + 1) % 100]
        cfg, db = self.run_pipeline(rows, max_downloads=7)
        c = db.counts(); self.assertEqual(c["downloaded"], 7)
        self.assertEqual(c["downloading"], 0); self.assertEqual(c["resolved"], len(rows) - 7)
        # resuming continues, repeating nothing
        before = dict(fs.STATE.hits)
        run_stage("run", cfg.__class__(**{**cfg.__dict__, "max_downloads": None}))
        c = Database(cfg.db_path).counts(); self.assertEqual(c["downloaded"], len(rows))
        for k, v in before.items():
            if k.startswith("/render"):
                self.assertEqual(fs.STATE.hits[k], v, f"{k} re-downloaded")

    def test_max_runtime_stops_gracefully(self):
        fs.STATE.delay = 0.3
        rows = [[f"10.1000/r{i}", f"PMC{i + 1}", "", "", ""] for i in range(1, 300) if (i + 1) % 100]
        t0 = time.time()
        cfg, db = self.run_pipeline(rows, max_runtime_minutes=0.05, concurrency=4, min_concurrency=2)
        self.assertLess(time.time() - t0, 15)
        c = db.counts(); self.assertEqual(c["downloading"], 0)
        self.assertGreater(c["downloaded"], 0); self.assertGreater(c["resolved"], 0)
        self.assertEqual([f for _, _, fl in os.walk(cfg.pdf_dir) for f in fl if f.endswith(".part")], [])

    def test_throughput_is_parallel(self):
        fs.STATE.delay = 0.2
        rows = [[f"10.1000/t{i}", f"PMC{i + 1}", "", "", ""] for i in range(1, 80) if (i + 1) % 100]
        t0 = time.time()
        cfg, db = self.run_pipeline(rows, concurrency=32, default_host_concurrency=32)
        el = time.time() - t0
        self.assertEqual(db.counts()["downloaded"], len(rows))
        self.assertLess(el, 6.0, f"sequential would take {len(rows) * 0.2:.0f}s, took {el:.1f}s")
        self.assertGreater(fs.STATE.max_parallel, 8)

    def test_per_host_limit_respected(self):
        fs.STATE.delay = 0.1
        rows = [[f"10.1000/h{i}", f"PMC{i + 1}", "", "", ""] for i in range(1, 30) if (i + 1) % 100]
        self.run_pipeline(rows, concurrency=32, default_host_concurrency=3)
        self.assertLessEqual(fs.STATE.max_parallel, 3)

    def test_resume_after_kill9(self):
        fs.STATE.delay = 0.05
        tmp = tempfile.mkdtemp()
        rows = [[f"10.1000/k{i}", f"PMC{i + 1}", "", "", ""] for i in range(1, 160) if (i + 1) % 100]
        cfg = mkcfg(tmp, rows)
        env = dict(os.environ, CONTACT_EMAIL="t@example.org", PYTHONPATH=ROOT)
        code = ("import sys; from harvester.config import Config; from harvester.pipeline import run_stage;"
                f"import json; cfg=Config(**json.loads(sys.argv[1])); run_stage('run', cfg)")
        args = {k: v for k, v in cfg.__dict__.items() if k != "host_limits"}
        p = subprocess.Popen([sys.executable, "-c", code, json.dumps(args)], env=env,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        db = Database(cfg.db_path)
        for _ in range(200):
            time.sleep(0.05)
            if db.counts()["downloaded"] >= 20:
                break
        p.send_signal(signal.SIGKILL); p.wait()
        done_before = {r["key"] for r in db.iter_rows("status='downloaded'")}
        hits_before = dict(fs.STATE.hits)
        self.assertGreaterEqual(len(done_before), 20)
        db.close()
        cfg2 = mkcfg(tmp, rows)
        cfg2.csv_path, cfg2.db_path, cfg2.pdf_dir = cfg.csv_path, cfg.db_path, cfg.pdf_dir
        run_stage("run", cfg2)
        db = Database(cfg.db_path)
        self.assertEqual(db.counts()["downloaded"], len(rows))
        for r in db.iter_rows("status='downloaded'"):
            self.assertTrue(open(r["file_path"], "rb").read().startswith(b"%PDF"))
        for key in done_before:                                  # finished before the kill => never fetched again
            acc = db.get(key)["pmcid"]
            u = f"/render?accid={acc}"
            self.assertEqual(fs.STATE.hits[u], hits_before.get(u, 0), f"{u} fetched again after resume")
        self.assertEqual([f for _, _, fl in os.walk(cfg.pdf_dir) for f in fl if f.endswith(".part")], [])


    def test_sigint_is_graceful(self):
        fs.STATE.delay = 0.1
        tmp = tempfile.mkdtemp()
        rows = [[f"10.1000/i{i}", f"PMC{i + 1}", "", "", ""] for i in range(1, 250) if (i + 1) % 100]
        cfg = mkcfg(tmp, rows, concurrency=4, min_concurrency=2)
        env = dict(os.environ, PYTHONPATH=ROOT)
        code = ("import sys, json; from harvester.config import Config; from harvester.pipeline import run_stage;"
                "cfg=Config(**json.loads(sys.argv[1])); sys.exit(run_stage('run', cfg))")
        args = {k: v for k, v in cfg.__dict__.items() if k != "host_limits"}
        p = subprocess.Popen([sys.executable, "-c", code, json.dumps(args)], env=env,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        db = Database(cfg.db_path)
        for _ in range(200):
            time.sleep(0.05)
            if db.counts()["downloaded"] >= 5:
                break
        p.send_signal(signal.SIGINT)
        out, _ = p.communicate(timeout=30)
        self.assertEqual(p.returncode, 0)
        self.assertIn("interrupted", out)
        c = db.counts()
        self.assertEqual(c["downloading"], 0)
        self.assertGreater(c["resolved"], 0)
        self.assertEqual([f for _, _, fl in os.walk(cfg.pdf_dir) for f in fl if f.endswith(".part")], [])

    def test_refuses_to_start_on_low_disk(self):
        cfg = mkcfg(tempfile.mkdtemp(), [["10.1000/x", "PMC1", "", "", ""]], min_free_gb=10 ** 9)
        with self.assertRaises(SystemExit):
            run_stage("run", cfg)

    def test_retry_failed_flag(self):
        fs.STATE.openalex["10.1000/late"] = []
        cfg, db = self.run_pipeline([["10.1000/late", "", "", "", ""]])
        self.assertEqual(db.get("10.1000/late")["status"], "no_oa")
        fs.STATE.openalex["10.1000/late"] = [{"is_oa": True, "pdf_url": BASE + "/pdf/31"}]
        cfg.retry_failed = True
        run_stage("run", cfg)
        self.assertEqual(Database(cfg.db_path).get("10.1000/late")["status"], "downloaded")

    def test_api_failure_is_not_no_oa(self):
        cfg = mkcfg(tempfile.mkdtemp(), [["10.1000/x", "", "", "", ""]], openalex_url="http://127.0.0.1:9/oa",
                    epmc_search_url="http://127.0.0.1:9/e", unpaywall_url="http://127.0.0.1:9/u/")
        db = Database(cfg.db_path); ingest(cfg, db)
        stop = threading.Event()
        r = Resolver(cfg, db, make_pool(cfg), stop)
        stop_timer = threading.Timer(0.0, lambda: None)
        # patch sleep so retries are instant
        r.api._sleep = lambda s: None
        r.run()
        row = db.get("10.1000/x")
        self.assertEqual(row["status"], "pending")                # NOT no_oa: the APIs were merely unreachable
        self.assertGreater(row["next_retry_at"], time.time())


class DbTests(unittest.TestCase):
    def test_threadsafe_budget(self):
        db = Database(os.path.join(tempfile.mkdtemp(), "b.db"))
        ts = [threading.Thread(target=lambda: [db.budget_add("x") for _ in range(50)]) for _ in range(8)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(db.budget_used("x"), 400)

    def test_budget_blocks_api(self):
        from harvester.http import ApiClient, BudgetExhausted
        cfg = mkcfg(tempfile.mkdtemp(), []); db = Database(cfg.db_path)
        c = ApiClient(make_pool(cfg), db, threading.Event()); b = TokenBucket(1000)
        c.get_json(BASE + "/unpaywall/10.1000/x", {}, b, "unpaywall", 2)
        c.get_json(BASE + "/unpaywall/10.1000/x", {}, b, "unpaywall", 2)
        with self.assertRaises(BudgetExhausted):
            c.get_json(BASE + "/unpaywall/10.1000/x", {}, b, "unpaywall", 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
