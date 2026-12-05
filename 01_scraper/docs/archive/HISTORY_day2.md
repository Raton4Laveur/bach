you'll find the plan and history as .md in the project root. currently pubmed, epmc and openalex are barely even working right and most of the sources have not even been implemented. still the project has horrible structure since all of the code is just one script. structure the project nicely and split up the progress.py into more scripts to get a better overview of what is actually broken. you can disregard the prototype subfolder, since it only has a script that works solely for pubmed. Lastly i want you to write an actual PLAN.md so that multiple agents can work on this project. do that well and i'll supply you with a local worker ai

Restructure
The monolith scrappy/combined/progress.py (~790 lines) is now the package scrappy/lit_search/:

Area	Files
Query / blocks
query.py
HTTP + rate limits
http.py
Schema + normalisation
records.py
Dedup
merge.py
PubMed
sources/pubmed.py
Europe PMC
sources/epmc.py
OpenAlex
sources/openalex.py
Orchestration
commands/search.py
Debugging
commands/diagnose.py
Unpaywall
commands/unpaywall.py
CLI
cli.py
Run from project root (recommended):


pip install -r scrappy/requirements.txt
python lit_search.py search
python lit_search.py diagnose
python lit_search.py diagnose-terms
Alternatives: python -m lit_search from scrappy/, or the thin shim scrappy/combined/progress.py.
Added lit_search.py at the root, scrappy/requirements.txt, and .gitignore for .env.

PLAN.md
PLAN.md is rewritten for multi-agent work: repo map, per-source status (what works vs broken), evidence from your last runs, parallel streams A–F with file ownership and acceptance criteria, env/output contracts, and coordination rules (especially OpenAlex budget).

What’s broken (unchanged logic, clearer ownership)
Europe PMC — fix in Stream A → query.py / sources/epmc.py; diagnose shows ~688 vs ~13.5k PubMed.
OpenAlex — Stream B → boolean operator limits + budget; retrieval mostly works but is noisy and expensive.
PubMed — Stream C → works; optional wildcard validation.
Unpaywall, Crossref, Semantic Scholar, institution imports — documented as not done / partial in the plan.
scrappy/prototype/ is out of scope as requested.

If you spin up local workers, point each at a stream ID in PLAN.md (A = EPMC is the highest-impact first task). I can add offline pytest mocks (Stream E) next so agents can refactor without burning API quota.



I rebuilt the PsycINFO, Embase, Scopus and Web of Science additions to fit your package, and they pass my offline tests. lit_search_update.zip holds only the new and changed files, and you extract it into your scrappy/ folder so the paths line up (lit_search/... and tests/...). All files use your CRLF line endings.

What I added

File	Role
lit_search/importers.py (new)	Parsers for RIS, Scopus CSV and Web of Science tab-delimited exports, with format detection
lit_search/commands/importer.py (new)	import command
lit_search/commands/merge.py (new)	merge command, plus the shared load_raw and write_merged helpers
lit_search/commands/queries.py (new)	queries command, which also saves the strings to 01_search/queries/*.txt
tests/test_import_merge.py (new)	7 tests, no network
query.py	Translators for Scopus, Web of Science, Ovid, EBSCO and Embase.com, next to your q_* builders
config.py	MANUAL_SOURCES, and PRIORITY now includes the new databases
merge.py	Sources not listed in PRIORITY are kept instead of silently dropped
cli.py	The queries, import and merge subcommands, plus a --query-file option

The workflow

python lit_search.py queries
python lit_search.py import --source scopus --query-file 01_search/queries/scopus.txt exports/scopus_*.csv
python lit_search.py merge --exclude epmc

--query-file avoids PowerShell’s trouble with quotes inside the query. import expands the wildcards itself and also looks relative to the project root.

Two behavior changes in your code

search.run now merges every raw_*.csv in 01_search/: before, it merged only the sources from that run, so a later API run would have overwritten the merged table and dropped your imported PsycINFO, Embase, Scopus and Web of Science records. I kept the search_log.json keys as they were and added files_merged. If your test_openalex_workflow.py asserts on the exact merged contents of a run, check it, since I can’t see that file. It reads config.SEARCH_DIR when it runs, so your _mock_openalex redirect still works.
One-word fix in search.py: mkdir(exist_ok=True) became mkdir(parents=True, exist_ok=True). The mock workflow crashed on a fresh checkout without it, because 01_search/ didn’t exist yet.

What I tested: the 7 new tests pass, search --mock-openalex still runs (including its 429 handling), and queries, import and merge ran through the real CLI. pytest isn’t installed in my sandbox, so I ran the tests through a small stand-in runner. Please run pytest tests/test_import_merge.py once on your side.

Not tested: real exports from the platforms. I only used small fake files in each format, so the first real import is the real test. If a file reports “unrecognised format”, send me its first few lines.