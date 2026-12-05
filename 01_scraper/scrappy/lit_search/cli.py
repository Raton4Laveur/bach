import argparse
import os
import signal

from lit_search import calibrate, config
from lit_search.commands import (
    citations,
    diagnose,
    enrich,
    importer,
    keys,
    portal,
    queries,
    screen_export,
    search,
    seeds_cmd,
    status,
    unpaywall,
    validate,
)
from lit_search.commands import merge as merge_cmd
from lit_search.env import bootstrap

DOC = """
Multi-source literature search -> one merged, deduplicated table per run.

Sources with an API (search command; default set in config.DEFAULT_SOURCES):
  pubmed, epmc, doaj, openaire (OpenAIRE token refreshes itself), osf (PsyArXiv),
  scopus (SCOPUS_API_KEY), ctgov (ClinicalTrials.gov, no key), openalex (runs last; supplementary)
Databases without an API (export from the platform, then import):
  psycinfo, embase, cinahl, central, scopus, wos, ictrp (WHO trial portal: export XML/CSV)

Typical order (run from the project root):
  python run.py keys                  # which keys exist, when they expire
  python run.py queries               # queries per database, saved to 01_search/queries/
  python run.py search                # new run folder 01_search/runs/<date>/ ; add --no-cache to force fresh calls
  python run.py import --source psycinfo --query-file 01_search/queries/ebsco_psycinfo.txt exports/psy_*.ris
  python run.py merge                 # dedupe + English filter, from the run's manifest only
  python run.py validate --items known_items.csv
  python run.py enrich --input 01_search/runs/<date>/merged_deduped.csv
  python run.py screen-export         # 02_screen/screening.csv + RIS + prisma_counts.json
  python run.py citations --input included.csv     # OpenAlex, batched
Search terms (you only edit the few SEED words; synonyms are gathered automatically):
  python run.py seeds list|edit|set|add|remove|order|required|threshold   # search_seeds.json: blocks, priority, min_blocks
      seeds add --block wellbeing mood stress      add a block / add words   |  seeds remove --block satisfaction   delete a block
      seeds remove --block couple dyad             delete one word           |  seeds order couple online ...      set the priority
  python run.py calibrate                        # how many blocks must a paper match? measured against your target size
  python run.py expand [--refresh]              # Datamuse: word forms + synonyms, ranked, cached
  Each source then gets the largest query it accepts (queryplan.py); what did not fit is applied locally.
Browser databases (record once, replay with the generated query):
  python run.py portal login|record|run|check --platform psycinfo|embase|cinahl|central|wos|ictrp
Other: status (writes docs/STATUS.md), diagnose, diagnose-terms, unpaywall, archive-legacy

OpenAlex has a paid request budget. Tests and agents use the offline mock only:
  pytest scrappy/tests        python run.py search --mock-openalex
"""


def _hard_exit(*_):
    print("\nInterrupted. Every batch that finished is saved in 01_search/state/: run the same command again and it continues "
          "(add --fresh to start over).")
    os._exit(130)


