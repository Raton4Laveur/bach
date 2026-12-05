# Systematic review pipeline — agent coordination plan

**Thesis:** Effects of online couple interventions on **individual** health outcomes (not only relationship outcomes).  
**Stage in repo:** Stage 1 — multi-database literature **search**, deduplication, and PRISMA-traceable logging. Stages 2–4 are outlined but not implemented here.

**Last known good run:** `01_search/search_log.json` (2025-10-15) — see [Status by source](#status-by-source).

---

## How to run (human or agent)

From **project root** (`_BACHELORARBEIT/`):

```powershell
pip install -r scrappy/requirements.txt
python lit_search.py search                    # all sources
python lit_search.py search --sources pubmed   # one source
python lit_search.py diagnose                  # block-level hit counts
python lit_search.py diagnose-terms            # per-term EPMC vs PubMed
python lit_search.py unpaywall --input 01_search/merged_deduped.csv
```

**Working directory must be project root** so outputs land in `01_search/`.

**Environment** (`.env` in `scrappy/` or project root — never commit):

| Variable | Required for | Notes |
|----------|--------------|--------|
| `NCBI_API_KEY` | PubMed speed | Optional; ~3 vs ~10 req/s |
| `OPENALEX_API_KEY` | OpenAlex | Required for serious use; ~$1/day search budget |
| `CONTACT_EMAIL` | NCBI, Unpaywall | Polite pool / API policy |

Session notes and debugging history: `HISTORY_day1.md`. Informal thesis blurb: `SKETCHPAD.md`.  
**Ignore** `scrappy/prototype/` (PubMed-only spike; not part of this pipeline).

---

## Repository layout

```
_BACHELORARBEIT/
  lit_search.py              # CLI entry (project root)
  PLAN.md                    # this file
  HISTORY_day1.md
  01_search/                 # outputs: raw_*.csv, merged_deduped.csv, search_log.json
  02_screen/                 # (empty) title/abstract decisions
  03_extract/                # (empty) PDFs, structured extraction
  04_analysis/               # (empty) effect sizes, R/metafor
  scrappy/
    requirements.txt
    .env                       # gitignored
    lit_search/                # **main Python package**
      cli.py                   # argparse
      config.py                # paths, API constants
      env.py                   # load_dotenv
      query.py                 # concept blocks + q_pubmed / q_epmc / q_openalex
      http.py                  # Client, RateLimiter, retries
      records.py               # CSV schema, normalisation helpers
      merge.py                 # dedup across sources
      io.py
      sources/
        pubmed.py              # adapter: search + parse
        epmc.py                # adapter (broken query translation)
        openalex.py            # adapter (boolean operator limits)
      commands/
        search.py              # orchestration + search_log.json
        diagnose.py            # diagnose + diagnose-terms
        unpaywall.py           # post-search OA links (not search)
    combined/
      progress.py              # thin shim → lit_search.cli (deprecated)
    prototype/                 # OUT OF SCOPE
```

**Design rule:** One source = one file under `sources/`. Query strings live only in `query.py` (plus source-specific fetch logic in `sources/*.py`). Do not add new monolith scripts.

---

## Status by source

| Source | Module | Search implemented? | Retrieval | Main problem |
|--------|--------|---------------------|-----------|--------------|
| **PubMed** | `sources/pubmed.py` | Yes | ~13.5k hits, full retrieve | Possible precision issue: quoted wildcards in `[tiab]` may be literal `couple*` not stemmed (verify against PubMed UI) |
| **Europe PMC** | `sources/epmc.py` | Yes | 688 records | **Query translation broken** for couple/online blocks — counts collapse vs PubMed (see diagnose output in `HISTORY_day1.md`) |
| **OpenAlex** | `sources/openalex.py` | Yes | ~39.7k / ~39.9k hits | **Broad boolean limit** (>5 operators → 429 / throttling); many records only on OpenAlex (~28k unique in last merge); precision vs recall tradeoff |
| **Unpaywall** | `commands/unpaywall.py` | N/A (DOI lookup) | Command exists | Run on **screened** set only (100k/day) |
| **Crossref** | — | **No** | — | Not suitable for Boolean abstract search; metadata enrichment only if needed later |
| **Semantic Scholar** | — | **No** | — | Optional supplementary metadata |
| **PsycINFO / WoS / Scopus / Embase** | — | **No** | — | No free API — institution export → import pipeline **not built** |

**Merge:** `merge.py` — union by DOI, PMID, PMCID, normalised title (≥30 chars). Priority for field fill: pubmed → epmc → openalex.

---

## Evidence: what is broken (do not re-litigate without new data)

### Europe PMC

`python lit_search.py diagnose` (2025-10-15):

| blocks | pubmed | epmc | epmc+SRC:MED |
|--------|--------|------|---------------|
| online | 756010 | 131294 | 124345 |
| couple | 895532 | 78713 | 73792 |
| **online+couple+intervention** | **13510** | **688** | **667** |

PubMed full query ≈13.5k; EPMC ≈688 — **not a pagination bug** (retrieved = hits). Suspects: `TITLE_ABS:` wildcard syntax, `MESH:"..."` mapping, and/or `PUB_TYPE` vs Europe PMC pub type fields. **`diagnose-terms`** is the next tool to run after any `query.py` change.

**Acceptance:** EPMC hit count for full triple block within ~±20% of PubMed (EPMC may be slightly higher because it is broader than MEDLINE alone).

### OpenAlex

Server message (see `HISTORY_day1.md`): queries with **>5 boolean operators** are heavily rate-limited (`broad_boolean_query`). Current query expands to **35 operators**. Workarounds to explore (separate tasks):

1. **Query splitting** — run sub-queries (e.g. per online term × fixed couple+intervention block), dedupe in merge (watch daily **search** budget: ~$0.001/call).
2. **Fewer OR arms** — shorten synonym lists with librarian input.
3. **Post-filter** — narrower OpenAlex filter + Python/meSH filter on results (document sensitivity loss).

**Acceptance:** Full retrieval without `incomplete_years` in `search_log.json`, OR documented intentional subset with PRISMA-noted limits.

### PubMed

Functionally complete for current query. Open question: wildcard semantics in quoted `[tiab]` strings — compare a few PMIDs against PubMed web search.

**Acceptance:** `missing_pmids` empty; `hits_not_reached_by_date_slices` = 0 (already true in last log).

---

## Parallel work streams (assign one agent per stream)

Use Git branches or explicit “owner” in chat. **Before closing a stream:** run the relevant command, paste key numbers into PR/commit or `HISTORY_*.md`, update the status table above if behaviour changed.

### Stream A — Europe PMC query fix (high priority)

- **Owns:** `lit_search/query.py` (EPMC parts only), optionally `sources/epmc.py` if syntax needs different encoding
- **Does not touch:** PubMed/OpenAlex adapters unless shared term lists change (then coordinate)
- **Steps:**
  1. Run `python lit_search.py diagnose-terms` → save output to `01_search/diagnose_terms_YYYYMMDD.txt`
  2. Fix EPMC syntax using [Europe PMC search docs](https://europepmc.org/Help#search)
  3. Re-run `diagnose` until couple and online blocks align with PubMed order-of-magnitude
  4. `python lit_search.py search --sources epmc` → verify `hits` ≈ `retrieved`
- **Done when:** Acceptance row for EPMC in [Evidence](#evidence-what-is-broken-do-not-re-litigate-without-new-data) passes

### Stream B — OpenAlex retrieval strategy

- **Owns:** `lit_search/sources/openalex.py`, `lit_search/query.py` (OpenAlex expand map), `config.py` (rates/workers)
- **Constraints:** Do **not** burn daily budget on repeated full runs; test with `--sources openalex` and one year slice first
- **Steps:**
  1. Read OpenAlex error body on 429 (already logged in `http.py`)
  2. Implement query splitting OR operator reduction; document cost estimate via `/rate-limit`
  3. Compare precision: sample 50 records found **only** by OpenAlex vs PubMed
- **Done when:** Stable full pull OR documented partial strategy approved for PRISMA

### Stream C — PubMed query validation (lower priority)

- **Owns:** `sources/pubmed.py`, `query.py` (PubMed blocks)
- **Steps:** Validate wildcards; compare hit count to manual PubMed search string; adjust if needed
- **Done when:** Documented PubMed query string matches librarian-approved strategy

### Stream D — New sources & imports

- **Owns:** new files under `sources/`, extend `ADAPTERS` in `sources/__init__.py`, `cli.py` choices
- **Tasks (pick one per agent):**
  - **D1:** RIS/CSV import for institution databases → normalise to `records.FIELDS` → append to merge
  - **D2:** Crossref DOI metadata backfill (no search)
  - **D3:** Semantic Scholar search (if API key available)
- **Done when:** New source appears in `search_log.json` with query + hits + retrieved

### Stream E — Pipeline hardening (anytime)

- **Owns:** `http.py`, `commands/search.py`, tests
- **Ideas:** unit tests with mocked HTTP (no live API in CI); `pyproject.toml`; validate CSV schema; dry-run mode
- **Done when:** `pytest` passes offline for parsers + merge

### Stream F — Stage 2+ scaffolding (after search stable)

- **Owns:** `02_screen/`, `03_extract/`, `04_analysis/` — new packages ok
- **Not started:** ASReview/Rayyan export format; GROBID extraction; Pydantic extraction schema; R `metafor` bridge
- **Done when:** Separate section added to this PLAN with its own streams

---

## Shared query model (all agents must respect)

Three AND blocks (defined in `query.py`):

1. **Online** — delivery mode synonyms + MeSH (PubMed/EPMC)
2. **Couple** — dyadic/partner terms + MeSH
3. **Intervention** — therapy/trial terms + publication type RCT (PubMed/EPMC)

OpenAlex: no wildcards — use `OPENALEX_EXPAND`.  
**Any change to term lists** requires re-running **both** `diagnose` and `diagnose-terms` and updating PRISMA search appendix text (human thesis task).

---

## Outputs contract (`01_search/`)

| File | Purpose |
|------|---------|
| `raw_<source>.csv` | Per-source rows before merge; PRISMA “records identified” by database |
| `merged_deduped.csv` | Deduped corpus for screening |
| `search_log.json` | Queries, hits, retrieved, skips/errors, overlap stats |

Do not delete raw files when merge logic changes — they allow reproducing counts.

---

## Agent coordination rules

1. **One OpenAlex full run per UTC day** unless budget check says otherwise.
2. **EPMC/PubMed diagnose** is cheap — run after every `query.py` edit.
3. **No scraping** publisher sites or Google Scholar (ToS + blocks).
4. **Secrets** only in `.env`; never commit keys.
5. **Conflicts:** `query.py` is shared — serialise Stream A/B/C changes or merge carefully.
6. **Reporting progress:** append dated snippet to `HISTORY_dayN.md` or commit message with diagnose table.
7. **Entry point:** always `python lit_search.py` from project root — not `scrappy/combined/progress.py` except legacy.

---

## Thesis pipeline (later stages — not in repo yet)

| Stage | Folder | Goal |
|-------|--------|------|
| 1 Search | `01_search/` | **Current focus** |
| 2 Screen | `02_screen/` | Title/abstract inclusion; human (+ optional LLM assist) |
| 3 Extract | `03_extract/` | PDF → structured fields + verbatim quotes |
| 4 Analysis | `04_analysis/` | Effect sizes, multilevel meta-analysis (likely R `metafor`) |

Data model target: one row per effect size (`study_id`, `effect_id`), raw vs derived columns traceable.

---

## Quick module map (“where is X?”)

| Concern | File |
|---------|------|
| Boolean strings | `scrappy/lit_search/query.py` |
| HTTP retries / 429 | `scrappy/lit_search/http.py` |
| CSV columns | `scrappy/lit_search/records.py` |
| Dedup logic | `scrappy/lit_search/merge.py` |
| Run all sources | `scrappy/lit_search/commands/search.py` |
| Debug hit counts | `scrappy/lit_search/commands/diagnose.py` |
| PubMed date slicing | `scrappy/lit_search/sources/pubmed.py` |
| EPMC cursor paging | `scrappy/lit_search/sources/epmc.py` |
| OpenAlex year slices | `scrappy/lit_search/sources/openalex.py` |

