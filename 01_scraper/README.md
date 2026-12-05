# Literature search pipeline (v3)

Systematic review: effects of online couple interventions on individual health outcomes. Searches
many sources, builds each source's query from a few seed words, deduplicates, and writes one table.

## Folder layout

```
_BACHELORARBEIT/
    .env                  <- the .env that is read (secrets; never committed, never printed)
    01_scraper/           <- this project
        run.py  scrappy/  docs/  README.md  search_seeds.json  (created on first run)
        01_search/        <- results, created by the program (runs/<date>/, queries/, terms/)
        recordings/  .auth/  exports/   <- browser automation (see docs/PORTALS.md)
```

## Setup

```
pip install -r scrappy/requirements.txt -r scrappy/requirements-portal.txt
python -m playwright install chromium
python -m pytest -q
python run.py keys --live        # which keys exist / work (no secrets printed)
```

`.env` keys: see `.env.example`. WoS has no API key here; it is automated through the browser.

## The only manual step: seed words

`search_seeds.json` holds one list of seed words per concept block (created on first run):

```
online | couple | intervention | health | outcome (effect, outcome) | satisfaction
```

`python run.py seeds edit` prompts block by block (also offered before every `search` / `queries`).
The ORDER is the priority: if a source accepts only a short query, blocks are dropped from the END and
applied locally to title + abstract instead.

**How the blocks are combined: "at least k of the blocks".** AND of all six returns too few papers, OR returns too
many. `min_blocks` is the dial in between: a paper qualifies if it matches at least that many blocks (and every block in
`required`, if you list any). `min_blocks` = 6 is the strict AND, 1 is the OR. With the default `"auto"` the program
**measures PubMed** for every k (`python run.py calibrate`), estimates the total across all sources
(PubMed x `config.CALIBRATION_FACTOR`, 2.0) and picks the strictest k whose estimate is inside `target`
(default 10,000 to 100,000 citations). Fix a number yourself with `python run.py seeds threshold 5` (or edit `"min_blocks"` in `search_seeds.json`; `calibrate --apply` saves the chosen value; `seeds threshold auto` goes back to automatic).
Technically "at least 3 of 6" is a union of the 20 three-block ANDs; each source is searched once per combination
(most important blocks first) and the results are united and deduplicated. All synonyms are gathered automatically (Datamuse); nothing
is hand-written in the code. Each candidate is compared back to the seed (round trip) and cut off by a score:
`python run.py expand` shows what was accepted and why, `expand --min-score 0.2` re-filters instantly (no network),
`expand --show-rejected` lists the best rejected candidates, every candidate is in `01_search/terms/expanded.csv`.
Unwanted term: add it to `search_blocklist.txt`. A relevant rare word that gets filtered: add it as an extra seed.

## Editing the seeds (add or delete whole blocks)

```
python run.py seeds list                              # what is searched, in priority order
python run.py seeds add --block wellbeing mood stress # new block, or more words for an existing one
python run.py seeds remove --block satisfaction       # delete a whole block
python run.py seeds remove --block couple dyad        # delete single words
python run.py seeds order couple online               # priority: these first, the rest follow
python run.py seeds required couple                   # every paper must match this block (none = no requirement)
python run.py seeds threshold 5                       # how many blocks a paper must match
python run.py seeds edit                              # or answer prompts block by block
```
Or edit `search_seeds.json` directly (the file explains itself). Slips are forgiven: names are cleaned, a deleted block
that was `required` is dropped, `min_blocks` larger than the number of blocks means "all". Only NEW seed words are
sent to Datamuse; everything else is cached per word.

## Workflow

```
python run.py expand                  # synonyms for the seeds (cached in 01_search/terms/)
python run.py calibrate               # which min_blocks gives 100k to 1M citations? (measures PubMed; `search` does it automatically)
python run.py queries                 # the query for every database -> 01_search/queries/
python run.py search                  # API sources -> new run folder -> deduplicated table
python run.py portal run --platform all     # browser databases that have a recording (docs/PORTALS.md)
python run.py validate --items known_items.csv
python run.py screen-export
```

**Output:** `01_search/merged_deduped_latest.csv` (always the newest) and
`01_search/runs/<date>/merged_deduped.csv`. Both are already deduplicated (DOI, PMID, PMCID, trial id and
fuzzy title/year matching) and the program checks that no identifier occurs twice. Language is NOT
filtered: the `language` column is passed through for your own script.

## Large harvests: batches and resume

Sources with an operator limit (OpenAIRE: 4) are searched in many small BATCHES whose union is the full query: no term
and no block is dropped; seeds run first; the lowest-ranked synonyms are trimmed only if the total would exceed
`config.MAX_BATCHES` requests. Finished batches are saved in `01_search/state/<source>/`: if a search is interrupted, fails
partly or OpenAlex's daily budget runs out, run the SAME command again and it continues (`search --fresh` starts over).
`search` ends with an UNFINISHED list when something is left.

## How each source gets "the largest query it accepts"

OpenAIRE and DOAJ refuse long queries; the limit is read from the refusal ("Max allowed is 4") or discovered:
`search` sends a first query (seeds first, then best-ranked synonyms), and on a "too complex" answer
shrinks it by 40 % and retries, down to a single term. Blocks that did not fit are re-applied locally.
The accepted size is remembered in `01_search/query_limits.json`. Everything that was refused or applied
locally is in `search_log.json`.

## Where things are

| | |
|---|---|
| `docs/DECISIONS.md` | dated decision log = PRISMA-S appendix |
| `docs/PORTALS.md` | record-and-replay for PsycINFO, Embase, CINAHL, CENTRAL, WoS, ICTRP |
| `docs/PLAN.md`, `docs/IMPROVEMENTS.md` | plan and your improvement list, with status |
| `docs/STATUS.md` | generated by `python run.py status` |
| `docs/V3_CLEANUP.md` | files from v2 that are safe to delete |
| `docs/archive/` | old notes, unchanged |
