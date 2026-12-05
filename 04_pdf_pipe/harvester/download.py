"""Stage 2: concurrent downloader.

A dispatcher thread feeds a worker pool. Papers are queued PER HOST and handed out
round-robin, so one slow / rate-limited host never blocks the others (no head-of-line
blocking), while per-host limits, Retry-After, the circuit breaker and AIMD concurrency
keep us polite. Every result is written to SQLite the moment it is known.
"""
from __future__ import annotations

import json
import logging
import os
import random
import shutil
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional

from . import db as dbm
from .config import Config, BLOCKED_HOST_PARTS
from .db import Database
from .fetch import BLOCKING_KINDS, LOAD_KINDS, FetchResult, fetch_pdf
from .ratelimit import AdaptiveLimit, CircuitBreaker, HostGate
from .storage import Storage
from .util import host_of, relpath_for, sha256_file

log = logging.getLogger("harvester.download")


@dataclass
class Stats:
    downloaded: int = 0
    duplicates: int = 0
    reconciled: int = 0
    failed: int = 0
    bytes: int = 0
    inflight: int = 0
    started: float = field(default_factory=time.monotonic)
    last_progress: float = field(default_factory=time.monotonic)
    stop_reason: str = ""


class Task:
    __slots__ = ("key", "cands", "idx", "attempts", "api_checked", "errors", "dest", "rel")

    def __init__(self, row: dict, pdf_dir: str):
        self.key = row["key"]
        self.cands: List[dict] = json.loads(row["candidates_json"] or "[]")
        self.idx = 0
        self.attempts = row["attempts"]
        self.api_checked = row["api_checked"]
        self.errors: List[tuple] = []           # (candidate_index, FetchResult-like kind, permanent)
        
        # --- FIX: Sanitize colons and slashes so Windows doesn't crash ---
        safe_key = self.key.replace(":", "_").replace("/", "_").replace("\\", "_")
        
        # If you are using relpath_for or a flat path, apply safe_key:
        self.rel = f"{safe_key}.pdf"  # Or relpath_for(safe_key) if you want nested folders safely
        self.dest = os.path.join(pdf_dir, self.rel)
        
