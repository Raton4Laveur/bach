"""Citation chasing: works the seed papers cite (backward) and works that cite them (forward).

Seeds are ideally your INCLUDED studies (after full-text screening), not the whole search result.
Candidates you do not have yet are written to citation_chasing.csv in the current run folder, ranked by how
many seeds link to them. PRISMA 2020 reports citation searching as a separate stream from database
searching, so by default NOTHING here touches the merged table (`--as-raw` writes raw_citations.csv).

Two engines:
  openalex       (default, v2)  OpenAlex in batches of <= 50 ids per request. The same response
                 already holds title, abstract, year and language, so no per-DOI Crossref lookups.
  opencitations  (v1)           OpenCitations Index, two requests per seed, optional Crossref
                 resolve. OpenCitations fair use is 180 requests/minute/IP; token optional
                 (OPENCITATIONS_TOKEN in .env).

OpenAlex filter names used here (doi:, pmid:, openalex:, cites:) are from the OpenAlex docs as I
know them and are marked UNVERIFIED where a live check is still pending.
"""

import csv
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from lit_search import config, runs
from lit_search.http import Client, log
from lit_search.io import write_csv
from lit_search.records import FIELDS, blank, clean_doi, clean_pmid, strip_tags
from lit_search.sources.openalex import abstract_from_inverted

OC_BASE = "https://api.opencitations.net/index/v2"
CROSSREF_WORKS = "https://api.crossref.org/works/"
OA_WORKS = "https://api.openalex.org/works"
OA_SELECT_SEEDS = "id,doi,ids,referenced_works"
OA_SELECT_FULL = (
    "id,doi,ids,title,abstract_inverted_index,publication_year,language,authorships,"
    "primary_location,type,referenced_works"
)
WORKERS = 4

COLUMNS = [
    "doi",
    "pmid",
    "omid",
    "n_seeds",
    "n_cited_by_seeds",
    "n_citing_seeds",
    "seed_ids",
    "title",
    "abstract",
    "journal",
    "year",
    "authors",
    "openalex_id",  # new in v2: appended, existing columns unchanged
    "language",
]


def parse_pids(composite):
    """OpenCitations returns 'omid:br/06101801781 doi:10.7717/peerj-cs.421 pmid:33817056'."""
    out = {"doi": "", "pmid": "", "omid": ""}
    for tok in (composite or "").split():
        kind, _, val = tok.partition(":")
        if kind in out and val and not out[kind]:
            out[kind] = clean_doi(val) if kind == "doi" else val
    return out


def seed_id(row):
    """OpenCitations identifier for a CSV row: doi:... preferred, else pmid:..."""
    doi = clean_doi(row.get("doi"))
    if doi:
        return f"doi:{doi}"
    pmid = (row.get("pmid") or "").strip()
    return f"pmid:{pmid}" if pmid else ""


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


def known_keys(rows):
    keys = set()
    for r in rows:
        if clean_doi(r.get("doi")):
            keys.add(("doi", clean_doi(r["doi"])))
        if (r.get("pmid") or "").strip():
            keys.add(("pmid", r["pmid"].strip()))
    return keys


def _edges(c, op, ident):
    r = c.request("GET", f"{OC_BASE}/{op}/{quote(ident, safe=':/')}", ok=(200, 404))
    return [] if r.status_code == 404 else r.json()


