"""Orchestration: ingest -> (resolve || download, overlapped) -> report. Signals, limits, progress."""
from __future__ import annotations

import logging
import os
import shutil
import signal
import sys
import threading
import time

from .config import Config
from .db import Database
from .download import Downloader, Stats, cleanup_part_files
from .http import make_pool
from .ingest import ingest
from .report import run_report, human
from .resolve import Resolver
from .storage import get_storage

log = logging.getLogger("harvester")


class Progress(threading.Thread):
    def __init__(self, db: Database, stats: Stats, dl: Downloader, resolver: Resolver, enabled: bool):
        super().__init__(daemon=True, name="progress")
        self.db, self.stats, self.dl, self.resolver, self.enabled = db, stats, dl, resolver, enabled
        self.done = threading.Event()
        self.tty = sys.stderr.isatty()

    def line(self) -> str:
        c = self.db.counts()
        el = max(time.monotonic() - self.stats.started, 1e-6)
        rate = self.stats.downloaded / el
        work = c["pending"] + c["resolved"] + c["downloading"] + c["failed_temp"]
        eta = ""
        if rate > 0 and work:
            hit = c["downloaded"] / max(c["downloaded"] + c["no_oa"] + c["failed_perm"], 1)
            eta = f" | ETA ~{int(work * max(hit, 0.3) / rate / 60)}m"
        return (f"[{time.strftime('%H:%M:%S')}] pdf {c['downloaded']} (+{self.stats.downloaded} this run, "
                f"{rate * 60:.0f}/min, {human(self.stats.bytes)}) | queue {c['resolved'] + c['downloading']} "
                f"| to-resolve {c['pending']} | no_oa {c['no_oa']} | failed {c['failed_perm']}+{c['failed_temp']} "
                f"| conns {self.stats.inflight}/{self.dl.limit.current}{eta}")

    def run(self) -> None:
        step = 2.0 if self.tty else 15.0
        while not self.done.wait(step):
            if self.enabled:
                print(("\r" if self.tty else "") + self.line(), end="" if self.tty else "\n", file=sys.stderr, flush=True)
        if self.enabled and self.tty:
            print(file=sys.stderr)


def check_disk(cfg: Config) -> None:
    os.makedirs(cfg.pdf_dir, exist_ok=True)
    free = shutil.disk_usage(cfg.pdf_dir).free / 1e9
    if free < cfg.min_free_gb:
        raise SystemExit(f"Not enough free disk space in {cfg.pdf_dir}: {free:.1f} GB < {cfg.min_free_gb:g} GB")


def run_stage(stage: str, cfg: Config) -> int:
    logging.basicConfig(level=logging.DEBUG if cfg.verbose else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if stage == "diagnose":
        from .diagnose import run_diagnose
        return run_diagnose(cfg)
    db = Database(cfg.db_path)
    try:
        if stage == "status":
            from .report import summary
            print(summary(db))
            return 0
        if stage == "report":
            run_report(cfg, db)
            return 0
        if stage == "ingest":
            print(ingest(cfg, db))
            return 0

        cfg.require_email()
        if stage in ("run", "download"):
            check_disk(cfg)
        if stage == "run":
            print("Ingest:", ingest(cfg, db))
        if cfg.retry_failed:
            print(f"Re-queued {db.requeue_failed()} papers (--retry-failed)")

        stop = threading.Event()
        stats = Stats()
        pool = make_pool(cfg, maxsize=max(int(v.get("max_concurrent", 0)) for v in
                                          [*cfg.host_limits.values(), {"max_concurrent": cfg.default_host_concurrency}]) + 2)
        resolver_done = threading.Event()
        if stage == "download":
            resolver_done.set()

        n_reset = db.reset_stale()
        n_parts = cleanup_part_files(cfg.pdf_dir)
        if n_reset or n_parts:
            print(f"Recovered from an interrupted run: {n_reset} papers re-queued, {n_parts} partial files removed")

        resolver = Resolver(cfg, db, pool, stop)
        dl = Downloader(cfg, db, pool, stop, resolver_done, get_storage(cfg), stats)

        # ---- stop conditions -----------------------------------------------------
        def handler(signum, _frame):
            if stop.is_set():
                print("\nSecond interrupt: exiting immediately.", file=sys.stderr)
                os._exit(130)
            print("\nStopping gracefully (finishing in-flight transfers)... press Ctrl+C again to force.", file=sys.stderr)
            stats.stop_reason = stats.stop_reason or "interrupted"
            stop.set()
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGINT, handler)
            signal.signal(signal.SIGTERM, handler)
        if cfg.max_runtime_minutes:
            def timeout():
                stats.stop_reason = stats.stop_reason or f"max runtime {cfg.max_runtime_minutes:g} min reached"
                stop.set()
            t = threading.Timer(cfg.max_runtime_minutes * 60, timeout)
            t.daemon = True
            t.start()

        prog = Progress(db, stats, dl, resolver, cfg.progress)
        prog.start()

        def resolve_thread():
            try:
                resolver.run()
            except Exception:
                log.exception("resolver crashed")
            finally:
                resolver_done.set()

        rt = None
        if stage in ("run", "resolve"):
            rt = threading.Thread(target=resolve_thread, name="resolver", daemon=True)
            rt.start()
        try:
            if stage in ("run", "download"):
                while True:
                    dl.run()
                    if stop.is_set():
                        break
                    if rt is not None:
                        rt.join()
                    # papers whose seeded URLs failed are back in 'pending' -> resolve them, then download again
                    if db.has_pending_work():
                        pass
                    else:
                        wait = db.seconds_until_next_pending()
                        if wait is None or wait > cfg.retry_wait_max:
                            break
                        stop.wait(min(wait + 0.1, 5.0))
                        continue
                    resolver_done.clear()
                    rt = threading.Thread(target=resolve_thread, name="resolver", daemon=True)
                    rt.start()
            if rt is not None:
                rt.join(timeout=30 if stop.is_set() else None)
        finally:
            stop.set()
            prog.done.set()
            prog.join(timeout=3)

        print("\n" + ("-" * 60))
        print(f"Run finished: {stats.stop_reason or 'all work done'}")
        print(f"This run: {stats.downloaded} PDFs ({human(stats.bytes)}) in {time.monotonic() - stats.started:.0f}s; "
              f"API calls {resolver.api_calls}; sources: {resolver.found}")
        if dl.breaker.dead_hosts():
            print("Hosts skipped because they kept failing:", ", ".join(dl.breaker.dead_hosts()))
        if stage in ("run", "download"):
            run_report(cfg, db)
        return 0
    finally:
        db.close()
