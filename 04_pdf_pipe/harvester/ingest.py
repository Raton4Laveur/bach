"""Stage 0: CSV -> SQLite (normalise, dedupe, seed candidates). Streaming, no pandas."""
from __future__ import annotations

import csv
import sys

from .config import Config
from .db import Database, PENDING, RESOLVED, FAILED_PERM, dumps
from .util import normalize_doi, normalize_pmcid, make_key, is_http_url

csv.field_size_limit(min(sys.maxsize, 2**31 - 1))   # abstracts can be huge


def seed_candidates(cfg: Config, pmcid: str, oa_url: str) -> list:
    """Candidates that are known without any API call."""
    out = []
    if oa_url and is_http_url(oa_url):
        out.append({"url": oa_url, "source": "csv"})
    if pmcid:
        if cfg.pmc_s3_url:
            out.append({"url": cfg.pmc_s3_url.format(pmcid=pmcid), "source": "pmc_s3"})
        out.append({"url": cfg.epmc_render_url.format(pmcid=pmcid), "source": "europepmc"})
    return out


def ingest(cfg: Config, db: Database) -> dict:
    stats = {"rows": 0, "added": 0, "duplicates": 0, "seeded": 0, "pending": 0, "invalid": 0}
    try:
        f = open(cfg.csv_path, newline="", encoding="utf-8-sig")
    except FileNotFoundError:
        raise SystemExit(f"CSV not found: {cfg.csv_path}")
    with f:
        reader = csv.DictReader(f)
        cols = {c.strip().lower(): c for c in (reader.fieldnames or [])}
        if "doi" not in cols:
            raise SystemExit("CSV must contain a 'doi' column")
        c_doi, c_pmc = cols["doi"], cols.get("pmcid")
        c_pmid, c_url = cols.get("pmid"), cols.get("oa_pdf_url")
        batch, seen = [], set()

        def flush():
            if batch:
                stats["added"] += db.insert_papers(batch)
                batch.clear()

        for row in reader:
            if cfg.limit is not None and stats["rows"] >= cfg.limit:
                break
            stats["rows"] += 1
            raw_doi = (row.get(c_doi) or "").strip()
            doi = normalize_doi(raw_doi)
            pmcid = normalize_pmcid(row.get(c_pmc)) if c_pmc else ""
            key = make_key(doi, pmcid)
            rec = {"doi": doi or None, "pmcid": pmcid or None,
                   "pmid": ((row.get(c_pmid) or "").strip() or None) if c_pmid else None}
            if not key:
                # keep a trace of every unusable row (key must be unique, so use the row number)
                stats["invalid"] += 1
                reason = "invalid_doi" if raw_doi else "no_identifier"
                batch.append({**rec, "key": f"invalid:{stats['rows']}", "status": FAILED_PERM, "last_error": reason})
            elif key in seen:
                stats["duplicates"] += 1
            else:
                seen.add(key)
                cands = seed_candidates(cfg, pmcid, (row.get(c_url) or "").strip() if c_url else "")
                if cands:
                    stats["seeded"] += 1
                    batch.append({**rec, "key": key, "status": RESOLVED, "candidates_json": dumps(cands)})
                else:
                    stats["pending"] += 1
                    batch.append({**rec, "key": key, "status": PENDING})
            if len(batch) >= 500:
                flush()
        flush()
    # duplicates already stored by an earlier run are silently ignored by INSERT OR IGNORE
    stats["already_known"] = max(stats["rows"] - stats["duplicates"] - stats["added"], 0)
    return stats
