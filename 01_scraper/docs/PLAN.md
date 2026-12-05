# Plan: online couple interventions and individual health outcomes - search pipeline

> **v3 (12 Nov 2026), your list of nine:** 1 `.env` location **done** · 2 browser automation **framework done, recordings need you** (`docs/PORTALS.md`) ·
> 3 six search blocks **done; combined as "at least k of the blocks" since v3.1** (see 2026-11-13) · 4 automatic synonyms **done** · 5 language filter removed **done** · 6 deduplicated output + check **done** ·
> 7 refresh token removed **done** · 8 OpenAIRE/DOAJ query limits **done, adaptive** · 9 zip layout **done**. Details: `docs/DECISIONS.md` (2026-11-12).


> **Status as of 9 Nov 2026 (v2).** The task list in section 10 was worked through offline. The
> original plan text below is unchanged except for this box. The live status table is generated
> by `python run.py status` into `docs/STATUS.md`; every decision is in `docs/DECISIONS.md`.

| Task | State | Notes |
|---|---|---|
| T01 tidy repo | **done** | `run.py`, run folders + `manifest.json`, `archive-legacy`, `CONTACT_EMAIL` required, `.gitignore`, docs restructured |
| T02 OpenAlex bugs | **done** | NameError fixed (regression test), `sub_queries` removed, expansions de-duplicated |
| T03 query blocks | **done, pending H2** | A1/A2 applied as written (Keep/Drop lists). "Consider adding" terms NOT added: use `terms add` or `synonyms` after approval |
| T04 validate | **done** | needs your `known_items.csv` (H2) |
| T05 language core | **done** | `language.py`, `language`/`flags` columns |
| T06 language in sources | **done** | classify runs **after** dedupe, not before (see DECISIONS) |
| T07 cache | **done** | GET only, 24 h TTL, `--no-cache` |
| T08 OpenAlex = enrichment | **done** | `enrich`; `openalex` no longer a default source |
| T09 citations v2 | **done** | `--engine openalex` default; filter names `# UNVERIFIED` |
| T10 Scopus API | **done (mocked)** | **LIVE check still open**: `python run.py search --sources scopus` must end with hits == retrieved |
| T11 portal base | **done** | offline logic + fake-page tests; `portal-check` |
| T12 PsycINFO driver | **BLOCKED on H1** | needs your recording; no selectors were invented |
| T13 WoS API | **BLOCKED** | no `WOS_API_KEY` yet; `import --source wos` still works |
| T14 screening export | **done** | `screen-export`, `prisma_counts.json` with an arithmetic check |

Added beyond the plan (from `docs/IMPROVEMENTS.md`): Datamuse synonym suggestions with human
approval (`synonyms`, `terms`), token expiry/refresh for OpenAIRE (`auth.py`, `keys`), a rewritten
deduplication, `status`.

## Kubernetes / Ivanti idea (assessment, nothing built)

I did not build this. Reasons, in order of weight: (1) PsycINFO/Embase login runs through university
SSO with MFA; the plan's rule is that a human logs in, and a headless pod has no human. (2) Ivanti
Connect Secure is a licensed VPN client with its own login; running it inside a container needs
either the vendor client in the image or a split-tunnel the IT department would have to approve.
(3) Automated access can breach the platform licence; clarify with the library first (plan D5.7).
What works instead: run `python run.py portal` on your own machine, headed, on the university
network or VPN you already use, and keep the session in `.auth/` (git-ignored). If you still want
a pod later, the only realistic design is the same headed browser reachable through a remote
desktop session you log in to yourself.

---

*Written 3 Nov 2026 from `proj.zip` (code plus the INFO/ notes). Items marked **verified** were checked by reading the code or running small Python checks. Nothing was run against live APIs, your VPN or the licensed databases.*

## 0. Rules for the local agent (read first, every session)

This plan is fed to a smaller local model one task at a time. Section 10 holds the tasks; these rules apply to all of them.

