import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

from lit_search import config, http, query, runs
from lit_search.commands import merge as merge_cmd
from lit_search.http import Skip, log
from lit_search.io import write_csv
from lit_search.records import FIELDS
from lit_search.sources import ADAPTERS


def _timed(fn):
    t0 = time.monotonic()
    recs, meta = fn()
    return recs, meta, round(time.monotonic() - t0, 1)


def run(sources, append=False, run_name=None, fresh=False):
    """Run API adapters into a new run folder (or, with append / run_name, into an existing one).

    Unfinished work of an earlier search (a crash, Ctrl-C, an empty daily budget) is continued automatically
    when the terms are the same; fresh=True throws it away first (see ledger.py)."""
    if "pubmed" in sources:
        config.require_email()
    if fresh:
        from lit_search import ledger

        ledger.clear_all()
    http.reset_stats()
    by_source, metas = {}, {}
    with ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futs = {pool.submit(_timed, ADAPTERS[s]): s for s in sources}
        for f in as_completed(futs):
            s = futs[f]
            try:
                recs, meta, secs = f.result()
            except Skip as e:
                log(s, f"SKIPPED: {e}")
                metas[s] = {"skipped": str(e)}
                continue
            except Exception as e:
                log(s, f"FAILED: {e}")
                metas[s] = {"error": str(e)}
                continue
            meta["seconds"] = secs
            by_source[s], metas[s] = recs, meta
            log(s, f"done: {len(recs)} records (reported hits: {meta['hits']}) in {secs}s")

    if not by_source:
        raise SystemExit("No source returned data.")
    run_ = runs.get_run(run_name, create=True) if (append or run_name) else runs.new_run()
    for s, recs in by_source.items():
        write_csv(run_.path / f"raw_{s}.csv", recs, FIELDS)
        run_.add_file(s, f"raw_{s}.csv", kind="api", records=len(recs), hits=metas[s].get("hits"))

    # Merge what the MANIFEST lists (this run's API files plus carried-over manual databases):
    # a later API run never drops PsycINFO/Embase/WoS records, and old runs never leak in.
    all_raw, used = merge_cmd.load_raw(run_)
    result = merge_cmd.build(all_raw)
    stats = merge_cmd.write_outputs(run_, result)
    with open(run_.path / "search_log.json", "w", encoding="utf-8") as f:
        json.dump(
            {
                "date_run": datetime.now(timezone.utc).isoformat(),
                "run": run_.name,
                "sources": metas,
                "files_merged": used,
                "http": http.snapshot_stats(),
                "terms": query.terms_snapshot(),
                **stats,
            },
            f,
            indent=2,
        )
    for s, m in metas.items():
        for a in m.get("refused_attempts", []):
            log(s, f"refused {a['operators']} operators: {a['error'][:120]}")
    unfinished = {s: m["incomplete"] for s, m in metas.items() if m.get("incomplete")}
    if unfinished:
        print("\nUNFINISHED (what was downloaded is saved; run the same `python run.py search` again to continue):")
        for s, why in unfinished.items():
            print(f"  {s}: {why}")
    print(f"Merged {used}")
    merge_cmd.report(run_, stats)
    return run_
