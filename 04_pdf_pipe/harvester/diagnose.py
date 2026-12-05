"""`python -m harvester diagnose [--limit N]`: try every source for the first N papers and print what happens."""
from __future__ import annotations

import csv
import os
import sys
import tempfile
import threading
import time

from .config import Config
from .db import Database
from .fetch import fetch_pdf
from .http import make_pool
from .ingest import seed_candidates
from .resolve import Resolver, arxiv_candidates, institutional_candidates
from .util import normalize_doi, normalize_pmcid


def run_diagnose(cfg: Config) -> int:
    n = cfg.limit or 5
    csv.field_size_limit(2**31 - 1)
    with open(cfg.csv_path, newline="", encoding="utf-8-sig") as f:
        rows = [r for _, r in zip(range(n), csv.DictReader(f))]
    pool, stop = make_pool(cfg, maxsize=4), threading.Event()
    tmpdir = tempfile.mkdtemp()
    print(f"contact_email={cfg.contact_email or '(MISSING!)'}  openalex_key={'set' if cfg.openalex_api_key else 'not set'}")
    db = Database(os.path.join(tmpdir, "diag.db"))
    resolver = Resolver(cfg, db, pool, stop)
    ok_total = 0
    for r in rows:
        doi, pmc = normalize_doi(r.get("doi")), normalize_pmcid(r.get("pmcid"))
        print(f"\n== doi={doi or '-'} pmcid={pmc or '-'}")
        cands = list(seed_candidates(cfg, pmc, (r.get("oa_pdf_url") or "").strip()))
        if doi:
            res, err = resolver._openalex_batch([doi])
            print(f"   openalex: {len(res.get(doi, []))} candidate(s)" + (f"  ERROR {err}" if err else ""))
            cands += res.get(doi, [])
            c, err = resolver._unpaywall_one(doi)
            print(f"   unpaywall: {len(c)} candidate(s)" + (f"  ERROR {err}" if err else ""))
            cands += c
            if cfg.use_extra_sources:
                direct = arxiv_candidates(doi)
                print(f"   arxiv-doi: {len(direct)} candidate(s)")
                cands += direct
                res, err = resolver._s2_batch([doi])
                print(f"   semanticscholar: {len(res.get(doi, []))} candidate(s)" + (f"  ERROR {err}" if err else ""))
                cands += res.get(doi, [])
                if doi.startswith("10.1101/"):
                    c, err = resolver._rxiv_one(doi)
                    print(f"   biorxiv/medrxiv: {len(c)} candidate(s)" + (f"  ERROR {err}" if err else ""))
                    cands += c
                res, err = resolver._openaire_batch([doi])
                print(f"   openaire: {len(res.get(doi, []))} candidate(s)" + (f"  ERROR {err}" if err else ""))
                cands += res.get(doi, [])
                if cfg.core_api_key:
                    c, err = resolver._core_one(doi)
                    print(f"   core: {len(c)} candidate(s)" + (f"  ERROR {err}" if err else ""))
                    cands += c
            if cfg.libkey_api_key and cfg.libkey_library_id:
                c, err = resolver._libkey_one(doi)
                print(f"   libkey: {len(c)} candidate(s)" + (f"  ERROR {err}" if err else ""))
                cands += c
            if cfg.getftr_api_key:
                res, err = resolver._getftr_batch([doi])
                print(f"   getftr: {len(res.get(doi, []))} candidate(s)" + (f"  ERROR {err}" if err else ""))
                cands += res.get(doi, [])
            if cfg.institutional_access or cfg.ezproxy_prefix:
                extra = institutional_candidates(cfg, doi)
                print(f"   institution: {len(extra)} candidate(s)")
                cands += extra
        seen = set()
        for c in cands:
            if c["url"] in seen:
                continue
            seen.add(c["url"])
            t0 = time.monotonic()
            res = fetch_pdf(pool, c["url"], os.path.join(tmpdir, "x.part"), cfg, stop)
            status = f"OK {res.size} bytes" if res.ok else f"FAIL {res.error}"
            ok_total += res.ok
            print(f"   [{c['source']}] {status} ({time.monotonic() - t0:.1f}s)  {c['url'][:100]}")
    print(f"\n{ok_total} working PDF URL(s) found for {len(rows)} paper(s).")
    return 0