class Downloader:
    def __init__(self, cfg: Config, db: Database, pool, stop: threading.Event,
                 resolver_done: threading.Event, storage: Storage, stats: Optional[Stats] = None):
        self.cfg, self.db, self.pool, self.stop = cfg, db, pool, stop
        self.resolver_done, self.storage = resolver_done, storage
        self.stats = stats or Stats()
        self.gate = HostGate(cfg.default_host_concurrency, cfg.default_host_delay, cfg.host_limits)
        self.breaker = CircuitBreaker(cfg.breaker_threshold, cfg.breaker_pause)
        self.limit = AdaptiveLimit(cfg.min_concurrency, cfg.concurrency)
        self.cond = threading.Condition()
        self.queues: Dict[str, Deque[Task]] = {}
        self.queued = 0
        self._rot = 0
        self._dirs_made: set = set()
        self._ex: Optional[ThreadPoolExecutor] = None
        self._since_disk_check = 0

    # ================================================================ main loop
    def run(self) -> None:
        cfg = self.cfg
        self._ex = ThreadPoolExecutor(max_workers=cfg.concurrency, thread_name_prefix="dl")
        next_claim = 0.0
        chunk = max(4 * cfg.concurrency, 200)
        try:
            while not self.stop.is_set():
                if cfg.max_downloads is not None and self.stats.downloaded >= cfg.max_downloads:
                    self.stats.stop_reason = "max_downloads reached"
                    break
                if (self.stats.inflight or self.queued) and \
                        time.monotonic() - self.stats.last_progress > cfg.stall_minutes * 60:
                    self._halt(f"stalled: no finished download for {cfg.stall_minutes:g} min")
                    break
                rows: list = []
                if self.queued < 2 * cfg.concurrency and time.monotonic() >= next_claim:
                    rows = self.db.claim_for_download(chunk)
                    for r in rows:
                        self._route(Task(r, cfg.pdf_dir))
                    if not rows:
                        next_claim = time.monotonic() + 0.3
                self._dispatch()
                with self.cond:
                    idle = self.queued == 0 and self.stats.inflight == 0
                if idle and not rows:
                    if not self.resolver_done.is_set():
                        self.stop.wait(0.2)              # the resolver is still producing work
                    elif not self._wait_for_retries():
                        break
                    next_claim = 0.0
                else:
                    with self.cond:
                        self.cond.wait(0.03)
        finally:
            self._shutdown()

    def _halt(self, reason: str) -> None:
        self.stats.stop_reason = reason
        self.stop.set()

    def _wait_for_retries(self) -> bool:
        """Nothing left to do right now. Wait for short backoffs, otherwise finish the run."""
        if self.db.claim_peek_ready():
            self.stop.wait(0.05)
            return True
        wait = self.db.seconds_until_next_retry()
        if wait is None or wait > self.cfg.retry_wait_max:
            return False
        self.stop.wait(min(wait + 0.1, 5.0))
        return True

    def _shutdown(self) -> None:
        # drop everything that was claimed but never started
        with self.cond:
            leftovers = [t.key for dq in self.queues.values() for t in dq]
            self.queues.clear()
            self.queued = 0
        self.db.release(leftovers)
        self._ex.shutdown(wait=True)           # workers notice `stop` between chunks
        self._cleanup_parts()

    # ================================================================ scheduling
    def _dispatch(self) -> None:
        to_route: List[Task] = []
        with self.cond:
            hosts = list(self.queues)
            if hosts:
                self._rot = (self._rot + 1) % len(hosts)
                hosts = hosts[self._rot:] + hosts[:self._rot]
            for host in hosts:
                dq = self.queues[host]
                if not self.breaker.available(host):          # dead OR paused: never let it clog the queue
                    while dq:
                        t = dq.popleft()
                        self.queued -= 1
                        t.errors.append((t.idx, "host_skipped", False))
                        t.idx += 1
                        to_route.append(t)
                else:
                    while dq and self.stats.inflight < self.limit.current:
                        mx = self.cfg.max_downloads
                        if mx is not None and self.stats.downloaded + self.stats.inflight >= mx:
                            break
                        if not self.breaker.available(host) or not self.gate.try_acquire(host):
                            break
                        t = dq.popleft()
                        self.queued -= 1
                        self.stats.inflight += 1
                        self._ex.submit(self._work, t, host)
                if not dq:
                    del self.queues[host]
        for t in to_route:
            self._route(t)

    def _route(self, task: Task) -> None:
        """Put the task into the queue of its next untried candidate's host, or finalize it."""
        while task.idx < len(task.cands):
            c = task.cands[task.idx]
            if c.get("tried"):
                task.idx += 1
                continue
            host = host_of(c["url"])
            if not host or any(b in host for b in BLOCKED_HOST_PARTS):
                c["tried"] = True
                task.errors.append((task.idx, "blocked_host", True))
                task.idx += 1
                continue
            if not self.breaker.available(host):
                task.errors.append((task.idx, "host_skipped", False))
                task.idx += 1
                continue
            with self.cond:
                self.queues.setdefault(host, deque()).append(task)
                self.queued += 1
                self.cond.notify()
            return
        self._finalize(task)

    # ================================================================ worker
    def _work(self, task: Task, host: str) -> None:
        try:
            res = self._attempt(task)
        except Exception as e:                                   # a bug must never kill the pool
            log.exception("worker crash on %s", task.key)
            res = FetchResult(error=f"internal:{type(e).__name__}", permanent=False)
        finally:
            self.gate.release(host)
        try:
            # ---- feedback loops
            if res.ok or res.permanent and res.error not in BLOCKING_KINDS:
                self.breaker.success(host)
            elif res.error in BLOCKING_KINDS:
                self.breaker.failure(host)
            if not res.stopped and (res.ok or res.error in LOAD_KINDS):
                self.limit.record(res.ok)
            if res.retry_after:
                self.gate.penalize(host, res.retry_after)
            # ---- outcome (re-queue / finalize BEFORE inflight drops, so the main loop never sees a false "idle")
            if res.ok:
                self.stats.last_progress = time.monotonic()
            elif res.stopped:
                self.db.release([task.key])
            else:
                if self.cfg.verbose:
                    log.info("fail %s <- %s: %s", task.key, task.cands[task.idx]["url"], res.error)
                c = task.cands[task.idx]
                if res.permanent:
                    c["tried"] = True
                task.errors.append((task.idx, res.error, res.permanent))
                task.idx += 1
                self._route(task)
        except Exception:
            log.exception("post-processing crash on %s", task.key)
            try:
                self.db.release([task.key])
            except Exception:
                pass
        finally:
            with self.cond:
                self.stats.inflight -= 1
                self.cond.notify()

    def _attempt(self, task: Task) -> FetchResult:
        cfg = self.cfg
        # resume without network: a complete file from an earlier (killed) run is already there
        if os.path.isfile(task.dest) and os.path.getsize(task.dest) >= cfg.min_file_bytes and self._has_magic(task.dest):
            sha = sha256_file(task.dest)
            self._record_success(task, task.dest, sha, os.path.getsize(task.dest), "", "", reconciled=True)
            return FetchResult(ok=True, sha256=sha, size=os.path.getsize(task.dest))

        c = task.cands[task.idx]
        d = os.path.dirname(task.dest)
        if d not in self._dirs_made:
            os.makedirs(d, exist_ok=True)
            self._dirs_made.add(d)
        tmp = task.dest + ".part"
        res = fetch_pdf(self.pool, c["url"], tmp, cfg, self.stop)
        if not res.ok:
            _rm(tmp)
            return res
        host = res.final_host or host_of(c["url"])
        dup = self.db.find_by_sha(res.sha256)
        if dup and dup["file_path"] and os.path.isfile(dup["file_path"]):
            _rm(tmp)
            self._record_success(task, dup["file_path"], res.sha256, res.size, host, c["url"], duplicate_of=dup["key"])
            return res
        _replace(tmp, task.dest)
        self._record_success(task, task.dest, res.sha256, res.size, host, c["url"], warn=res.warn)
        return res

    def _record_success(self, task: Task, path: str, sha: str, size: int, host: str, url: str,
                        warn: str = "", duplicate_of: str = "", reconciled: bool = False) -> None:
        remote_uri = None
        # --- REMOTE STORAGE (disabled) ----------------------------------------------
        # Step 4a: uncomment to upload every finished PDF (runs in the worker thread, so uploads
        #          overlap with other downloads). A failed upload must not lose the PDF:
        # try:
        #     remote_uri = self.storage.put(path, task.rel)
        #     if remote_uri and self.storage.remove_local_after_put() and not duplicate_of:
        #         os.remove(path)
        # except Exception as e:
        #     log.warning("remote upload failed for %s: %s", task.key, e)
        #     warn = (warn + ";" if warn else "") + "upload_failed"
        # -----------------------------------------------------------------------------
        note = warn or (f"duplicate_of:{duplicate_of}" if duplicate_of else "")
        self.db.update(task.key, status=dbm.DOWNLOADED, file_path=path, sha256=sha, bytes=size,
                       last_host=host or None, last_error=note or None, remote_uri=remote_uri,
                       candidates_json=json.dumps(task.cands, separators=(",", ":")))
        s = self.stats
        with self.cond:
            s.downloaded += 1
            s.bytes += size
            s.duplicates += bool(duplicate_of)
            s.reconciled += reconciled
            s.last_progress = time.monotonic()
        self._since_disk_check += 1
        if self._since_disk_check >= 25:
            self._since_disk_check = 0
            self._check_disk()

    # ================================================================ failure bookkeeping
    def _finalize(self, task: Task) -> None:
        cfg, db = self.cfg, self.db
        errs = task.errors
        last_err = errs[-1][1] if errs else "no_candidates"
        summary = ",".join(dict.fromkeys(e[1] for e in errs)) or last_err
        temp = [e for e in errs if not e[2]]
        cands_json = json.dumps(task.cands, separators=(",", ":"))
        host = host_of(task.cands[min(task.idx, len(task.cands)) - 1]["url"]) if task.cands else ""
        if not task.api_checked:
            # seeded URLs all failed: hand the paper to the API resolver for more candidates right away
            db.update(task.key, status=dbm.PENDING, last_error=summary, last_host=host,
                      next_retry_at=0, candidates_json=cands_json)
            self.stats.last_progress = time.monotonic()
            return
        if temp and task.attempts + 1 < cfg.max_attempts:
            delay = min(cfg.backoff_base * 4 ** task.attempts, cfg.backoff_max) * (0.8 + 0.4 * random.random())
            db.update(task.key, status=dbm.FAILED_TEMP, attempts=task.attempts + 1, last_error=summary,
                      last_host=host, next_retry_at=time.time() + delay, candidates_json=cands_json)
        else:
            tag = "gave_up:" if temp else ""
            db.update(task.key, status=dbm.FAILED_PERM, attempts=task.attempts + 1,
                      last_error=tag + summary, last_host=host, candidates_json=cands_json)
        with self.cond:
            self.stats.failed += 1
        self.stats.last_progress = time.monotonic()

    # ================================================================ misc
    @staticmethod
    def _has_magic(path: str) -> bool:
        try:
            with open(path, "rb") as f:
                return b"%PDF-" in f.read(1024)
        except OSError:
            return False

    def _check_disk(self) -> None:
        try:
            free_gb = shutil.disk_usage(self.cfg.pdf_dir).free / 1e9
        except OSError:
            return
        if free_gb < self.cfg.min_free_gb:
            self._halt(f"low disk space ({free_gb:.1f} GB free < {self.cfg.min_free_gb:g} GB)")

    def _cleanup_parts(self) -> None:
        cleanup_part_files(self.cfg.pdf_dir)


def _replace(src: str, dst: str) -> None:
    """os.replace with a few retries: on Windows antivirus/indexers briefly lock freshly written files."""
    for i in range(6):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == 5:
                raise
            time.sleep(0.2 * (i + 1))


def _rm(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def cleanup_part_files(pdf_dir: str) -> int:
    n = 0
    for root, _dirs, files in os.walk(pdf_dir):
        for f in files:
            if f.endswith(".part"):
                _rm(os.path.join(root, f))
                n += 1
    return n
