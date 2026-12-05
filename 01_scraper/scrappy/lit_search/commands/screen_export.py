"""Hand-over to screening (plan T14): screening.csv, RIS, and PRISMA identification counts.

Reads the run's merged_deduped.csv (or --input, e.g. an enriched file). There is no language
step in v3: filtering by language is done by a separate script on this table.
"""

import json
from datetime import datetime, timezone

from lit_search import config, runs
from lit_search.commands.merge import OUT_FIELDS, read_raw_csv
from lit_search.io import write_csv

SCREEN_COLS = ["decision", "exclusion_reason", "reviewer", "notes"]


def _ris(rows):
    out = []
    for r in rows:
        out.append("TY  - GEN" if "registration" in (r.get("pub_types") or "").lower() else "TY  - JOUR")
        for a in [x.strip() for x in (r["authors"] or "").split(";") if x.strip()]:
            out.append(f"AU  - {a}")
        for tag, key in (("TI", "title"), ("AB", "abstract"), ("JO", "journal"), ("PY", "year"), ("DO", "doi"), ("LA", "language")):
            if r.get(key):
                out.append(f"{tag}  - {str(r[key]).replace(chr(10), ' ')}")
        if r.get("pmid"):
            out.append(f"AN  - PMID:{r['pmid']}")
        out.append("ER  - ")
        out.append("")
    return "\n".join(out)


def run(input_path=None, run_name=None):
    run_ = runs.get_run(run_name)
    src = input_path or str(run_.path / "merged_deduped.csv")
    table = read_raw_csv(src, "merged")

    # `search` and `merge` both write the same counts; take whichever is newer
    cands = [p for p in (run_.path / "merge_log.json", run_.path / "search_log.json") if p.is_file()]
    if not cands:
        raise SystemExit(f"No merge_log.json / search_log.json in {run_.path}: run `merge` first.")
    log_path = max(cands, key=lambda p: p.stat().st_mtime)
    ml = json.loads(log_path.read_text(encoding="utf-8"))
    config.SCREEN_DIR.mkdir(parents=True, exist_ok=True)

    for r in table:
        for c in SCREEN_COLS:
            r[c] = ""
    write_csv(config.SCREEN_DIR / "screening.csv", table, OUT_FIELDS + SCREEN_COLS)
    (config.SCREEN_DIR / "screening.ris").write_text(_ris(table), encoding="utf-8")

    prisma = {
        "run": run_.name,
        "exported_on": datetime.now(timezone.utc).isoformat(),
        "identified_by_source": ml["records_per_source"],
        "identified_total": ml["records_before_dedup"],
        "duplicates_removed": ml["duplicates_removed"],
        "excluded_notices": ml["excluded_notices"],
        "screened": len(table),
    }
    p = prisma
    assert (
        p["identified_total"] - p["duplicates_removed"] - p["excluded_notices"] == p["screened"]
    ), "PRISMA counts do not add up: stop and look at merge_log.json"
    (config.SCREEN_DIR / "prisma_counts.json").write_text(json.dumps(prisma, indent=2), encoding="utf-8")
    print(
        f"{p['identified_total']} identified - {p['duplicates_removed']} duplicates - "
        f"{p['excluded_notices']} notices = {p['screened']} to screen"
        f"\n-> {config.SCREEN_DIR}"
    )
    return prisma