def chase(seeds, direction="both", client=None, progress=True):
    """seeds: list of OpenCitations identifiers. Returns (candidates, stats).

    candidates: {key: {"doi","pmid","omid","backward": set(seeds), "forward": set(seeds)}}
    """
    token = (os.environ.get("OPENCITATIONS_TOKEN") or "").strip()
    c = client or Client("opencitations", 2.0, headers={"authorization": token} if token else {})
    ops = []
    if direction in ("both", "backward"):
        ops.append(("references", "cited", "backward"))  # what the seed cites
    if direction in ("both", "forward"):
        ops.append(("citations", "citing", "forward"))  # who cites the seed

    cands, failed = {}, []

    def work(ident):
        found = []
        for op, side, label in ops:
            for e in _edges(c, op, ident):
                found.append((label, parse_pids(e.get(side))))
        return ident, found

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        futs = [pool.submit(work, s) for s in seeds]
        for n, f in enumerate(as_completed(futs), 1):
            try:
                ident, found = f.result()
            except Exception as e:
                failed.append(str(e)[:150])
                continue
            for label, p in found:
                key = p["doi"] or (f"pmid:{p['pmid']}" if p["pmid"] else p["omid"])
                if not key:
                    continue
                cur = cands.setdefault(
                    key, {**p, "backward": set(), "forward": set()}
                )
                for k in ("doi", "pmid", "omid"):
                    cur[k] = cur[k] or p[k]
                cur[label].add(ident)
            if progress and n % 50 == 0:
                log("citations", f"{n}/{len(seeds)} seeds done, {len(cands)} candidates")
    return cands, {"seeds": len(seeds), "failed_seeds": len(failed), "errors": failed[:5]}


def parse_crossref(msg):
    """Crossref `message` -> dict with title/abstract/journal/year/authors."""
    title = (msg.get("title") or [""])[0]
    year = ""
    for k in ("published", "issued", "published-print", "published-online"):
        parts = ((msg.get(k) or {}).get("date-parts") or [[None]])[0]
        if parts and parts[0]:
            year = str(parts[0])
            break
    names = [
        " ".join(x for x in (a.get("family"), a.get("given")) if x) or a.get("name", "")
        for a in msg.get("author") or []
    ]
    return {
        "title": strip_tags(title),
        "abstract": re.sub(r"^\s*abstract[:\s]*", "", strip_tags(msg.get("abstract")), flags=re.I),
        "journal": (msg.get("container-title") or [""])[0],
        "year": year,
        "authors": "; ".join(n for n in names if n),
        "pub_types": msg.get("type", ""),
    }


def resolve(rows):
    """Fill title/abstract/journal/year/authors from Crossref for rows that have a DOI."""
    c = Client("crossref", 5.0)
    todo = [r for r in rows if r["doi"]]
    log("citations", f"resolving {len(todo)} DOIs via Crossref")

    def one(r):
        resp = c.request(
            "GET",
            CROSSREF_WORKS + quote(r["doi"], safe="/"),
            ok=(200, 404),
            params={"mailto": config.EMAIL},
        )
        return r, ({} if resp.status_code == 404 else parse_crossref(resp.json().get("message", {})))

    with ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for n, f in enumerate(as_completed([pool.submit(one, r) for r in todo]), 1):
            try:
                r, info = f.result()
            except Exception:
                continue
            r.update({k: v for k, v in info.items() if k in COLUMNS or k == "pub_types"})
            if n % 200 == 0:
                log("citations", f"  {n}/{len(todo)} resolved")


# --- OpenAlex engine (v2) ----------------------------------------------------------------------
def _batches(seq, n):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


def _oa_client():
    if not config.OPENALEX_KEY:
        raise SystemExit("citations --engine openalex needs OPENALEX_API_KEY in .env")
    return Client("openalex", config.OA_RATE, headers={"Authorization": f"Bearer {config.OPENALEX_KEY}"})


def _oa_short(url):
    return (url or "").rsplit("/", 1)[-1]


def _oa_meta(w):
    ids = w.get("ids") or {}
    src = (w.get("primary_location") or {}).get("source") or {}
    return {
        "doi": clean_doi(w.get("doi")),
        "pmid": clean_pmid(ids.get("pmid")),
        "openalex_id": _oa_short(w.get("id")),
        "title": strip_tags(w.get("title")),
        "abstract": abstract_from_inverted(w.get("abstract_inverted_index")),
        "journal": src.get("display_name") or "",
        "year": w.get("publication_year") or "",
        "authors": "; ".join((a.get("author") or {}).get("display_name", "") for a in w.get("authorships") or []),
        "pub_types": w.get("type") or "",
        "language": w.get("language") or "",
    }


