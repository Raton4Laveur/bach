import csv
import json
import shutil
import sys
from datetime import datetime, timezone

from lit_search import config, runs
from lit_search.io import write_csv
from lit_search.merge import STRONG, is_notice, merge
from lit_search.records import FIELDS

# Some sources (DOAJ/OpenAIRE) have very long abstracts; raise CSV field limit.
csv.field_size_limit(sys.maxsize)

OUT_FIELDS = FIELDS[1:]  # the merged table has no single `source` column, only `sources`
LATEST = "merged_deduped_latest.csv"  # stable name in 01_search/: always the newest deduplicated table


def read_raw_csv(path, name):
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    for r in rows:
        for k in FIELDS:
            r.setdefault(k, "")
            if r[k] is None:
                r[k] = ""
        r["source"] = r["source"] or name
    return rows


def load_raw(run=None, exclude=()):
    """Read ONLY the raw files listed in the run's manifest. Returns ({source: rows}, [files])."""
    run = run or runs.get_run()
    by_source, used = {}, []
    for source, path in run.files(exclude).items():
        if not path.is_file():
            raise SystemExit(
                f"manifest of run {run.name} lists {source} -> {path}, but that file is missing. "
                "Restore it or re-import that source."
            )
        by_source[source] = read_raw_csv(path, source)
        used.append(run.manifest["files"][source]["file"])
    for source in exclude:
        if source in run.manifest["files"]:
            print(f"  skipping {source} (excluded)")
    return by_source, used


def residual_duplicates(rows):
    """Strong identifiers that still appear on more than one row of the finished table.

    Merging guarantees none, EXCEPT where two records shared an identifier but contradicted each
    other (different DOIs and unrelated titles): those joins are refused on purpose and reported.
    """
    seen, dup = {}, []
    for i, r in enumerate(rows):
        for k in STRONG:
            v = (r.get(k) or "").strip()
            if not v:
                continue
            if (k, v) in seen and seen[(k, v)] != i:
                dup.append(f"{k}={v}")
            seen.setdefault((k, v), i)
    return sorted(set(dup))


def build(by_source):
    """Dedupe and move correction/retraction notices out. Returns the table plus every count."""
    dedupe = {}
    merged = merge(by_source, dedupe)
    notices = [m for m in merged if is_notice(m)]
    table = [m for m in merged if not is_notice(m)]
    identified = sum(len(v) for v in by_source.values())
    stats = {
        "records_per_source": {s: len(v) for s, v in by_source.items()},
        "records_before_dedup": identified,
        "records_after_dedup": len(merged),
        "duplicates_removed": identified - len(merged),
        "excluded_notices": len(notices),
        "screened": len(table),
        "found_only_by_source": {s: sum(1 for m in table if m["sources"] == s) for s in by_source},
        "residual_duplicate_keys": residual_duplicates(table),
        "dedupe": dedupe,
    }
    return {"table": table, "excluded_notices": notices, "stats": stats}


def write_outputs(run, result):
    """merged_deduped.csv + excluded_notices.csv in the run folder, plus the stable latest copy."""
    write_csv(run.path / "merged_deduped.csv", result["table"], OUT_FIELDS)
    write_csv(run.path / "excluded_notices.csv", result["excluded_notices"], OUT_FIELDS)
    config.SEARCH_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(run.path / "merged_deduped.csv", config.SEARCH_DIR / LATEST)
    return result["stats"]


def report(run_, stats):
    print(
        f"\nRun {run_.name}: {stats['records_before_dedup']} raw -> {stats['records_after_dedup']} unique papers "
        f"-> {stats['screened']} in the deduplicated table ({stats['excluded_notices']} correction/retraction notices moved out).\n"
        f"Per source: {stats['records_per_source']}\n"
        f"Found only by one source: {stats['found_only_by_source']}\n"
        f"Deduplicated table: {run_.path / 'merged_deduped.csv'}\n"
        f"Same file, stable name: {config.SEARCH_DIR / LATEST}"
    )
    if stats["residual_duplicate_keys"]:
        print(
            f"NOTE: {len(stats['residual_duplicate_keys'])} identifiers occur on more than one row because the records "
            "contradict each other (see merge_log.json -> dedupe -> refused_examples)."
        )
    elif stats["dedupe"]["refused_joins"] == 0:
        print("Check passed: no identifier (DOI, PMID, PMCID, trial id) occurs twice in the table.")


def run(exclude=(), run_name=None):
    """`merge` command: combine the raw files of one run into the deduplicated table."""
    run_ = runs.get_run(run_name)
    by_source, used = load_raw(run_, exclude)
    if not by_source:
        raise SystemExit(f"The manifest of run {run_.name} lists no raw files.")
    result = build(by_source)
    stats = write_outputs(run_, result)
    log = {
        "merged_on": datetime.now(timezone.utc).isoformat(),
        "run": run_.name,
        "files_used": used,
        "excluded": list(exclude),
        **stats,
    }
    (run_.path / "merge_log.json").write_text(json.dumps(log, indent=2), encoding="utf-8")
    report(run_, stats)
    return stats