def build_parser():
    ap = argparse.ArgumentParser(description=DOC, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--no-cache", action="store_true", help="ignore and do not write the HTTP cache")
    sub = ap.add_subparsers(dest="cmd")

    s = sub.add_parser("search")
    s.add_argument("--sources", nargs="+", default=list(config.DEFAULT_SOURCES), choices=config.ALL_SOURCES)
    s.add_argument("--yes", action="store_true", help="do not offer to edit the seed terms first")
    s.add_argument("--fresh", action="store_true", help="forget unfinished work of an earlier search instead of continuing it")
    s.add_argument("--append", action="store_true", help="add to the latest run instead of starting a new one")
    s.add_argument("--run", dest="run_name", help="write into this existing run folder")
    s.add_argument("--openalex-all-fields", action="store_true",
                   help="do not restrict OpenAlex to medicine/nursing/psychology/health professions")
    s.add_argument("--mock-openalex", action="store_true",
                   help="intercept api.openalex.org (no quota); writes 01_search/_mock_openalex/")

    sub.add_parser("diagnose", help="hit counts per block combination (PubMed, Europe PMC)")
    sub.add_parser("diagnose-terms", help="per-term hit counts, PubMed vs Europe PMC")
    sub.add_parser("queries", help="queries for every database, saved to 01_search/queries/")
    sub.add_parser("status", help="write docs/STATUS.md from the newest run")
    sub.add_parser("archive-legacy", help="move v1 raw_*.csv / merged files into 01_search/archive_2026-10/")

    k = sub.add_parser("keys", help="which API keys are set / expire")
    k.add_argument("--live", action="store_true", help="also test each key with one request")

    i = sub.add_parser("import", help="import export files from a database without an API")
    i.add_argument("--source", required=True, choices=config.MANUAL_SOURCES)
    i.add_argument("--query", default="", help="the exact search string you ran (for PRISMA)")
    i.add_argument("--query-file", help="text file with that string")
    i.add_argument("--run", dest="run_name")
    i.add_argument("files", nargs="+", help="export files; wildcards are expanded here")

    m = sub.add_parser("merge", help="merge the raw files listed in a run's manifest")
    m.add_argument("--exclude", nargs="*", default=[], help="sources to leave out, e.g. epmc")
    m.add_argument("--run", dest="run_name")

    v = sub.add_parser("validate", help="known-item recall per source")
    v.add_argument("--items", required=True, help="CSV with doi / pmid / title of papers you know are eligible")
    v.add_argument("--run", dest="run_name")

    e = sub.add_parser("enrich", help="fill missing abstract/language/year from OpenAlex (50 DOIs per request)")
    e.add_argument("--input", required=True)
    e.add_argument("--output")

    x = sub.add_parser("screen-export", help="screening.csv, RIS and PRISMA counts")
    x.add_argument("--input")
    x.add_argument("--run", dest="run_name")

    u = sub.add_parser("unpaywall")
    u.add_argument("--input", default=None)

    cc = sub.add_parser("citations", help="citation chasing (works the seeds cite / that cite the seeds)")
    cc.add_argument("--input", default=None, help="CSV with doi/pmid: the seed papers (ideally included studies)")
    cc.add_argument("--engine", choices=("openalex", "opencitations"), default="openalex")
    cc.add_argument("--direction", choices=("both", "backward", "forward"), default="both")
    cc.add_argument("--min-seeds", type=int, default=1)
    cc.add_argument("--resolve", action="store_true", help="(opencitations engine) add title/abstract from Crossref")
    cc.add_argument("--as-raw", action="store_true", help="also write raw_citations.csv")
    cc.add_argument("--keep-known", action="store_true")
    cc.add_argument("--limit", type=int, default=0)
    cc.add_argument("--run", dest="run_name")

    sd = sub.add_parser("seeds", help="show / edit the few seed words per concept block")
    sd.add_argument("action", choices=("list", "edit", "set", "add", "remove", "order", "required", "threshold"), nargs="?", default="list")
    sd.add_argument("--block")
    sd.add_argument("words", nargs="*", help="seed words for set/add/remove; block names for order/required; a number or auto for threshold")

    cb = sub.add_parser("calibrate", help="measure PubMed and pick min_blocks so the collection lands inside the target size")
    cb.add_argument("--apply", action="store_true", help="save the chosen value as min_blocks in search_seeds.json")

    ex = sub.add_parser("expand", help="gather synonyms for the seeds automatically (Datamuse)")
    ex.add_argument("--refresh", action="store_true", help="ignore the cache and ask Datamuse again")
    ex.add_argument("--min-score", help="cut-off 0..1 for the automatic synonyms (saved); re-filters the cache, no network. 'default' resets")
    ex.add_argument("--show-rejected", action="store_true", help="also list the best rejected candidates with the reason")

    from lit_search.portal import PLATFORMS

    p = sub.add_parser("portal", help="browser automation for PsycINFO, Embase, CINAHL, CENTRAL, WoS, ICTRP (record once, replay)")
    p.add_argument("action", choices=("login", "record", "run", "check"))
    p.add_argument("--platform", choices=tuple(PLATFORMS) + ("all",), required=True, help="'all' = every platform that has a recording")
    p.add_argument("--dry-run", action="store_true", help="show the steps and the query, open no browser")
    p.add_argument("--combos", type=int, default=0, help="replay only the first N block combinations (default: all)")
    return ap


def _default_merged(run_name=None):
    from lit_search import runs

    return str(runs.get_run(run_name).path / "merged_deduped.csv")


def main(argv=None):
    bootstrap()
    config.refresh_from_env()
    signal.signal(signal.SIGINT, _hard_exit)
    args = build_parser().parse_args(argv)
    if args.no_cache:
        config.CACHE_ENABLED = False

    c = args.cmd
    if c == "queries":
        seeds_cmd.maybe_prompt()
        calibrate.ensure_k()
        queries.run()
    elif c == "import":
        query = args.query
        if args.query_file:
            qf = args.query_file if os.path.isfile(args.query_file) else str(config.PROJECT_ROOT / args.query_file)
            with open(qf, encoding="utf-8") as fh:
                query = fh.read().strip()
        importer.run(args.source, args.files, query, run_name=args.run_name)
    elif c == "merge":
        merge_cmd.run(args.exclude, run_name=args.run_name)
    elif c == "diagnose":
        diagnose.run_blocks()
    elif c == "diagnose-terms":
        diagnose.run_terms()
    elif c == "unpaywall":
        unpaywall.run(args.input or _default_merged())
    elif c == "citations":
        citations.run(
            args.input or _default_merged(args.run_name),
            direction=args.direction, min_seeds=args.min_seeds, do_resolve=args.resolve,
            as_raw=args.as_raw, keep_known=args.keep_known, limit=args.limit,
            engine=args.engine, run_name=args.run_name,
        )
    elif c == "validate":
        validate.run(args.items, run_name=args.run_name)
    elif c == "enrich":
        enrich.run(args.input, output=args.output)
    elif c == "screen-export":
        screen_export.run(args.input, run_name=args.run_name)
    elif c == "keys":
        keys.run(live=args.live)
    elif c == "status":
        status.run()
    elif c == "seeds":
        seeds_cmd.run_seeds(args.action, args.block, args.words)
    elif c == "calibrate":
        res = calibrate.run()
        calibrate.report(res)
        if args.apply:
            from lit_search import seeds

            seeds.set_threshold(res["chosen"])
            print(f"\nSaved: min_blocks = {res['chosen']} in {seeds.path()}")
    elif c == "expand":
        seeds_cmd.run_expand(args.refresh, args.min_score, args.show_rejected)
    elif c == "portal":
        if args.action == "run":
            calibrate.ensure_k()
        portal.dispatch(args.action, args.platform, args.dry_run, args.combos)
    elif c == "archive-legacy":
        from lit_search import runs

        moved = runs.archive_legacy()
        print(f"moved {len(moved)} files to 01_search/archive_2026-10/: {moved}" if moved else "nothing to archive")
    else:
        config.OPENALEX_RESTRICT = not getattr(args, "openalex_all_fields", False)
        mock = getattr(args, "mock_openalex", False) or os.environ.get("LIT_SEARCH_OPENALEX_MOCK", "").lower() in ("1", "true", "yes")
        if mock:
            from lit_search.testing.run_cli_mock import run_mocked_openalex_search

            run_mocked_openalex_search()
        else:
            seeds_cmd.maybe_prompt(assume_yes=getattr(args, "yes", False))
            calibrate.ensure_k()
            search.run(
                getattr(args, "sources", list(config.DEFAULT_SOURCES)),
                append=getattr(args, "append", False),
                run_name=getattr(args, "run_name", None),
                fresh=getattr(args, "fresh", False),
            )


if __name__ == "__main__":
    main()
