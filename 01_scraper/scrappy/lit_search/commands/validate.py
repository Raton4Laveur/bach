"""Known-item validation (plan T04): do the searches find papers you KNOW belong in the review?

Input: a CSV of papers you already know are eligible, with columns `doi`, `pmid`, `title`
(any one is enough per row; `note` is free text). Matching order: DOI, then PMID, then title
(normalised, near-identical). Recall is reported overall and per source, and written into the
run's search_log.json so it can go into the methods section.
"""

import csv
import json
from datetime import datetime, timezone

from lit_search import runs
from lit_search.commands.merge import read_raw_csv
from lit_search.merge import norm_title, title_sim
from lit_search.records import clean_doi, clean_pmid

TARGET = 0.90  # the plan asks for roughly 90-95 % of known items


def load_items(path):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    items = []
    for i, r in enumerate(rows, 2):
        it = {
            "doi": clean_doi(r.get("doi")),
            "pmid": clean_pmid(r.get("pmid")),
            "title": (r.get("title") or "").strip(),
            "note": (r.get("note") or "").strip(),
            "line": i,
        }
        if not (it["doi"] or it["pmid"] or it["title"]):
            raise SystemExit(f"{path} line {i}: needs a doi, pmid or title")
        items.append(it)
    if not items:
        raise SystemExit(f"{path} has no rows")
    return items


def match_items(items, merged):
    """Returns list of (item, matched merged row or None, how)."""
    by_doi = {clean_doi(r.get("doi")): r for r in merged if r.get("doi")}
    by_pmid = {clean_pmid(r.get("pmid")): r for r in merged if r.get("pmid")}
    by_title = {}
    for r in merged:
        nt = norm_title(r.get("title"))
        if nt:
            by_title.setdefault(nt, r)
    out = []
    for it in items:
        row, how = None, ""
        if it["doi"] and it["doi"] in by_doi:
            row, how = by_doi[it["doi"]], "doi"
        elif it["pmid"] and it["pmid"] in by_pmid:
            row, how = by_pmid[it["pmid"]], "pmid"
        elif it["title"]:
            nt = norm_title(it["title"])
            if nt in by_title:
                row, how = by_title[nt], "title"
            elif len(nt) >= 25:
                for k, r in by_title.items():
                    if abs(len(k) - len(nt)) < 0.2 * len(nt) and title_sim(nt, k) >= 0.93:
                        row, how = r, "title~"
                        break
        out.append((it, row, how))
    return out


def run(items_path, run_name=None):
    run_ = runs.get_run(run_name)
    merged_path = run_.path / "merged_deduped.csv"
    if not merged_path.is_file():
        raise SystemExit(f"{merged_path} not found. Run `merge` first.")
    merged = read_raw_csv(merged_path, "merged")
    items = load_items(items_path)
    res = match_items(items, merged)

    found = [(it, r) for it, r, _ in res if r]
    sources = sorted({s.strip() for r in merged for s in (r.get("sources") or "").split(";") if s.strip()})
    per_source = {
        s: {
            "found": sum(1 for _, r in found if s in [x.strip() for x in r["sources"].split(";")]),
            "recall": 0.0,
        }
        for s in sources
    }
    for s in per_source:
        per_source[s]["recall"] = round(per_source[s]["found"] / len(items), 3)
    overall = round(len(found) / len(items), 3)
    missing = [it for it, r, _ in res if not r]
    report = {
        "checked_on": datetime.now(timezone.utc).isoformat(),
        "items_file": str(items_path),
        "known_items": len(items),
        "found": len(found),
        "recall": overall,
        "per_source": per_source,
        "matched_by": {h: sum(1 for _, r, hh in res if r and hh == h) for h in ("doi", "pmid", "title", "title~")},
        "missing": [{"doi": m["doi"], "pmid": m["pmid"], "title": m["title"], "note": m["note"]} for m in missing],
    }
    log_path = run_.path / "search_log.json"
    log = json.loads(log_path.read_text(encoding="utf-8")) if log_path.is_file() else {}
    log["known_item_validation"] = report
    log_path.write_text(json.dumps(log, indent=2), encoding="utf-8")

    print(f"Known items found: {len(found)}/{len(items)} = {overall:.0%} (run {run_.name})")
    for s, v in sorted(per_source.items(), key=lambda kv: -kv[1]["recall"]):
        print(f"  {s:<10} {v['found']:>3}/{len(items)}  {v['recall']:.0%}")
    for m in missing:
        print(f"  MISSING: {m['doi'] or m['pmid'] or m['title'][:70]}  {m['note']}")
    if overall < TARGET:
        print(
            f"Below the {TARGET:.0%} target. For each missing item check: is it in the database at "
            "all (look it up by hand)? which term of the query does its title/abstract lack?"
        )
    return report
