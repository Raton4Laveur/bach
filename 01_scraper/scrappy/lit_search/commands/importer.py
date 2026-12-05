import glob
import json
from datetime import datetime, timezone

from lit_search import config, runs
from lit_search.importers import parse_export
from lit_search.io import write_csv
from lit_search.records import FIELDS


def _expand(patterns):
    """Expand wildcards ourselves (PowerShell does not); fall back to the project root."""
    files = []
    for pat in patterns:
        hits = glob.glob(pat) or glob.glob(str(config.PROJECT_ROOT / pat))
        if not hits:
            raise SystemExit(f"No file matches: {pat}")
        files += hits
    return sorted(set(files))


def run(source, patterns, query="", run_name=None):
    """Load export files of one database into raw_<source>.csv of the current run.

    Pass ALL files of a database in one call: each import replaces that source's raw file.
    """
    files = _expand(patterns)
    recs = []
    for f in files:
        got = parse_export(f, source)
        print(f"  {f}: {len(got)} records")
        recs += got
    run_ = runs.get_run(run_name, create=True)
    write_csv(run_.path / f"raw_{source}.csv", recs, FIELDS)
    run_.add_file(source, f"raw_{source}.csv", kind="manual", records=len(recs))

    n_abs = sum(1 for r in recs if r["abstract"])
    n_doi = sum(1 for r in recs if r["doi"])
    print(f"{source}: {len(recs)} records ({n_abs} with abstract, {n_doi} with DOI) -> {run_.name}/raw_{source}.csv")
    if recs and n_abs < 0.5 * len(recs):
        print("WARNING: under half the records have an abstract. Re-export with abstracts included.")
    if not query:
        print("NOTE: no --query/--query-file given. PRISMA needs the exact string you ran.")

    log_path = run_.path / "manual_searches.json"
    entries = json.loads(log_path.read_text(encoding="utf-8")) if log_path.exists() else []
    entries = [e for e in entries if e["source"] != source]
    entries.append(
        {
            "source": source,
            "imported_on": datetime.now(timezone.utc).isoformat(),
            "files": files,
            "records": len(recs),
            "query": query,
        }
    )
    log_path.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    print("Now run:  python run.py merge")
