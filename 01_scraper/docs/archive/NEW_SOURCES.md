# New sources: DOAJ, OpenAIRE, OSF (PsyArXiv) + OpenCitations citation chasing

Unzip over your project so that `scrappy/` merges with the existing `scrappy/` folder.
No new dependencies (only `requests`, already in requirements.txt).

## What changed
New files: `lit_search/query_extra.py`, `sources/doaj.py`, `sources/openaire.py`,
`sources/osf.py`, `commands/citations.py`, `tests/test_new_sources.py`.
Edited (small, additive): `config.py`, `sources/__init__.py`, `cli.py`.
`query.py` is NOT touched; the new translators import your concept blocks from it.

## Optional .env entries (all free)
    OPENAIRE_TOKEN=            # https://develop.openaire.eu/personal-token (valid ~1 hour)
    # or, for a long-lived setup:
    OPENAIRE_CLIENT_ID=
    OPENAIRE_CLIENT_SECRET=
    OSF_TOKEN=                 # https://osf.io/settings/tokens
    OPENCITATIONS_TOKEN=       # https://opencitations.net/accesstoken (optional)

## Usage
    python lit_search.py search                         # now runs all six API sources
    python lit_search.py search --sources doaj openaire osf
    python lit_search.py citations --input 01_search/included.csv
    python lit_search.py citations --input 01_search/included.csv --resolve --as-raw
    python lit_search.py merge --exclude citations      # keep citation hits out of the main table

## Behaviour to know about
* DOAJ: no key. Falls back to fewer AND-ed blocks if the URL is refused (logged in search_log.json).
* OpenAIRE: unauthenticated = 60 requests/hour, authenticated = 7,200/hour. Without a token the
  adapter SKIPS (downloads nothing) when the result set would not fit.
* OSF: no reliable keyword search, so the PsyArXiv listing is harvested and filtered locally with
  the same five blocks (title + abstract). Needs OSF_TOKEN for a full run. Authors are not
  available from the listing, so that column is empty. Add providers in config.OSF_PROVIDERS.
* citations: seeds should be your INCLUDED studies. Output is `01_search/citation_chasing.csv`
  (+ `citation_chasing_log.json`) and does not touch the merged table unless you pass --as-raw.
* The adapters were verified against current API docs and tested offline with mocked responses;
  none was run against the live services. First live run: check `search_log.json`.
