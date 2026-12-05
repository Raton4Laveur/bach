"""A resume ledger: finished batches (and their records) are kept on disk until a source is complete.

Why: with "at least k of the blocks" and operator limits a source is searched in MANY small batches
(hundreds of requests, hours for OpenAIRE), and OpenAlex's free daily budget can end in the middle of a
download. A crash, Ctrl-C or empty budget must not throw the finished work away.

  01_search/state/<source>/done.json      {fingerprint, keys: [finished batch keys]}
  01_search/state/<source>/records.jsonl  one record per line, appended as batches finish

The fingerprint covers the source and the terms / threshold in force: change the seeds and the old state is
ignored (and replaced). Once a source finishes every batch, finish() deletes its state, so the NEXT search
starts fresh and sees new papers. `search --fresh` deletes all state before searching.
"""

import hashlib
import json
import shutil
import threading
import time
from contextlib import contextmanager

from lit_search import config

_LOCAL = threading.local()


def state_dir(source=None):
    root = config.SEARCH_DIR / "state"
    return root / source if source else root


def clear_all():
    shutil.rmtree(state_dir(), ignore_errors=True)


def batch_key(label, blocks):
    """Stable key for one batch: the combination label plus the exact terms of every block."""
    raw = json.dumps([label, {b: [t.text for t in ts] for b, ts in blocks.items()}], sort_keys=True)
    return hashlib.sha1(raw.encode()).hexdigest()[:16]


class Ledger:
    def __init__(self, source, fingerprint):
        self.source, self.fingerprint = source, fingerprint
        self.dir = state_dir(source)
        self.keys = set()
        self.resumed = 0
        self._lock = threading.Lock()  # OpenAlex may fetch several years in parallel threads
        done = self.dir / "done.json"
        try:
            d = json.loads(done.read_text(encoding="utf-8"))
            fresh = time.time() - done.stat().st_mtime < config.STATE_TTL_DAYS * 86400
            if d.get("fingerprint") == fingerprint and fresh:
                self.keys = set(d.get("keys", []))
                self.resumed = len(self.keys)
            else:
                shutil.rmtree(self.dir, ignore_errors=True)  # other terms or too old: start over
        except (OSError, ValueError):
            if self.dir.exists():
                shutil.rmtree(self.dir, ignore_errors=True)

    def done(self, key):
        return key in self.keys

    def _save(self):
        """Atomic: a process killed mid-write leaves the previous done.json, never a half-written one."""
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / "done.json.tmp"
        tmp.write_text(json.dumps({"fingerprint": self.fingerprint, "keys": sorted(self.keys)}), encoding="utf-8")
        tmp.replace(self.dir / "done.json")

    def add(self, key, records, mark=True):
        """Store a batch's records; mark=False keeps the batch 'not finished' (partial result)."""
        with self._lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            path = self.dir / "records.jsonl"
            lead = ""
            if path.exists() and path.stat().st_size:
                with open(path, "rb") as probe:  # a kill can leave the last line without its newline:
                    probe.seek(-1, 2)  # start a new line, or the next record would be glued to the damaged one
                    lead = "" if probe.read(1) == b"\n" else "\n"
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(lead)
                for r in records:
                    fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            if mark:
                self.keys.add(key)
            self._save()

    def records(self):
        """All stored records, one per source_id (the last copy wins)."""
        out = {}
        try:
            with open(self.dir / "records.jsonl", encoding="utf-8") as fh:
                for line in fh:
                    if line.strip():
                        try:
                            r = json.loads(line)
                        except ValueError:
                            continue  # a line cut off by a kill: that one record is simply downloaded again
                        out[r.get("source_id") or r.get("doi") or r.get("title")] = r
        except OSError:
            pass
        return list(out.values())

    def finish(self):
        shutil.rmtree(self.dir, ignore_errors=True)


@contextmanager
def use(ledger, key):
    """Let the adapter running in this thread record its own finer-grained units (OpenAlex year slices)."""
    prev = getattr(_LOCAL, "cur", None)
    _LOCAL.cur = (ledger, key)
    try:
        yield
    finally:
        _LOCAL.cur = prev


def current():
    """(ledger, batch_key) of the batch this thread is running, or None."""
    return getattr(_LOCAL, "cur", None)