def _oa_get(c, filt, select, per_page):
    """All pages of one filter (cursor paging). Returns the list of works."""
    params = {"filter": filt, "select": select, "per_page": per_page, "cursor": "*"}
    out = []
    while True:
        j = c.request("GET", OA_WORKS, params=params).json()
        out += j.get("results") or []
        nxt = (j.get("meta") or {}).get("next_cursor")
        if not j.get("results") or not nxt:
            return out
        params["cursor"] = nxt


def chase_openalex(seeds, direction="both", client=None, progress=True):
    """seeds: ['doi:10.1/a', 'pmid:123', ...]. Returns (candidates, stats) like chase().

    backward: seeds' `referenced_works`, resolved in batches (title/abstract/year/language included).
    forward:  `cites:` filter per batch of seeds; the number of seeds behind each citing work is
              counted locally by intersecting its `referenced_works` with the batch's seed ids.
    """
    c = client or _oa_client()
    n = config.OA_BATCH
    cands, stats = {}, {"seeds": len(seeds), "failed_seeds": 0, "errors": [], "requests_note": "see http stats"}

    # 1) seeds -> OpenAlex ids + reference lists
    dois = [s[4:] for s in seeds if s.startswith("doi:")]
    pmids = [s[5:] for s in seeds if s.startswith("pmid:")]
    seed_works = {}  # openalex id -> {"ident", "refs"}
    for kind, values in (("doi", dois), ("pmid", pmids)):
        for batch in _batches(values, n):
            vals = [f"https://doi.org/{v}" for v in batch] if kind == "doi" else batch  # UNVERIFIED forms
            for w in _oa_get(c, f"{kind}:" + "|".join(vals), OA_SELECT_SEEDS, n):
                m = _oa_meta(w)
                ident = f"doi:{m['doi']}" if kind == "doi" else f"pmid:{m['pmid']}"
                seed_works[m["openalex_id"]] = {"ident": ident, "refs": w.get("referenced_works") or []}
    found = {v["ident"] for v in seed_works.values()}
    missing = [s for s in seeds if s not in found]
    stats["failed_seeds"] = len(missing)
    stats["errors"] = [f"not found in OpenAlex: {m}" for m in missing[:5]]

    def add(meta, label, ident):
        key = meta["doi"] or (f"pmid:{meta['pmid']}" if meta["pmid"] else meta["openalex_id"])
        cur = cands.setdefault(
            key, {"doi": meta["doi"], "pmid": meta["pmid"], "omid": "", "backward": set(), "forward": set(), "meta": meta}
        )
        cur[label].add(ident)

    # 2) backward
    if direction in ("both", "backward"):
        ref_to_seeds = {}
        for sid, sw in seed_works.items():
            for ref in sw["refs"]:
                ref_to_seeds.setdefault(_oa_short(ref), set()).add(sw["ident"])
        for batch in _batches(sorted(ref_to_seeds), n):
            for w in _oa_get(c, "openalex:" + "|".join(batch), OA_SELECT_FULL, n):  # UNVERIFIED filter name
                meta = _oa_meta(w)
                for ident in ref_to_seeds.get(meta["openalex_id"], ()):
                    add(meta, "backward", ident)
        if progress:
            log("citations", f"backward: {len(ref_to_seeds)} referenced works resolved")

    # 3) forward
    if direction in ("both", "forward"):
        for batch in _batches(sorted(seed_works), n):
            by_id = {sid: seed_works[sid]["ident"] for sid in batch}
            for w in _oa_get(c, "cites:" + "|".join(batch), OA_SELECT_FULL, 200):
                meta = _oa_meta(w)
                refs = {_oa_short(r) for r in w.get("referenced_works") or []}
                for sid, ident in by_id.items():
                    if sid in refs:
                        add(meta, "forward", ident)
        if progress:
            log("citations", f"forward: {len(cands)} candidates so far")
    return cands, stats


