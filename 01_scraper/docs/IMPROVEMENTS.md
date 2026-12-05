# Improvements (from the author's list) and their state

| Request | State | Where |
|---|---|---|
| Datamuse synonyms as part of the code, so terms are easy to change | **done** | `python run.py synonyms --blocks couple` writes suggestions to CSV; you mark `approved`; `synonyms --apply` writes `terms_extra.json` and logs to `docs/DECISIONS.md`. `terms list/add/remove` edits terms directly. Datamuse is a general thesaurus and noisy, so nothing is applied without approval |
| API key expiry / no refresh cycle (OpenAIRE) | **done** | `auth.py`: reads the JWT expiry, refreshes before it runs out, retries once after HTTP 401, re-reads `.env` on refresh. `python run.py keys` shows what is set and when it expires (`--live` tests the keys) |
| Automate the query-based searches (Playwright, Kubernetes, Ivanti) | **partly** | Portal base (T11) is built and tested offline. The PsycINFO driver needs your recording (H1). Kubernetes/Ivanti: not recommended, reasons in `docs/PLAN.md` |
| Revamp all markdown files | **done** | `README.md`, `docs/PLAN.md`, `docs/DECISIONS.md`, `docs/STATUS.md` (generated), this file; old notes in `docs/archive/` unchanged |
| `merged_dedupe` does not work | **done** | rewritten, see `docs/DECISIONS.md` |
| Finish newest PLAN.md | **done except T12/T13** | table at the top of `docs/PLAN.md` |

Original request text is preserved in `docs/archive/newest_PLAN_2026-11-03.md` (plan) and in the git history of the v1 zip.

## v3 requests (12 Nov 2026)

| Request | State |
|---|---|
| 1. `.env` for every key except WoS | done; only `_BACHELORARBEIT/.env` is read |
| 2. Automate the external .txt databases with Playwright | framework done (`portal login/record/run`); **you must record each platform once** |
| 3. Terms: effect+outcome, online, couple, intervention, health, satisfaction | done (six blocks) |
| 4. Only the few seed words are edited; synonyms automatic | done (`seeds`, `expand`) |
| 5. Drop the language filter | done |
| 6. Output CSV already deduplicated | done, with a self-check and `merged_deduped_latest.csv` |
| 7. Remove OPENAIRE_REFRESH_TOKEN | done |
| 8. OpenAIRE / DOAJ "too many logical operators" | done: per-source adaptive planning |
| 9. `.env` read from the wrong places | done |

### v3.1 (13 Nov 2026)

| Request | State |
|---|---|
| AND returns too few, OR too many: a cut-off for how many blocks must match; aim for 100,000 to 1,000,000 citations | done: `min_blocks`, `required`, `target`; `calibrate` measures PubMed and picks k |

### v3.2 (14 Nov 2026)

| Request | State |
|---|---|
| Datamuse uncalibrated: `online` has no `digital`; low-score synonyms and `*` forms get used | done: second run, round trip back to the seed, score cut-off, frequency floors; `expand --min-score` to tune. Round-trip scores could not be tested against live Datamuse |

### v3.3 (15 Nov 2026)

| Request / observation (from the search log) | State |
|---|---|
| Requests fail because they are too large: use a batched approach for everything the seeds request | done: operator-limit batching (OpenAIRE 4), resume ledger, OpenAlex budget-aware year batches, early stop on Scopus authorization errors |
| OpenAIRE skipped (1.5 M hits, blocks dropped) | batches keep every block; each request is small |
| OpenAlex skipped everything ($2.62 > $1) | downloads what fits, resumes after the reset |
| Scopus 401 on all 20 combinations | STANDARD-view fallback, then one clear stop; needs VPN or SCOPUS_INSTTOKEN |

### v3.3.3 (23 Nov 2026)

| Observation (from the partial run) | State |
|---|---|
| DOAJ batches show `50/2700` | bug: only the first page was fetched. Fixed; old saved state discarded |
| OpenAlex budget $0 ends in "3 identical failures" | defers cleanly, keeps work, tells when it resets |
| OpenAIRE `online+couple` anchors, 1825 hits per batch | anchor mode: batched terms for the first blocks, rest verified locally |
| Hundreds of repeated log lines | hidden in long runs; progress line every 10 batches |

### v3.3.4 (23 Nov 2026)

| Request / observation | State |
|---|---|
| min_blocks 6 does not run smoothly; every request should still be batched | guessed limits (30) removed: limits are discovered, so unlimited sources get one request, limited ones batches; empty-batch notices hidden |
| Adding or removing whole seed blocks must be easy | `seeds add / remove / order / required`; forgiving validation; `_help` in the file; synonyms cached per seed word |
| (found while testing) saved state corrupted by a kill | fixed: atomic writes, damaged lines skipped, new line before appending |
