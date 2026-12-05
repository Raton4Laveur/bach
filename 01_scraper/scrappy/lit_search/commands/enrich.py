"""Fill missing abstract / language / year from OpenAlex, 50 DOIs per request (plan T08).

Never overwrites a value that is already there. Writes <input>_enriched.csv next to the input
and leaves the input untouched. One OR-filter request per 50 DOIs instead of one request per
record is what keeps this cheap on OpenAlex's request budget.
"""

import csv
from pathlib import Path

from lit_search import config
from lit_search.commands.citations import _batches, _oa_client
from lit_search.commands.merge import read_raw_csv
from lit_search.io import write_csv
from lit_search.records import FIELDS, clean_doi
from lit_search.sources.openalex import abstract_from_inverted

OA_WORKS = "https://api.openalex.org/works"
SELECT = "id,doi,abstract_inverted_index,language,publication_year"


def fetch_batch(c, dois):
    # filter value form `doi:https://doi.org/...` and the "|" OR separator: UNVERIFIED on live API
    params = {
        "filter": "doi:" + "|".join(f"https://doi.org/{d}" for d in dois),
        "select": SELECT,
        "per_page": len(dois),
    }
    j = c.request("GET", OA_WORKS, params=params).json()
    return {clean_doi(w.get("doi")): w for w in j.get("results") or []}


def run(path, output=None, client=None):
    rows = read_raw_csv(path, "")
    need = [r for r in rows if r["doi"] and not (r["abstract"] and r["language"] and r["year"])]
    # DOIs containing "," or "|" would break the OR filter syntax: left alone and counted
    dois = sorted({clean_doi(r["doi"]) for r in need})
    unsafe = [d for d in dois if "," in d or "|" in d]
    dois = [d for d in dois if d not in unsafe]
    c = client or _oa_client()
    works, requests = {}, 0
    for batch in _batches(dois, config.OA_BATCH):
        works.update(fetch_batch(c, batch))
        requests += 1

    filled = {"abstract": 0, "language": 0, "year": 0}
    for r in rows:
        w = works.get(clean_doi(r["doi"]))
        if not w:
            continue
        if not r["abstract"]:
            a = abstract_from_inverted(w.get("abstract_inverted_index"))
            if a:
                r["abstract"] = a
                filled["abstract"] += 1
        if not r["year"] and w.get("publication_year"):
            r["year"] = str(w["publication_year"])
            filled["year"] += 1
        if not r["language"] and w.get("language"):
            r["language"] = w["language"]  # data only: language filtering is a separate script
            filled["language"] += 1

    out = Path(output) if output else Path(path).with_name(Path(path).stem + "_enriched.csv")
    with open(path, newline="", encoding="utf-8") as fh:
        header = next(csv.reader(fh))
    write_csv(out, rows, header + [f for f in FIELDS if f not in header])
    summary = {
        "rows": len(rows),
        "rows_needing_data": len(need),
        "dois_queried": len(dois),
        "dois_skipped_unsafe": len(unsafe),
        "requests": requests,
        "found_in_openalex": len(works),
        "filled": filled,
        "output": str(out),
    }
    print(
        f"Enrich: {len(dois)} DOIs in {requests} requests; filled {filled}; "
        f"{len(unsafe)} DOIs skipped (comma/pipe). -> {out}"
    )
    return summary
