"""SQLite state store (WAL). One shared connection guarded by a lock.

All SQL lives here. Every state change is committed immediately (or in one
transaction for batches), so a crash / kill -9 never loses finished work.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import date
from typing import Dict, Iterable, Iterator, List, Optional, Sequence

PENDING, RESOLVED, DOWNLOADING = "pending", "resolved", "downloading"
DOWNLOADED, NO_OA, FAILED_TEMP, FAILED_PERM = "downloaded", "no_oa", "failed_temp", "failed_perm"
ALL_STATUSES = (PENDING, RESOLVED, DOWNLOADING, DOWNLOADED, NO_OA, FAILED_TEMP, FAILED_PERM)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    key             TEXT PRIMARY KEY,
    doi             TEXT,
    pmcid           TEXT,
    pmid            TEXT,
    status          TEXT NOT NULL DEFAULT 'pending',
    candidates_json TEXT,
    api_checked     INTEGER NOT NULL DEFAULT 0,
    attempts        INTEGER NOT NULL DEFAULT 0,
    last_error      TEXT,
    last_host       TEXT,
    next_retry_at   REAL NOT NULL DEFAULT 0,
    file_path       TEXT,
    sha256          TEXT,
    bytes           INTEGER,
    remote_uri      TEXT,
    updated_at      REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_papers_status ON papers(status, next_retry_at);
CREATE INDEX IF NOT EXISTS idx_papers_sha ON papers(sha256);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""

MIGRATIONS = [
    # Migration 1: Convert old doi-primary-key schema to key-primary-key
    lambda conn: (
        "key" not in [row[1] for row in conn.execute("PRAGMA table_info(papers)").fetchall()]
        and "doi" in [row[1] for row in conn.execute("PRAGMA table_info(papers)").fetchall()]
    ),
]

_UPDATABLE = {
    "status", "candidates_json", "api_checked", "attempts", "last_error", "last_host",
    "next_retry_at", "file_path", "sha256", "bytes", "remote_uri",
}


class Database:
    def __init__(self, path: str):
        d = os.path.dirname(os.path.abspath(path))
        os.makedirs(d, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=60)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=60000")
            
            # Migration check: handle legacy schema where doi was primary key
            cols = [row[1] for row in self._conn.execute("PRAGMA table_info(papers)").fetchall()]
            if cols and "key" not in cols:
                import sys
                print(f"Migrating legacy database schema: {path}", file=sys.stderr)
                self._migrate_from_v0()
                
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def _migrate_from_v0(self) -> None:
        """Migrate from old DOI-as-primary-key schema to new KEY-as-primary-key schema."""
        # 1. Rename existing table
        self._conn.execute("ALTER TABLE papers RENAME TO papers_old")
        
        # 2. Create new table with correct schema
        self._conn.executescript(_SCHEMA)
        
        # 3. Copy data over, using DOI as the KEY where missing
        # We assume the old columns were: doi, status, candidates_json, attempts, last_error, 
        # next_retry_at, file_path, sha256, bytes, updated_at
        self._conn.execute("""
            INSERT INTO papers (
                key, doi, status, candidates_json, attempts, last_error, 
                next_retry_at, file_path, sha256, bytes, updated_at
            )
            SELECT 
                doi, doi, status, candidates_json, attempts, last_error, 
                COALESCE(next_retry_at, 0), file_path, sha256, bytes, COALESCE(updated_at, 0)
            FROM papers_old
        """)
        
        # 4. Drop old table (this also drops its same-named indexes), then recreate ours
        self._conn.execute("DROP TABLE papers_old")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ ingest
    def insert_papers(self, rows: Iterable[dict]) -> int:
        """INSERT OR IGNORE a batch in one transaction. Returns rows actually added."""
        now = time.time()
        data = [(r["key"], r.get("doi"), r.get("pmcid"), r.get("pmid"), r["status"],
                 r.get("candidates_json"), int(r.get("api_checked", 0)), r.get("last_error"), now)
                for r in rows]
        with self._lock, self._conn:
            before = self._conn.total_changes
            self._conn.executemany(
                "INSERT OR IGNORE INTO papers (key,doi,pmcid,pmid,status,candidates_json,api_checked,last_error,updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,?)", data)
            return self._conn.total_changes - before

    # ------------------------------------------------------------------ generic
    def update(self, key: str, **fields) -> None:
        bad = set(fields) - _UPDATABLE
        if bad:
            raise ValueError(f"unknown column(s): {bad}")
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{c}=?" for c in fields)
        with self._lock, self._conn:
            self._conn.execute(f"UPDATE papers SET {cols} WHERE key=?", (*fields.values(), key))

    def get(self, key: str) -> Optional[dict]:
        with self._lock:
            r = self._conn.execute("SELECT * FROM papers WHERE key=?", (key,)).fetchone()
        return dict(r) if r else None

    def counts(self) -> Dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT status, COUNT(*) c FROM papers GROUP BY status").fetchall()
        out = {s: 0 for s in ALL_STATUSES}
        out.update({r["status"]: r["c"] for r in rows})
        return out

    # ------------------------------------------------------------------ resolve
    def fetch_pending(self, limit: int) -> List[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key,doi,pmcid,pmid,candidates_json,api_checked,last_error,attempts FROM papers "
                "WHERE status='pending' AND next_retry_at<=? ORDER BY rowid LIMIT ?",
                (time.time(), limit)).fetchall()
        return [dict(r) for r in rows]

    def save_resolutions(self, items: Sequence[dict]) -> None:
        """items: {key,status,candidates_json,last_error?,next_retry_at?} - one transaction."""
        now = time.time()
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE papers SET status=?, candidates_json=?, api_checked=1, last_error=?, next_retry_at=?, attempts=?, updated_at=? WHERE key=?",
                [(i["status"], i.get("candidates_json"), i.get("last_error"), i.get("next_retry_at", 0.0),
                  i.get("attempts", 0), now, i["key"])
                 for i in items])

    def defer_pending(self, keys: Sequence[str], seconds: float, error: str) -> None:
        now = time.time()
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE papers SET next_retry_at=?, last_error=?, updated_at=? WHERE key=?",
                [(now + seconds, error, now, k) for k in keys])

    def has_pending_work(self) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM papers WHERE status='pending' AND next_retry_at<=? LIMIT 1", (time.time(),)
            ).fetchone() is not None

    # ------------------------------------------------------------------ download
    def claim_for_download(self, limit: int) -> List[dict]:
        now = time.time()
        with self._lock, self._conn:
            rows = self._conn.execute(
                "SELECT key,doi,candidates_json,attempts,api_checked FROM papers "
                "WHERE status IN ('resolved','failed_temp') AND next_retry_at<=? "
                "ORDER BY (status='failed_temp'), attempts, rowid LIMIT ?", (now, limit)).fetchall()
            self._conn.executemany("UPDATE papers SET status='downloading', updated_at=? WHERE key=?",
                                   [(now, r["key"]) for r in rows])
        return [dict(r) for r in rows]

    def release(self, keys: Sequence[str]) -> None:
        """Give claimed-but-unfinished papers back to the queue (graceful stop)."""
        if not keys:
            return
        now = time.time()
        with self._lock, self._conn:
            self._conn.executemany(
                "UPDATE papers SET status='resolved', updated_at=? WHERE key=? AND status='downloading'",
                [(now, k) for k in keys])

    def reset_stale(self) -> int:
        """After a crash: papers left in 'downloading' go back to 'resolved'."""
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE papers SET status='resolved', updated_at=? WHERE status='downloading'", (time.time(),))
            return cur.rowcount

    def find_by_sha(self, sha: str) -> Optional[dict]:
        with self._lock:
            r = self._conn.execute(
                "SELECT key,file_path FROM papers WHERE sha256=? AND status='downloaded' LIMIT 1", (sha,)).fetchone()
        return dict(r) if r else None

    def seconds_until_next_pending(self) -> Optional[float]:
        with self._lock:
            r = self._conn.execute("SELECT MIN(next_retry_at) m FROM papers WHERE status='pending'").fetchone()
        if r is None or r["m"] is None:
            return None
        return max(0.0, r["m"] - time.time())

    def seconds_until_next_retry(self) -> Optional[float]:
        with self._lock:
            r = self._conn.execute("SELECT MIN(next_retry_at) m FROM papers WHERE status='failed_temp'").fetchone()
        if r is None or r["m"] is None:
            return None
        return max(0.0, r["m"] - time.time())

    def claim_peek_ready(self) -> bool:
        """True if some paper could be claimed for download right now."""
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM papers WHERE status IN ('resolved','failed_temp') AND next_retry_at<=? LIMIT 1",
                (time.time(),)).fetchone() is not None

    def count_remaining_work(self) -> int:
        with self._lock:
            return self._conn.execute(
                "SELECT COUNT(*) FROM papers WHERE status IN ('pending','resolved','downloading','failed_temp')"
            ).fetchone()[0]

    def requeue_failed(self) -> int:
        """--retry-failed: give every non-final failure another chance."""
        now = time.time()
        with self._lock, self._conn:
            n = 0
            n += self._conn.execute(
                "UPDATE papers SET status='pending', api_checked=0, attempts=0, next_retry_at=0, updated_at=? "
                "WHERE status='no_oa'", (now,)).rowcount
            n += self._conn.execute(
                "UPDATE papers SET status=CASE WHEN candidates_json IS NULL THEN 'pending' ELSE 'resolved' END, "
                "attempts=0, next_retry_at=0, updated_at=? "
                "WHERE status IN ('failed_temp','failed_perm') AND COALESCE(last_error,'') NOT IN ('invalid_doi','no_identifier')",
                (now,)).rowcount
        return n

    # ------------------------------------------------------------------ budgets
    def budget_used(self, name: str) -> int:
        k = f"{name}:{date.today().isoformat()}"
        with self._lock:
            r = self._conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return int(r["v"]) if r else 0

    def budget_add(self, name: str, n: int = 1) -> int:
        k = f"{name}:{date.today().isoformat()}"
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=CAST(v AS INTEGER)+?", (k, str(n), n))
            return int(self._conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()["v"])

    # ------------------------------------------------------------------ report
    def iter_rows(self, where: str = "1=1", cols: str = "*", params: Sequence = ()) -> Iterator[sqlite3.Row]:
        with self._lock:
            cur = self._conn.execute(f"SELECT {cols} FROM papers WHERE {where} ORDER BY rowid", params)
            rows = cur.fetchall()
        yield from rows

    def query(self, sql: str, params: Sequence = ()) -> List[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def totals(self) -> dict:
        with self._lock:
            r = self._conn.execute(
                "SELECT COUNT(*) n, COALESCE(SUM(bytes),0) b FROM papers WHERE status='downloaded'").fetchone()
        return {"downloaded": r["n"], "bytes": r["b"]}


def dumps(obj) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