1. **One task per session.** Read this section and the one task you were given. Do not start other tasks, redesign, or "improve" files the task does not list.
2. **Offline by default.** Develop and test with mocks. Run nothing that contacts a live API, database or website unless the task says **LIVE** and the author has said yes in this session. Never run a live OpenAlex pull.
3. **Credentials stay with the human.** Never type, store, print or ask for passwords, MFA codes, cookies or API keys. Read keys only from environment variables loaded from `.env`. Never open, print or commit `.env` or `.auth/`. Never commit `exports/` or `01_search/`.
4. **Environment.** Windows and PowerShell. Project root `_BACHELORARBEIT/`, code in `scrappy/lit_search/`, tests in `scrappy/tests/`. Run tests from `scrappy/` with `python -m pytest -q`. The project files use CRLF line endings: keep them. The entry point is `run.py` after task T01.
5. **Structure.** One source = one file under `sources/`. Query strings live only in `query.py` and `query_extra.py`. Log through `lit_search.http.log`. New CLI commands go in `commands/` and are registered in `cli.py`. Add a dependency only where the task allows it (only the portal tasks may add `playwright`).
6. **Never delete data.** Move it to an archive folder.
7. **Done means:** the task's "Done when" line passes, `python -m pytest -q` is green, and you appended a dated entry to `docs/DECISIONS.md` (task id, files changed, what you ran, the test summary line).
8. **Stuck rule.** If a test still fails after two honest attempts, or the task needs a fact you do not have (a selector, a URL, an API field, an approved term list), stop. Write the blocker into `docs/DECISIONS.md` and tell the author. Never invent selectors, URLs, API fields or term lists.
9. **Source-specific details in this plan can be wrong** (Europe PMC `LANG`, Scopus paging, platform export caps). Check the current official documentation or the author's recording, and mark anything you could not verify with `# UNVERIFIED` in the code.

Session prompt to paste: *Read section 0 of docs/PLAN.md and task Txx in section 10. Do only Txx. Touch only the files it lists. Use mocks, no network. Finish with the Done-when check and a DECISIONS.md entry.*

## 1. Short version

1. **The biggest problem is the search query, not the tooling.** The OpenAlex query currently has 96 boolean operators, and the PubMed and Europe PMC queries have 49 each. Two of the five blocks ("health" and "outcomes") consist of thesaurus words like `fit*`, `sound*`, `result*`, `upshot*` that match almost every abstract. Earlier runs returned about 13.5k hits in PubMed and about 40k in OpenAlex. My expectation (not data from your project) is that the eligible set for this topic is a few dozen to low hundreds of studies, so you would be screening tens of thousands of records for them. Fixing the query will save far more time than any proxy, VPN trick or browser automation.
2. **Proxies: don't.** The limits that actually bind are per API key or per account, so rotating IPs would not help, and evading rate limits risks a ban. Batching and caching does the job (section 7).
3. **Language filter: add a `language` field to the record schema**, filter server-side where the source has a reliable field, filter locally everywhere else, and log every exclusion for PRISMA (section 6).
4. **Playwright for PsycINFO is reasonable**, but with guardrails, one platform first, and a timebox (section 8). Scopus and Web of Science go through their APIs (keys to request now), and PsycINFO is exported through a Playwright browser where you log in via the university SSO yourself.
5. **Consolidate the notes into one plan, one decision log and one auto-generated status table.** At the moment `PLAN.md`, `EPMC_FIX.md`, `ISSUES.md` and the history files contradict each other (section 2).

Suggested order: Phase 0 (tidy), A (query), B (language), then C (speed) and D (Playwright) in parallel, then E (screening onward). **No further live OpenAlex run until Phase A is finished**, because every run spends budget on a query you are about to change.

## 2. What I found (verified)

| # | Finding | Consequence |
| --- | --- | --- |
| 1 | In `sources/openalex.py`, `sub_queries` is defined but never used. The full query is still sent. The current OpenAlex query has **96 operators** (the notes say 35), and even the three "sub-queries" have 67 to 84. | The "fix" for the 429 problem does nothing. Every page request is likely throttled and backs off. |
| 2 | In the same function, `remaining, search_cost = None, 0.001` is indented inside `if config.OPENALEX_RESTRICT:`. | With `--openalex-all-fields`, `remaining` is undefined and the run should crash with a NameError. |
| 3 | There is no language handling anywhere. `records.FIELDS` has no language column. | Non-English papers flow straight into the merged table. |
| 4 | Block quality: `HEALTH` has `fit*`, `sound*`, `wholesome*`, `salubrious*`, `well*`. `OUTCOMES` has `issue*`, `result*`, `upshot*`, `effect*`. `COUPLE` has `pair*`, `mate*`, `twin*`, `match*`, `duo*`. `INTERVENTION` has `interference*`, `intercession*`. | These look like automatic thesaurus synonyms. They add noise (twin studies, mating, "interference") without adding relevant studies. |
| 5 | Short stems (`duo*`, `fit*`, `mate*`, `pair*`) and very frequent stems (`well*`, `effect*`, `health*`, `result*`) are used as PubMed wildcards. | PubMed caps wildcard expansion (documented at 600 variants), so very frequent stems can silently lose matches. Check the query translation for warnings. |
| 6 | `OPENALEX_EXPAND` has duplicated variants (`online*` maps to `["online","online"]`, also `networked*` and `salubrious*`). | Harmless, but it inflates the operator count. |
| 7 | `load_raw()` merges **every** `raw_*.csv` in `01_search/`. | Old raw files from earlier queries (for example the 40k OpenAlex pull) will be silently merged with results from the new query. |
| 8 | `tests/test_harsh_all.py` only checks that strings contain `online` or `couple`. It does not check operator counts. One of its tests feeds `parse_openalex` a record in the wrong shape. | The suite would pass with bugs 1 and 2 present. |
| 9 | `EPMC_FIX.md` says dropping the MeSH and publication-type terms fixed the Europe PMC collapse. Those terms were OR-ed into each block, and removing OR-ed alternatives can only lower or keep a hit count, never raise it. Its own table also compares a field-restricted query against an unrestricted one (79k vs 5.27M). | The explanation does not hold up as written. Treat Europe PMC as **unverified** until it is tested against known papers (Phase A3). |
| 10 | `PLAN.md` still has the 2025-10-15 "last known good run", counts from the old three-block query, and says Europe PMC is broken. `EPMC_FIX.md` is dated 2026-02-08, before the project's other files. `ISSUES.md` is a pasted agent transcript, not an issue list. | You cannot tell from the notes what is currently true. |
| 11 | `config.py` hard-codes a personal Gmail address as the default `CONTACT_EMAIL`. The zip contains `__pycache__` folders and no `.gitignore`, `.env`, root `lit_search.py`, `01_search/` outputs or `README`. | The email is sent to NCBI and Crossref and is easy to commit by accident. I also cannot check the `lit_search.py` vs `lit_search/` name-collision worry from `ISSUES.md`. |