def run(
    input_path,
    direction="both",
    min_seeds=1,
    do_resolve=False,
    as_raw=False,
    keep_known=False,
    limit=0,
    engine="openalex",
    run_name=None,
):
    if engine not in ("openalex", "opencitations"):
        raise SystemExit(f"unknown engine {engine!r}")
    if as_raw and not do_resolve and engine == "opencitations":
        raise SystemExit("--as-raw needs --resolve (records without a title cannot be screened)")
    seeds_rows = read_rows(input_path)
    ids = list(dict.fromkeys(i for i in (seed_id(r) for r in seeds_rows) if i))
    if limit:
        ids = ids[:limit]
    if not ids:
        raise SystemExit(f"No rows with a DOI or PMID in {input_path}")
    print(
        f"Chasing {len(ids)} seed papers from {input_path} ({direction}, {engine}). "
        "Tip: use your INCLUDED studies as input, not the whole search result."
    )

    cands, stats = (chase_openalex if engine == "openalex" else chase)(ids, direction)
    run_ = runs.get_run(run_name, create=True)

    # records you already have: the seeds, plus everything the database searches found
    known = known_keys(seeds_rows)
    merged = run_.path / "merged_deduped.csv"
    if merged.is_file() and merged.resolve() != Path(input_path).resolve() and not keep_known:
        known |= known_keys(read_rows(merged))

    rows, dropped_known = [], 0
    for key, c in cands.items():
        n = len(c["backward"] | c["forward"])
        if n < min_seeds:
            continue
        if not keep_known and (
            ("doi", c["doi"]) in known or (c["pmid"] and ("pmid", c["pmid"]) in known)
        ):
            dropped_known += 1
            continue
        row = {
            "doi": c["doi"],
            "pmid": c["pmid"],
            "omid": c["omid"],
            "n_seeds": n,
            "n_cited_by_seeds": len(c["backward"]),
            "n_citing_seeds": len(c["forward"]),
            "seed_ids": "; ".join(sorted(c["backward"] | c["forward"])[:5]),
            **{k: "" for k in ("title", "abstract", "journal", "year", "authors", "pub_types", "openalex_id", "language")},
        }
        row.update(c.get("meta") or {})
        row["doi"], row["pmid"] = c["doi"], c["pmid"]
        rows.append(row)
    rows.sort(key=lambda r: (-r["n_seeds"], r["doi"] or r["openalex_id"]))

    if do_resolve and engine == "opencitations":
        config.require_email()
        resolve(rows)

    write_csv(run_.path / "citation_chasing.csv", rows, COLUMNS)

    raw_n = 0
    if as_raw:
        recs = [
            blank(
                source="citations",
                source_id=f"citations:{r['doi'] or r['pmid'] or r['omid'] or r['openalex_id']}",
                pmid=r["pmid"],
                doi=r["doi"],
                title=r["title"],
                abstract=r["abstract"],
                journal=r["journal"],
                year=r["year"],
                authors=r["authors"],
                pub_types=r["pub_types"],
                language=r["language"],
            )
            for r in rows
            if r["title"]
        ]
        raw_n = len(recs)
        write_csv(run_.path / "raw_citations.csv", recs, FIELDS)

    summary = {
        "date_run": datetime.now(timezone.utc).isoformat(),
        "engine": engine,
        "input": str(input_path),
        "direction": direction,
        "seeds_queried": stats["seeds"],
        "seeds_failed": stats["failed_seeds"],
        "candidates_total": len(cands),
        "already_known_dropped": dropped_known,
        "min_seeds": min_seeds,
        "candidates_written": len(rows),
        "resolved_with_title": sum(1 for r in rows if r["title"]),
        "raw_citations_written": raw_n,
    }
    (run_.path / "citation_chasing_log.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(
        f"\n{len(cands)} linked works; {dropped_known} already in your records; "
        f"{len(rows)} new candidates -> {run_.path / 'citation_chasing.csv'}"
    )
    if stats["failed_seeds"]:
        print(f"WARNING: {stats['failed_seeds']} seed lookups failed, e.g. {stats['errors'][:2]}")
    if as_raw:
        print(
            f"{raw_n} candidates with a title -> raw_citations.csv "
            "(not in the manifest: add it by hand or via `merge` only if you want it in the main table)"
        )
