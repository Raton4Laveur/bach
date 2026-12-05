"""Stage 3: summary + CSV exports (streamed straight from SQLite)."""
from __future__ import annotations

import csv
from typing import Dict

from .config import Config
from .db import Database
from .util import host_of

LOG_COLS = ["doi", "pmcid", "status", "file_path", "bytes", "sha256", "attempts", "last_error", "last_host", "remote_uri"]


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return str(n)


def write_log(cfg: Config, db: Database) -> str:
    with open(cfg.log_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["key"] + LOG_COLS)
        for r in db.iter_rows(cols="key," + ",".join(LOG_COLS)):
            w.writerow([r["key"]] + [r[c] if r[c] is not None else "" for c in LOG_COLS])
    return cfg.log_path


def write_review(cfg: Config, db: Database) -> str:
    with open(cfg.review_path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["key", "doi", "pmcid", "status", "last_error", "attempts"])
        for r in db.iter_rows("status IN ('no_oa','failed_perm')", "key,doi,pmcid,status,last_error,attempts"):
            w.writerow([r["key"], r["doi"] or "", r["pmcid"] or "", r["status"], r["last_error"] or "", r["attempts"]])
    return cfg.review_path


def summary(db: Database) -> str:
    c = db.counts()
    total = sum(c.values())
    tot = db.totals()
    lines = [f"Total papers      : {total}",
             f"  downloaded      : {c['downloaded']}  ({human(tot['bytes'])})",
             f"  no open access  : {c['no_oa']}",
             f"  failed (final)  : {c['failed_perm']}",
             f"  failed (retry)  : {c['failed_temp']}",
             f"  waiting         : {c['pending'] + c['resolved'] + c['downloading']}"
             f"  (pending {c['pending']}, resolved {c['resolved']}, downloading {c['downloading']})"]
    if total:
        lines.append(f"Success rate      : {100 * c['downloaded'] / total:.1f}% of all papers")
    errs = db.query("SELECT last_error e, COUNT(*) n FROM papers WHERE status IN ('failed_perm','failed_temp') "
                    "AND last_error IS NOT NULL GROUP BY e ORDER BY n DESC LIMIT 10")
    if errs:
        lines.append("Top failure reasons:")
        lines += [f"  {r['n']:>6}  {r['e'][:90]}" for r in errs]
    hosts: Dict[str, int] = {}
    for r in db.query("SELECT last_host h, COUNT(*) n FROM papers WHERE status IN ('failed_perm','failed_temp') "
                      "AND last_host IS NOT NULL GROUP BY h"):
        hosts[r["h"]] = r["n"]
    if hosts:
        lines.append("Top failing hosts:")
        lines += [f"  {n:>6}  {h}" for h, n in sorted(hosts.items(), key=lambda x: -x[1])[:10]]
    warn = db.query("SELECT COUNT(*) n FROM papers WHERE status='downloaded' AND last_error LIKE '%no_eof_marker%'")[0]["n"]
    if warn:
        lines.append(f"Warning           : {warn} downloaded PDFs lack an %%EOF marker (possibly truncated)")
    return "\n".join(lines)


def run_report(cfg: Config, db: Database) -> None:
    print(summary(db))
    print(f"\nFull log          -> {write_log(cfg, db)}")
    print(f"Manual review list -> {write_review(cfg, db)}")