## 3. Decisions needed before building more

1. **Which databases does your university license, and does the library allow automated access?** (PsycINFO via Ovid or EBSCO, Embase, Scopus, Web of Science.) You have access to most of them. Still open: whether the library will issue Scopus and Web of Science API keys (plus a Scopus institutional token), whether Embase has an API, and whether scripted PsycINFO and Embase export is acceptable (Phase D, step D5.7).
2. **Scope.** Which designs count (RCTs only, or any controlled design)? Do patient-partner dyads (for example a cancer patient and spouse) count if the intervention is couple-based? Is meta-analysis committed, or optional alongside a narrative synthesis? Which individual outcomes are primary?
3. **English-only.** Agree this with your supervisor and write it into the protocol as an eligibility criterion. It is a standard restriction but a language-bias limitation you must report.
4. **Deadline and screening capacity.** A second screener on a sample (10 to 20 percent) is the usual expectation, and it determines how much screening workload is realistic.
5. **Register the protocol** (OSF Registries or PROSPERO) *before* title/abstract screening starts.

## 4. Phase 0 - Tidy the repo and the notes (about one hour)

- Move old notes to `docs/archive/` unchanged: `HISTORY_day1-3`, `EPMC_FIX.md`, `ISSUES.md`, `NEW_SOURCES.md`, `SKETCHPAD.md`.
- Keep four live files only: `README.md` (ten lines: install, `.env`, how to run), `docs/PLAN.md` (this plan, updated as work finishes), `docs/DECISIONS.md` (dated log of every query change and why, which doubles as the PRISMA-S search appendix), `docs/STATUS.md` (one table per source: state, last verified run, hit count, **generated from `search_log.json`**, never hand-typed).
- Move all existing `01_search/raw_*.csv` and `merged_deduped.csv` into `01_search/archive_2026-10/`. Change `load_raw()` so a run writes to `01_search/runs/<date>/` with a manifest, and merging reads only the files in that manifest.
- Rename the entry point to avoid any clash between `lit_search.py` and the `lit_search/` package (for example `run.py`, or a `pyproject.toml` with a console script).
- Remove the personal email default from `config.py` (require `CONTACT_EMAIL` in `.env`). Add `.gitignore` (`.env`, `__pycache__/`, `.auth/`, `exports/`, `01_search/`).
- Fix bugs 1, 2 and 6 from section 2. Add tests that fail on them: every translated query must be at most N operators for sources that limit it, no duplicate expansions, a run with `OPENALEX_RESTRICT=False` must not crash.

## 5. Phase A - Fix the search strategy (do before any live run)

**A1. Rewrite the blocks.** Suggested starting point, to be reviewed with your supervisor or a librarian:

| Block | Keep | Drop | Consider adding |
| --- | --- | --- | --- |
| Couple | `couple*`, `dyad*`, `spous*`, `marital`, `marriage*`, `partner*` | `pair*`, `mate*`, `twin*`, `match*`, `duo*` | `"romantic relationship*"`, `married`, `"relationship education"`, `"couple-based"`, `"intimate partner*"` (this one pulls in violence literature, so decide deliberately) |
| Online | `online*`, `web-based`, `internet*`, `digital*`, `eHealth`, `mHealth`, `telehealth`, `"mobile app*"`, `smartphone*` | `networked*` (rare), review `virtual*` and `remote*` for noise | `"e-health"`, `"text messag*"`, `videoconferenc*`, `"video call*"`, `"self-guided"`, `"web based"` |
| Intervention | `intervention*`, `therap*`, `program*`, `training`, `treatment*`, `trial*` | `interference*`, `intercession*` | `counsel*`, `psychoeducation*`, `coaching`, `"self-help"` |

