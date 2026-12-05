scrappy_new_sources.zip has everything for DOAJ, OpenAIRE, OSF/PsyArXiv and OpenCitations. Extract it over your project folder so its scrappy/ merges with yours. It needs no new dependencies. I applied it to a fresh copy of your original and it works, but I could only test it against mocked responses. None of it has touched the live APIs.

What’s in it
New files: query_extra.py, sources/doaj.py, sources/openaire.py, sources/osf.py, commands/citations.py and tests/test_new_sources.py.
Edited files: config.py, sources/__init__.py and cli.py, with small additive changes that keep your CRLF line endings.
query.py is untouched. The new translators import your concept blocks from it, so editing a term list there still updates every source.
NEW_SOURCES.md in the zip root has setup notes and the optional .env entries.
How each one behaves
DOAJ: works with no key. If DOAJ refuses the long query URL, the adapter retries with fewer AND-ed blocks and records which blocks it used in search_log.json. Query sizes are only about 2 KB, so I don’t expect this to trigger.
OpenAIRE: unauthenticated access allows only 60 requests/hour. Without a token it skips before downloading anything if the results wouldn’t fit, rather than giving you a silently partial set. A free OPENAIRE_TOKEN (or a client ID and secret) in .env lifts the limit to 7,200/hour.
OSF/PsyArXiv: I couldn’t confirm a dependable free-text search on OSF, so it downloads the PsyArXiv preprint list and filters it locally with your same five blocks. That is reproducible, and the log records how many preprints were screened. A full run needs a free OSF_TOKEN, and the author column is empty for OSF records. If you also want sociology or family-studies preprints, add socarxiv to OSF_PROVIDERS in config.py.
Citation chasing: python lit_search.py citations --input <your included studies> finds works your included studies cite and works that cite them. It writes 01_search/citation_chasing.csv and leaves your merged table alone unless you add --resolve --as-raw.

Running search now includes all three new sources by default. Pass --sources to pick specific ones.

Test results

All 29 new tests pass, and your 10 OpenAlex tests still pass. One of your older tests, test_queries_are_balanced_and_saved, fails, but it fails identically on your original project. It expects the Ovid query to end in 4. 1 and 2 and 3, which looks out of date after your recent query.py edits. I left it alone.

I’d check search_log.json after your first live run, especially the DOAJ and OpenAIRE hit counts, since query syntax is the part I couldn’t verify against the live services.