**A2. Remove the HEALTH and OUTCOMES blocks from the search.** Standard guidance (Cochrane Handbook, ch. 4) is to search on population and intervention concepts and apply the outcome criterion at screening. AND-ing in outcome words can only remove relevant papers whose abstracts say "depressive symptoms" rather than "effects", and words like `result*` and `well*` do not constrain anything.

**A3. Replace the acceptance test.** "Europe PMC within +/-20 percent of PubMed" is not a meaningful target. Instead build a **known-item set** of 15 to 30 papers you are confident are eligible (from existing reviews of digital couple interventions, your supervisor, or the group's own work). The query passes when it retrieves at least about 90 to 95 percent of them in each database that should contain them. This also settles the Europe PMC question without debugging hit counts.

**A4. PubMed specifics.** Look at the query translation and warnings PubMed returns for each wildcard. For high-frequency stems replace the wildcard with an explicit list (the `OPENALEX_EXPAND` map already is that pattern). Compare a few PMIDs by hand in the PubMed web interface.

**A5. Per-source translation tests.** For each of PubMed, Europe PMC, OpenAlex, DOAJ, OpenAIRE and the manual databases: assert balanced brackets, operator count, and that every term in the blocks appears.

**A6. Log it.** Every change goes into `docs/DECISIONS.md` with date, reason and the known-item recall before and after. Ask a librarian to peer-review the final strategy (PRESS checklist) if possible.

## 6. Phase B - Language filter (English only)

The metadata-first rule matters here: many non-English papers have an English title and abstract, so detecting language from the abstract text would wrongly keep them. Use the source's own language field first and a text detector only as a fallback.

| Source | Server-side filter | Local field |
| --- | --- | --- |
| PubMed | add `AND english[lang]` | `Language` element in the XML |
| Europe PMC | `LANG:"eng"` (verify the field name against the Europe PMC syntax help, and re-test counts) | `language` in the core result |
| OpenAlex | `language:en` exists, but it is auto-detected and missing for some records, so prefer a local filter and keep missing as unknown | `language` |
| DOAJ | journal-level language only (`bibjson.journal.language`), so filter locally too | article language, if present |
| OpenAIRE | filter locally | `language` |
| OSF / PsyArXiv | none | none, so use the detector |
| Scopus, WoS, Ovid, EBSCO, Embase exports | apply the platform's English limit **and** verify on import | `Language of Original Document` (Scopus), `LA` (WoS, RIS) |

Implementation:

1. Add `language` to `records.FIELDS`. Normalise values to ISO 639-1 (`en`, `de`, ...) with a mapping for `eng`, `English` and so on.
2. Fill it in each adapter and importer.
3. New `language.py` with three outcomes: `en` (keep), other (move to `01_search/excluded_language.csv`, never delete), `unknown` (keep and flag for a manual look). A detector (for example `lingua-language-detector` or `langdetect`) runs only on `unknown` records, and short titles are unreliable, so its verdict is a flag, not a drop.
4. Add the counts (excluded for language, per source) to `search_log.json`, so PRISMA reports them.
5. Tests: a German paper with an English abstract is excluded; a record with no language and an English abstract is kept and flagged.

## 7. Phase C - Speed

**C1. Where the time actually goes.** Retrieval from PubMed (about 68 efetch calls for 13.5k records) and Europe PMC (a few pages) takes minutes at most. The slow parts are:

| Slow part | Why |
| --- | --- |
| OpenAlex | 96-operator query gets throttled, backoff can add up to about a minute per page, and `OA_WORKERS = 1` means year slices run one after another |
| OpenAIRE and OSF | unauthenticated limits of 60 and about 90 requests per hour, so a large harvest takes many hours |
| Citation resolution | one Crossref request per DOI, plus two OpenCitations requests per seed |
| Re-running | no caching or resume. `diagnose` also spends OpenAlex budget on every row |

**C2. Proxies, specifically.**

- OpenAlex budget is per API key (the log showed `$1/day`), NCBI limits are per key, Unpaywall is per email. A proxy changes none of them.
- Where limits are per IP (OpenCitations about 180 requests per minute, Crossref's public pool), the free fix is a token or the polite pool (`mailto`), not a new IP.
- Rotating IPs to get around throttling breaches these services' terms and can get the key banned, and it is unnecessary at your volume once you batch (below).
- Your own tunnel is fine for the open APIs. For the licensed databases, try the university SSO login without Ivanti first and use Ivanti only for that step (Phase D, D2).

**C3. Changes that do help.**

1. **Disk cache** keyed by (url, params, body) for every GET and POST, and **resume** (skip finished year slices or batches). Also make `diagnose` cache its counts.
2. **Demote OpenAlex from search source to enrichment and citation source.** Even a trimmed query has far more than 5 operators, so full-boolean search there is a poor fit. Keep it for abstracts, language and the citation graph. Optional experiment (cost about $0.001 per call): test whether the 5-operator limit applies per request or per filter clause by sending the three blocks as separate AND-ed filters with `per_page=1&select=id`.
3. **Get the free tokens** (OpenAIRE, OSF, OpenCitations) or drop those sources. PsyArXiv preprints are optional for a bachelor's review, and the preprint-to-journal duplicates need handling anyway (E1).
4. **Parallelise OpenAlex only after the query works** (raise `OA_WORKERS`, keep the adaptive rate limiter).
5. **Timing per source** in `search_log.json`, so the next slow spot is measured instead of guessed.

**C4. Citation chasing v2 (the actual "citation retrieval" speed-up).** Use OpenAlex in batches instead of OpenCitations plus Crossref:

- Backward: fetch the seeds with `select=referenced_works` (about 50 seeds per call using an OR filter on DOI or ID), then resolve the referenced IDs in batches of about 50 to get title, abstract, year and language in the same response.
- Forward: `cites:` filter for the seeds. To count how many seeds link to each candidate (the existing `n_seeds` ranking), request `referenced_works` on the results and intersect locally.
- Rough scale for 100 seeds: today about 200 OpenCitations calls plus one Crossref call per candidate (thousands); after the change a few dozen to about a hundred OpenAlex calls (an estimate, to be confirmed on a 10-seed test). List calls cost about $0.0001 each.
- Seeds must be your **included** studies, after full-text screening. Output stays separate from the database search for PRISMA.
- Keep OpenCitations as an optional cross-check; check batch size limits in the OpenAlex docs before coding.

## 8. Phase D - Licensed databases (APIs first, SSO-driven Playwright for PsycINFO)

Scopus and Web of Science go through their APIs. PsycINFO (and Embase, if it has no API) is exported by a Playwright browser where **you log in through the university single sign-on (SSO) by hand** and the script takes over once you are in. Credentials and MFA never touch the code.

**D1. Route per database**

| Database | Route | Needs from you | Status |
| --- | --- | --- | --- |
| Scopus | API adapter `sources/scopus.py` | `SCOPUS_API_KEY`; `SCOPUS_INSTTOKEN` if calls fail without the VPN | request the key now |
| Web of Science | API adapter `sources/wos.py` (Expanded API) | key from the Clarivate developer portal; approval can take days to weeks | request now; task blocked until the key exists |
| PsycINFO | Playwright with SSO login | `PSYCINFO_START_URL` from the library's database list | build after your manual recording |
| Embase | ask the library for API access; else the same Playwright harness; else manual export | the library's answer | open |
| CENTRAL | manual export, then `import --source central` | - | stays manual |

**D2. How the SSO login works**

1. The script opens a **headed** Chromium window at the platform's start URL (the library's own link, so the SSO redirect happens).
2. It runs a platform-specific login check (search box visible, no login form). If you are not logged in, it prints "Log in in the browser window, I continue automatically" and waits up to 10 minutes, polling every 2 seconds. You do the SSO and MFA steps by hand.
3. When the check passes it saves the browser state to `.auth/<platform>_state.json`. The next run loads that file first and only asks you to log in again if the check fails. Session lifetimes are short and unknown to me, so expect to log in at the start of most runs and treat the saved state as a bonus.
4. The script never types a password, never handles MFA codes and never copies cookies anywhere. `.auth/` and `.env` are gitignored and must be excluded from the editor's and the local model's context.
5. VPN: try without Ivanti first. If the platform only answers from a UZH address, connect Ivanti, pause your own tunnel for that one command and rerun. `python run.py portal-check --platform psycinfo` reports reachable / redirected to login / logged in, so you know which situation you are in.

**D3. What `portal --platform psycinfo` does after login**

1. Read the query from `01_search/queries/<file>.txt` (the same string the other sources use). Refuse to run if the file is missing.
2. Apply the English language limit and nothing else, and record it in the log.
3. Paste the query, run it, read the hit count off the page.
4. Save screenshots of the results page and the search-history page to `01_search/portal_evidence/`.
5. Export in chunks that fit the platform's cap, to `exports/psycinfo_<YYYYMMDD>_<n>.<ext>`.
6. **Reconcile:** the number of parsed records must equal the hit count. If not, stop and report. No silent partial import.
7. Call the existing import code, then write `01_search/portal_log.json`: platform, date and time, query, limits, hit count, file names with SHA-256.

**D4. Guardrails**

- Ask the library first whether scripted exports from PsycINFO and Embase are acceptable. Vendors generally restrict robotic access, and a block can affect all of UZH.
- One browser, one tab, 2 to 5 seconds of random pause between actions, no parallelism, no retry loops.
- On a CAPTCHA, "unusual traffic" or access-denied page the script raises `PortalBlocked` and exits. You take over by hand.
- Selectors live in one dict per platform file and use visible labels and roles (`get_by_role`, `get_by_label`), not CSS paths.
- The local model cannot see the platform. Everything that needs the real page is a **human step** (D5). The model builds the driver from your recording and tests only the logic offline (fake page object, saved HTML fixtures).

**D5. First-time setup (you, by hand, once)**

1. Create the environment. In PowerShell at the project root: `py -3.13 -m venv .venv`, then `.\.venv\Scripts\Activate.ps1`. Your cached files show Python 3.14. If `pip install playwright` fails on it, use 3.12 or 3.13.
2. Install: `pip install -r scrappy/requirements-dev.txt`, then `pip install playwright` and `python -m playwright install chromium`. Task T11 records `playwright` in a new `scrappy/requirements-portal.txt`.
3. Fill `.env` (never commit it): `CONTACT_EMAIL` (required, no default), `NCBI_API_KEY`, `OPENALEX_API_KEY`, `SCOPUS_API_KEY`, `SCOPUS_INSTTOKEN` (if issued), `WOS_API_KEY`, `PSYCINFO_START_URL`.
4. Get the start URL. Open the UZH library's database list, click PsycINFO, and copy the URL you land on after the SSO redirect settles. Note whether the platform is EBSCOhost or Ovid.
5. Record the login and click path: `python -m playwright codegen --save-storage=.auth/psycinfo_state.json <PSYCINFO_START_URL>`. Log in with SSO and MFA in the window that opens. With the Inspector recording, do one complete manual run: paste the query from `01_search/queries/`, set English, search, open the export dialog, export. Close the window. Save the generated code to `scrappy/lit_search/portal/recordings/psycinfo_raw.py` and your notes (hit count, number of files, export cap) to `docs/portal_psycinfo_notes.md`.
6. Keep the files from that manual export in `exports/manual_reference/`. They are the test target: the driver must reach the same hit count.
7. Email the library (info@ub.uzh.ch or your subject librarian) with five questions: (a) Scopus API key, and whether an institutional token is needed for off-campus use; (b) Web of Science API access; (c) Embase API access; (d) whether scripted export from PsycINFO and Embase is acceptable; (e) the off-campus login route per database.
8. Request the Scopus key yourself now: dev.elsevier.com, "I want an API key", sign in with your institutional login, create a key, accept the text-and-data-mining terms. For Web of Science: developer.clarivate.com, register an application, subscribe to the Expanded API.

Sources: [LitFetchR "Get API keys" tutorial](https://stat.ethz.ch/CRAN/web/packages/LitFetchR/vignettes/Get_API_keys.Rmd) (Scopus and WoS key steps) and the [UZH e-library page](https://www.ub.uzh.ch/en/literatur-suchen-nutzen/e-library-nutzen.html) (VPN and off-campus note). I only saw search excerpts of both, so check the current instructions.

## 9. Phase E - Merge, screening and the rest

1. **Dedupe.** Keep the DOI, PMID and PMCID logic. Add year sanity, an error/correction filter, and linking of PsyArXiv preprints to their journal versions. Add trial registries (ClinicalTrials.gov, DRKS, OSF registrations) as a small extra source for unpublished studies.
2. **Screening.** Write the eligibility criteria (PICOS) first. Then use Rayyan or ASReview (open-source active learning, runs locally) with a documented stopping rule. Screen a 10 to 20 percent sample with a second screener and report agreement (Cohen's kappa).
3. **Full texts.** The existing `unpaywall` command for open-access links, then the library (through the VPN) for the rest. Run it on included records only.
4. **Extraction.** Pydantic schema, one row per effect size (`study_id`, `effect_id`), raw and derived columns kept separate, with verbatim quotes for every extracted number.
5. **Analysis.** R with `metafor`. Couples produce non-independent data (two partners per couple), so plan for actor and partner effects or a multilevel model with robust variance estimation. Risk of bias with RoB 2 for RCTs.

## 10. Task list for the local agent (one task per session, in this order)

Tasks marked **HUMAN** need the author at the keyboard. Tasks marked **LIVE** may contact a real service and only run after the author agrees. T01 to T03 come first because no live run should happen until the query is fixed.

**H1 - HUMAN - First-time setup.** Do section 8, steps D5.1 to D5.8.

- Done when: `python -m playwright --version` prints a version, `.env` holds the keys you could get, the recording and notes from D5.5 exist, and the library email is sent.

**H2 - HUMAN - Approve the term lists and write the known-item file.**

- Files: `01_search/known_items.csv` (columns `doi`, `pmid`, `note`; 15 to 30 papers you are sure are eligible).
- Done when: the file exists and you have approved the A1 block lists (with your supervisor or a librarian).

**T01 - Tidy the repo.**

- Files: `.gitignore`, `config.py`, `commands/merge.py`, `commands/search.py`, `cli.py`, `docs/`, root `lit_search.py` (rename to `run.py`).
- Do: apply the Phase 0 list: move old notes to `docs/archive/`, create `docs/DECISIONS.md` and `docs/STATUS.md`, remove the personal email default (read `CONTACT_EMAIL` from `.env`, stop with a clear message if it is missing), write each run to `01_search/runs/<date>/` with a `manifest.json`, make `load_raw()` read only manifest files, add a script that moves old `raw_*.csv` and `merged_deduped.csv` into `01_search/archive_2026-10/` (move, never delete).
- Done when: a test proves that merging ignores files outside the manifest; `python run.py --help` works; no `.pyc` files are tracked.

**T02 - Fix the OpenAlex bugs.**

- Files: `sources/openalex.py`, `query.py` (`OPENALEX_EXPAND`), `tests/test_openalex_workflow.py`, new `tests/test_openalex_bugs.py`.
- Do: remove the unused `sub_queries`; move `remaining, search_cost = None, 0.001` out of the `if config.OPENALEX_RESTRICT:` block so it always runs; remove duplicate variants in `OPENALEX_EXPAND` (`online*`, `networked*`, `salubrious*`).
- Done when: a new test that runs the mocked search with `OPENALEX_RESTRICT = False` passes (it crashed before), and a test asserts no expansion list has duplicates.

**T03 - Rewrite the query blocks (needs H2).**

- Files: `query.py`, `query_extra.py`, `tests/test_queries.py`; remove assertions in `tests/test_harsh_all.py` that depend on removed blocks.
- Do: apply A1 and A2: update the term lists, drop the HEALTH and OUTCOMES blocks from `ALL_BLOCKS`, `BLOCKS` and `FALLBACK_BLOCKS`, keep `OPENALEX_EXPAND` in sync. Add tests per source: brackets balanced, every term present, operator count printed and capped (PubMed and Europe PMC at most 60; OpenAlex only reported, not capped, because it will not be used as a search source after T08).
- Done when: tests are green and `python run.py queries` rewrites `01_search/queries/*.txt`.

**T04 - Known-item validation command (needs H2).**

- Files: new `commands/validate.py`, `cli.py`, new `tests/test_validate.py`.
- Do: `validate --items 01_search/known_items.csv` reads the newest `merged_deduped.csv`, matches by DOI, then PMID, then normalised title, and reports per-source recall plus the missing items. Write the numbers to `search_log.json`.
- Done when: a test with a 10-row fixture returns the exact recall numbers you computed by hand.

**T05 - Language core.**

- Files: `records.py`, new `language.py`, new `tests/test_language.py`.
- Do: append `language` to the end of `FIELDS` (keeps old CSVs readable). `normalize_language(value)` returns `en`, another ISO 639-1 code, or `unknown` (accept `eng`, `English`, `en-US`, empty). `classify(records)` returns three lists: keep, excluded, unknown. An optional detector (`lingua` or `langdetect`, imported lazily) runs only on `unknown` and only sets a flag. Write excluded rows to `excluded_language.csv` in the run folder.
- Done when: tests pass for: a German record with an English abstract is excluded; a record with no language and an English abstract is kept and flagged; counts per source are returned.

**T06 - Language in every source.**

- Files: `sources/pubmed.py`, `sources/epmc.py`, `sources/openalex.py`, `sources/doaj.py`, `sources/openaire.py`, `importers.py`, `commands/search.py`, `commands/merge.py`.
- Do: PubMed: add `AND english[lang]` to the query and parse the `Language` element. Europe PMC: parse `language`; the server-side `LANG:` filter is `# UNVERIFIED`, so filter locally and only add `LANG:` after a hand check. OpenAlex: add `language` to `OA_SELECT` and the record. DOAJ and OpenAIRE: parse language if present. Importers: Scopus column `Language of Original Document`, Web of Science `LA`, RIS tag `LA`. Call `classify` once, after the raw files are loaded and before merge; log excluded counts per source in `search_log.json`.
- Done when: one parser test per source passes on a fixture, and the merged table contains no excluded rows.

**T07 - HTTP cache and resume.**

- Files: `http.py`, `config.py`, `tests/test_http_cache.py`.
- Do: optional on-disk cache for idempotent GET requests only, in `.cache/http/` keyed by SHA-256 of method, URL and sorted params. Add `--no-cache`. Never cache NCBI POST calls that use `WebEnv`.
- Done when: a second identical mocked run makes zero HTTP calls.

**T08 - OpenAlex becomes enrichment, not search.**

- Files: `config.py` (`ALL_SOURCES`), `sources/openalex.py`, new `commands/enrich.py`, `cli.py`, tests.
- Do: remove `openalex` from the default `ALL_SOURCES` (`--sources openalex` still works). New `enrich --input <csv>` fills missing abstract, language and year by DOI, at most 50 DOIs per request using an OR filter, selecting only the needed fields.
- Done when: a mocked test with 120 DOIs makes exactly 3 requests.

**T09 - Citation chasing v2 on OpenAlex (needs T08).**

- Files: `commands/citations.py`, `tests/test_new_sources.py` (adapt), new `tests/test_citations_openalex.py`.
- Do: backward = the seeds' `referenced_works`; forward = `cites:` filter; resolve candidates in batches of at most 50 with title, abstract, year and language; keep the output columns in `COLUMNS` and the `n_seeds` ranking unchanged; keep the OpenCitations path behind `--engine opencitations`.
- Done when: with 10 mocked seeds the new path makes at most 10 percent of the old path's requests and returns the same candidate DOIs.

**T10 - Scopus API adapter.**

- Files: new `sources/scopus.py`, `sources/__init__.py`, `config.py`, new `tests/test_scopus.py`.
- Do: key from `SCOPUS_API_KEY`, optional `SCOPUS_INSTTOKEN`; raise `Skip` if there is no key. Query = `q_scopus()` plus `AND LANGUAGE(english)`. Page through all results by whatever the current Scopus Search API documentation allows (cursor paging or year slices like `pubmed.py`; mark the choice `# UNVERIFIED`). Map fields into `records.FIELDS` including language. Return `hits` and `retrieved` in the meta.
- Done when: mocked tests pass. **LIVE** check (author present): `python run.py search --sources scopus` ends with `hits == retrieved`.

**T11 - Portal base (SSO harness, offline logic).**

- Files: new `portal/__init__.py`, `portal/base.py`, `commands/portal.py`, `cli.py` (`portal`, `portal-check`), new `requirements-portal.txt`, new `tests/test_portal_base.py`.
- Do: import `playwright` lazily so the rest of the package runs without it. Implement `open_context(platform)` (headed Chromium, loads `.auth/<platform>_state.json` if present), `ensure_logged_in(page, cfg, timeout=600, poll=2)` as in D2, `save_state`, `human_pause()` (random 2 to 5 s), `detect_block(page)` (raises `PortalBlocked` on CAPTCHA, "unusual traffic" or access-denied text), `plan_chunks(hits, cap)`, `reconcile(hits, parsed)` and `write_portal_log(...)` as in D3. No platform selectors in this file.
- Done when: offline tests with a fake page object pass: the login wait returns when the check flips to true and times out otherwise; block detection raises; `plan_chunks` covers every record exactly once; `reconcile` fails on any mismatch.

**T12 - PsycINFO driver (needs H1, HUMAN verification).**

- Files: new `portal/psycinfo.py`, `portal/recordings/psycinfo_raw.py` (read-only input), new `tests/test_portal_psycinfo.py`.
- Do: turn the recording into `run_search(page, query) -> hits` and `export_all(page, hits) -> files`, with all selectors in one dict at the top. Use only what the recording and `docs/portal_psycinfo_notes.md` show.
- Done when: offline logic tests pass. **HUMAN + LIVE:** `python run.py portal --platform psycinfo --dry-run` stops before export, saves the screenshot, and shows the same hit count as your manual reference; then a full run reconciles.

**T13 - Web of Science API adapter (blocked until `WOS_API_KEY` exists).**

- Files: new `sources/wos.py`, `sources/__init__.py`, `config.py`, new `tests/test_wos.py`.
- Do: same pattern as T10, with the query from `q_wos()` plus the English limit (`LA=English`, `# UNVERIFIED`). Check the current Clarivate API documentation for authentication and paging before coding.
- Done when: mocked tests pass. **LIVE** check with the author as in T10.

**T14 - Screening export and PRISMA counts.**

- Files: new `commands/screen_export.py`, `cli.py`, new `tests/test_screen_export.py`.
- Do: write `02_screen/screening.csv` (title, abstract, DOI, year, sources) and an RIS file from the merged table after the language filter, plus `02_screen/prisma_counts.json`: identified per source, duplicates removed, excluded for language, screened.
- Done when: a test proves identified minus duplicates minus language exclusions equals screened.

Not in this run: extraction and analysis scaffolding (Phase E, items 4 and 5). Plan them after screening has started.

## 11. What I could not check

- No live API call, no VPN, no licensed database was touched. Playwright is available in my environment, but I cannot test it against your platforms.
- I could not run `pytest` (it could not be installed here), so test status comes from reading the tests plus direct Python checks of the queries and the OpenAlex adapter.
- The zip has no root `lit_search.py`, no `01_search/` data, no `.env` and no README, so I could not check the entry point or look at the actual records, and the claims about the earlier hit counts come only from your notes.
- Source-specific syntax in the language table (Europe PMC field name, DOAJ and OpenAIRE fields, OpenAlex batch sizes, platform export caps) is from memory and should be verified against current documentation before it goes into code.
