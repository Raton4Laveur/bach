# Decisions log

Dated, newest last. Every change to a query, a term list or the pipeline gets an entry; this file
doubles as the PRISMA-S search appendix. `synonyms --apply` appends entries automatically.

## 2026-11-09: v2 build (tasks T01 to T14, offline)

**What I ran:** the full test suite with a stand-in runner (pytest could not be installed in the
sandbox, see "Test status"), plus `run.py search --mock-openalex` and small Python checks.
Nothing contacted a live API, VPN or database. `.env` values were never printed (only variable names).

### Deviations from the plan (and why)

- **T06: language is classified after deduplication, not before.** Judging each raw record alone
  can exclude the German-tagged copy of a paper while an English-tagged copy of the same paper
  stays, and PRISMA would count copies instead of papers. Now a paper takes the language of the
  highest-priority source that states one; disagreements get the flag `lang_conflict`. Counts per
  source are still logged (`language.excluded_by_source`).
- **Merged table contents:** `merged_deduped.csv` holds only papers to screen. Moved out, never
  deleted: `excluded_language.csv`, `excluded_notices.csv` (corrections, errata, retraction notices).
- **T03 term lists:** applied the plan's *Keep* and *Drop* lists exactly. Dropped redundant
  `internet-delivered`, `internet-based` (covered by `internet*`), `smartphone` (covered by
  `smartphone*`). `therapy*` became `therap*` as the plan says. `remote*` and `virtual*` are kept
  and marked `REVIEW` in `query.py`. The plan's "Consider adding" terms are **not** applied (they
  broaden the search: your approval needed, H2). Add them with `terms add` once approved.
  **Concern to check on the first live run:** dropping the health/outcome blocks removes two AND
  conditions, which *raises* hit counts, while dropping `pair*`, `match*`, `mate*` etc. lowers them.
  I could not measure the net effect offline. Run `diagnose`, then `validate` with your known items.
- **Entry file:** `lit_search.py` is now `run.py` (plan T01).
- **`ALL_SOURCES` vs `DEFAULT_SOURCES`:** `ALL_SOURCES` still lists every adapter (so
  `--sources openalex` works); the new `DEFAULT_SOURCES` omits openalex (T08) and includes scopus.
- **Cache TTL 24 h** (not "forever"): a systematic review must record the date a search was run;
  stale replays would make `search_log.json` misleading. `--no-cache` forces fresh calls.
- **Contact email:** `CONTACT_EMAIL` is required for NCBI/Crossref/Unpaywall (clear stop message).
  Your `.env` uses `EMAIL=`; that is accepted with a one-line note. Rename it.

### What was wrong with the deduplication (v1), all reproduced before fixing

Bare `doi.org/10.x` DOIs, integer PMIDs, `pmc123` vs `PMC123` never matched. Titles were matched
exactly, so `randomized`/`randomised` or a dropped subtitle made duplicates. One wrong PMID could
chain two different papers into one row. A protocol and its results paper with the same title,
or the same title in different years, were merged. Correction notices stayed in the table.
Now: identifiers normalised once in `records.blank`; strong-ID joins refused on conflicting
identifiers (listed in `merge_log.json` -> `dedupe.refused_examples`); fuzzy title joins
(similarity >= 0.93, years within 1, within 2 for preprints, never protocol vs results);
flags `year_suspect`, `no_year`, `retracted`, `preprint_linked`, `lang_conflict`.

### Facts I could not verify (marked `# UNVERIFIED` in the code)

- Scopus Search API: cursor paging, 25 records per COMPLETE-view request, no language field in
  the response (so `LANGUAGE(english)` is in the query and records are marked `en`).
- OpenAIRE refresh route for personal tokens (`config.OPENAIRE_REFRESH_URL`) and the `language`
  object shape in Graph v3.
- OpenAlex filter spellings `doi:https://doi.org/...`, `pmid:`, `openalex:`, `cites:` with `|`.
- Europe PMC `language` field; DOAJ language comes only from the journal record.
- PubMed warning text for capped wildcards: all `WarningList`/`ErrorList` messages are logged and
  stored in `search_log.json`; if one names a stem, add it to `query.PUBMED_EXPLICIT`.

### Blocked / waiting for you

- **H1** (PsycINFO recording) blocks T12. **WOS_API_KEY** blocks T13. **H2** (term-list approval,
  `known_items.csv`) is still needed before a live run counts as final.
- Scopus LIVE check: `python run.py search --sources scopus`, `hits` must equal `retrieved`.

### Test status

120 tests pass with a minimal pytest-compatible runner I wrote in the sandbox (not part of the
project). Run `python -m pytest -q` yourself; if anything differs, that is a runner difference, not a result.

## 2026-11-10: source order, OpenAlex, CINAHL

**Trigger:** OpenAlex was removed from the default sources in v2 (T08); you asked for it back and said it must not be priority #1.

**Evidence checked (web, 10 Nov 2026):**
- Couple-intervention reviews on health outcomes almost always search MEDLINE/PubMed, Embase, PsycINFO, CINAHL and CENTRAL, with Web of Science or Scopus as a supplement (e.g. Cochrane couple/family therapy for PTSD; couple interventions in heart disease, breast cancer, HIV).
- OpenAlex *contains* most known studies (97-98 % of included studies in two evaluations; 98.6 % of 1,249 guideline papers), but *searching* it with Boolean queries found only 19 % of 860 included studies in one check and returns far more irrelevant records; PubMed Boolean plus OpenAlex citation/network searches reached 93 % recall in a diabetic-eye-screening case study. Its Boolean search is also less sophisticated than PubMed's.
- Bramer et al.: Embase + MEDLINE + Web of Science + Google Scholar was the best combination for recall; no single database is sufficient.

**Applied:**
- `DEFAULT_SOURCES` = pubmed, scopus, epmc, openaire, doaj, osf, **openalex (last)**. Merge field priority already ranks OpenAlex below every curated database; unchanged.
- Added **CINAHL** as a manual source (`import --source cinahl`, query file `ebsco_cinahl.txt`). The importer detects format from file content, so no parser change.
- OpenAlex's strongest role here stays `citations` (backward + forward chasing from included studies) and `enrich`.

**Open, and matters more than the order of API sources:** PsycINFO, Embase, CINAHL and CENTRAL are manual imports and are the core of this literature. The automated sources cover MEDLINE/PubMed and Scopus, not these. Until PsycINFO and Embase exports are imported, the psychological side of the topic is under-covered. Trial registers (ClinicalTrials.gov, WHO ICTRP) are not searched at all yet.

**Limits of this research:** coverage studies are from other topics (diabetic eye screening, PCOS guidelines), not couple interventions; the 19 % and 93 % figures may not transfer. `validate --items known_items.csv` measures it for this topic.

## 2026-11-10: trial registers (ClinicalTrials.gov, WHO ICTRP)

**Checked in the documentation (Nov 2026):**
- ClinicalTrials.gov API v2: `https://clinicaltrials.gov/api/v2/studies`, no key, `query.term` in Essie syntax, `pageSize` max 1,000, cursor paging (`nextPageToken` -> `pageToken`, other parameters unchanged), `countTotal`. The classic API was retired in June 2024 and returns 404: it is not used.
- WHO ICTRP: **no open API.** The web service is for agreed partners and is charged; the crawling service needs a password and is listed as currently unavailable. The public route is the search portal's export to XML or CSV. It is therefore a manual import source (like PsycINFO). The portal also looks up UMLS synonyms itself, is sensitive to punctuation, and its default operator is AND.

**Built:**
- `sources/ctgov.py`: automated, in `DEFAULT_SOURCES` (before openalex), query = the same three blocks as explicit quoted words (`ctgov.txt`, 45 operators).
- `importers.parse_ictrp` + `ictrp.txt` query file: `import --source ictrp`.
- New column **`trial_id`** (NCT/ISRCTN/DRKS...) and dedupe key. Same trial from ClinicalTrials.gov and ICTRP merges on it even when titles differ; different trial ids never merge by title.
- Registry records stay **separate rows** (flag `registry_record`, `pub_types` 'Clinical trial registration', RIS type GEN). A trial's linked publications are listed only in the flag `linked_pmids=...`, never in `pmid`: one trial can link several papers and the dedupe would chain them into one row (test `test_one_trial_with_two_linked_papers_does_not_chain_them`). A registration can still join its own paper by near-identical title and year.
- Registry text used for screening: brief title; abstract = official title + brief summary + intervention names. ICTRP has no summary field, so the abstract is built from scientific title, condition, intervention and primary outcome.
- ClinicalTrials.gov records are marked language `en` (the registry takes English records, UNVERIFIED). ICTRP records stay language-unknown and flagged.

**UNVERIFIED, must be checked on the first live use:**
- ClinicalTrials.gov JSON field paths in `parse_ctgov` (`protocolSection.identificationModule.nctId`, `referencesModule.references[].pmid`, ...). The first live `search --sources ctgov` must end with hits == retrieved and sensible titles.
- **ICTRP export layout.** I had no real export file. The parser matches field names loosely and reads nested or flat XML and CSV, but its test files are my reconstruction. Please export 3 to 5 trials from the portal and run `import --source ictrp` on them: the output line shows how many records have title and year. If it rejects the file, send me the first 40 lines.
- ICTRP long-query acceptance: if the portal rejects `ictrp.txt`, search the blocks separately and import all exports together.

**PRISMA:** registers appear in `prisma_counts.json` -> `identified_by_source` like any database. PRISMA 2020 asks for databases and registers to be reported separately in the flow diagram; take the `ctgov` and `ictrp` counts for the registers box.

**Effect on screening workload:** registry records are not papers. Expect them to be screened as 'potentially eligible trial: look for results paper', so decide in the protocol how registry-only hits are handled (usually: include the trial only if a publication or results are available).

## 2026-11-10: DOAJ HTTP 400 and OpenAIRE HTTP 410 (reported by the author)

**DOAJ** answered `Query contains disallowed Lucene features`. DOAJ's API documentation disables wildcard (`*`) and proximity searches. `q_doaj` left `couple*`-style terms unquoted, so every attempt failed, including the fallback with fewer blocks (it still had wildcards). Fixed: DOAJ now uses the spelled-out word lists like OpenAIRE and OpenAlex, all quoted (1,459 characters, 91 operators). The old test encoded the wrong assumption and was replaced. Terms you add with `terms add` go through the same expansion.

**OpenAIRE** returned `410 Gone` from `https://aai.openaire.eu/oidc/token`, the URL the official docs still list. The `iss` claim in a current personal token is a Keycloak realm (`https://aai.openaire.eu/auth/realms/openaire`), so the login server was replaced and the old path removed. `auth.token_urls()` now tries, in order: `OPENAIRE_TOKEN_URL` from `.env`, the issuer found inside your own tokens, the Keycloak URL `.../protocol/openid-connect/token`, then the legacy URL. A failing endpoint is logged with status and moves on to the next. Also added a standard OIDC `refresh_token` grant (client id = the refresh token's `azp` claim) before the old `getAccessToken` route.
- UNVERIFIED: that Keycloak path and the refresh grant are the standard Keycloak forms and are inferred from the token issuer; no live call was possible. `python run.py keys --live` now tests every endpoint and prints which one answers 200.
- If none works, set `OPENAIRE_TOKEN_URL=` in `.env` to the endpoint shown in the OpenAIRE developer pages and re-run `keys --live`.

## 2026-11-12: v3 (author's list of nine items)

**1. .env.** Only `_BACHELORARBEIT/.env` (the folder above `01_scraper`) is read; the two old locations inside the project are gone. `LIT_SEARCH_ENV` overrides. `keys` shows every variable incl. the new `*_START_URL`s; WoS has no API key, it goes through the browser.

**2. Browser automation for the .txt databases.** Built as record-and-replay (`docs/PORTALS.md`): you do one search + export per platform while Playwright's recorder runs, typing `@@QUERY@@`; `portal run` replays it with the generated query, imports the files and re-merges. Platforms: psycinfo, embase, cinahl, central, wos, ictrp (`--platform all`). **Not done, and cannot be done from here: the recordings themselves.** I cannot log into your library, so no selector exists yet and none was invented. Safety: you log in first (`portal login`), recording starts logged in (`playwright codegen --user-data-dir`, option confirmed in the installed 1.63), recordings with password fields are rejected, replay pauses between steps and stops at the first block page. UNVERIFIED: the replay is tested against fake pages and a typical codegen script, not against a real platform. Scopus is already automated through its API (key in `.env`).

**3. Search blocks.** Six blocks, in this priority order: online, couple, intervention, health, outcome (seeds `effect` and `outcome` as one block), satisfaction. All blocks are ANDed. **Concern:** this is the most restrictive structure possible; a paper must mention satisfaction AND health AND an outcome word to be found. `python run.py diagnose` prints hit counts for every single block, cumulative combination and leave-one-out, so you can see what each block costs; seeds can be removed with `seeds remove --block satisfaction`. Because online, couple and intervention come first, they are the last to be dropped when a source accepts only a short query.

**4. Terms are generated, not written.** `search_seeds.json` (seed words + a `topics` hint) is the only vocabulary a person edits. `expand.py` asks Datamuse per seed for word forms (`sp=seed*`), synonyms (`rel_syn`) and means-like words (`ml`), steered by the topic hint (documented Datamuse parameter), drops very frequent words (`config.EXPAND_MAX_FREQ`, 50 per million: a judgement call, not measured), applies `search_blocklist.txt`, ranks (seed, form, synonym, means-like) and caches in `01_search/terms/` (`expanded.csv` lists everything with scores). If Datamuse is unreachable the search still runs on the seeds alone and says so. Datamuse is a general-English thesaurus: expect some noise; the blocklist is the safety valve.

**5. Language filter removed completely** (module, `english[lang]`, `LANGUAGE(english)`, flags, exclusion files, PRISMA line). The `language` column is passed through as the source gave it, for your own script. Expect higher hit counts than in v2.

**6. Deduplicated output.** `merged_deduped_latest.csv` in `01_search/` is always the newest table, identical to the run's `merged_deduped.csv`. After every merge the program checks that no DOI, PMID, PMCID or trial id occurs on two rows (`residual_duplicate_keys` in the log, normally empty). The only exception is two records that share an identifier but contradict each other; they are reported, not silently merged.

**7. OPENAIRE_REFRESH_TOKEN removed** from code, config and the key audit. Service credentials (`OPENAIRE_CLIENT_ID/SECRET`) first; a static `OPENAIRE_TOKEN` is only a fallback. A new token is fetched when the old one is about to expire or the server answers 401 or 403. Token URLs are still tried in order (the documented one answers 410).

**8. "Too many logical operators" in OpenAIRE and DOAJ.**
Findings: the OpenAIRE docs (v11.1.1) document AND/OR/NOT, parentheses and quotes for `search` but **no operator limit**; DOAJ documents no limit either, forbids wildcards, and takes the query in the URL path. So the limit is discovered, not assumed. v2 failed because it only ever dropped whole blocks from a 45 to 90-operator query and gave up after three tries. Now (`queryplan.py`): (a) every term is ranked, seeds first; (b) each source gets the largest plan that fits an operator budget: all blocks are kept while their seeds fit, the rest of the budget goes to the best synonyms, round robin over the blocks; (c) blocks that cannot fit are dropped last-first and **applied locally** to title + abstract, so precision is restored (records without an abstract are kept and flagged `unverified_local_filter`); (d) on a "too complex" refusal the budget shrinks by 40 % and the plan is rebuilt, down to a single term, never "giving up" while a smaller query exists; a syntax refusal (DOAJ "disallowed Lucene features") is raised instead of being "fixed" by dropping terms; (e) the accepted size is stored in `01_search/query_limits.json` (only after 4xx-type refusals, never below 3 operators, never after a 5xx outage). Every refused attempt is in `search_log.json`. Exact union-of-sub-queries was rejected: with six blocks it multiplies (3 chunks per block = 729 requests). Starting budgets for DOAJ and OpenAIRE are guesses (30, `config.QUERY_BUDGET`). If you paste me the actual refusal text I can hard-code the true limit.
- OpenAIRE endpoint changed to the documented `.../graph/v2/researchProducts` (v2 used `.../v3/research-products`). Override with `OPENAIRE_PRODUCTS_URL`; `keys --live` probes both.
- DOAJ and OpenAIRE search all fields, so all blocks are re-checked locally on title + abstract.
- Wildcards: only seed words get `*` (and only if at least 4 characters, PubMed's rule), only where the database supports it; where it is forbidden (DOAJ) or unclear (OpenAlex, OpenAIRE, ClinicalTrials.gov, ICTRP) word forms and synonyms are spelled out as quoted phrases.

**9. Zip layout.** v3.zip has no wrapper folder: extract its contents straight into `01_scraper/`. Obsolete v2 files were overwritten with one-line stubs (a zip cannot delete); see `docs/V3_CLEANUP.md`.

**UNVERIFIED (check on first live use):** OpenAIRE v2 path and response fields; Keycloak token URL; DOAJ unfielded query behaviour; CENTRAL query syntax; initial budgets; Datamuse noise level; replay against a real platform.

**Test status:** 147 tests pass with the stand-in runner used in the sandbox; the tests pin their own search terms and never call Datamuse. Run `python -m pytest -q` yourself.

## 2026-11-13: v3.1, "at least k of the blocks" (the middle path between AND and OR)

**Problem (author):** all six blocks ANDed returns too few citations, OR returns too many; the first step should collect about 100,000 to 1,000,000.

**Solution:** a threshold. A paper qualifies if it matches at least `min_blocks` of the n blocks and every block in `required`. This is exactly the union of all k-block ANDs (C(6,3) = 20 combinations for k = 3; a test checks the equivalence for every possible set of matched blocks). k = n is the old strict AND, k = 1 the OR.
- **Why combinations and not one long query:** every combination is a short query of k blocks, so it also fits the OpenAIRE/DOAJ operator limits better than the six-block query did. Each source runs once per combination, narrowed per thread (`query.use_blocks`, so parallel sources never see each other's blocks), and the results are united. Priority order: combinations of the first blocks run first. A failing combination is logged and the others still count (`incomplete` in the log). OSF applies the threshold itself in one local pass.
- **Choosing k by measurement, not guess:** `calibrate.py` counts every combination in PubMed through the history server and the exact union per k (`#1 OR #2 ...`; UNVERIFIED against the live service, with a labelled estimate between the largest combination and the sum as fallback). The total over all sources is estimated as PubMed x `CALIBRATION_FACTOR` (2.0, a judgement call: OpenAlex, OpenAIRE and Scopus add works outside MEDLINE; raise it if your totals come out larger). It picks the strictest k whose estimate is inside `target` (default 100,000 to 1,000,000 in `search_seeds.json`); if no k is inside, the nearer neighbour on a log scale, with an explanation. Cached per terms/target in `01_search/terms/threshold.json`; if PubMed cannot be reached the search still runs with half of the blocks and says so.
- **Settings in `search_seeds.json`:** `min_blocks` (number or `"auto"`), `required` (e.g. `["couple"]`), `target`. `python run.py seeds threshold 3`, `python run.py calibrate`.
- **Manual databases:** one query per combination in `01_search/queries/*.txt` (`# combination i/n` headers); Ovid gets history lines (one per block, one per combination, a final OR); `portal run` replays the recording once per combination (`--combos N` limits it to the first N).

**What to expect / caveats**
- Size: the retrieval is large by design. PubMed alone at ~200 records per request is roughly 10 minutes per million with an NCBI key, about 30 without; a paper matching several combinations is downloaded once per combination (the unique count is what is kept). OpenAlex, which rate-limits long queries, will be the slowest source: the planner does not help there.
- `hits` in `search_log.json` is now the SUM over combinations (a paper counted once per combination it matches); `retrieved` is the unique count.
- Records that match k blocks only through words that Datamuse suggested are less precise than seed matches. Check the `expanded.csv` and use `search_blocklist.txt` if a noisy synonym dominates a block.
- The first `search` with `"auto"` spends a few dozen PubMed count requests on calibration (cheap, ~1 minute).

## 2026-11-14: v3.2, calibrating the automatic synonyms (from the author's `expanded.csv`)

**What the data showed (v3.0/3.1 output):** (1) `online` had no WordNet synonym, so only loose "means-like" words came back and `digital` missed the top eight; (2) Datamuse scores of word forms are meaningless (`couples` 0.001, the poem `couplet` 0.365); (3) junk forms with frequency ~0 (`coupley`, `healthen`, `effectism`, `satisfactional`) passed; (4) polysemy passed (`pair`, `mate`, `match`, `span` for couple; `essence`, `core` for effect); (5) my own bug: means-like scores were halved, making good words look weak.

**Changes (`expand.py`, algorithm version 2):**
- **Second run:** the best first-run candidates (`EXPAND_SECOND_RUN` = 6) are expanded again, so `online -> electronic -> digital` is possible. Hop-2 candidates carry the path score (forward of the first step x score in the second list).
- **Comparison with the original seed (round trip):** every candidate x is looked up in ITS OWN means-like list; the score of the ORIGINAL SEED there is `back`. `combined = sqrt(forward x back)`. A word that does not point back (`span`, `networking`) has back 0 and is rejected. The candidates' topic hint is sent on these calls too.
- **Cut-off:** accepted if `combined >= min_score` (default `config.EXPAND_MIN_SCORE` = 0.30, or `min_score` in `search_seeds.json`) and the frequency is inside [0.1, 150] per million (forms: at least 1.0). Forms are judged by frequency and the round trip only, never by their Datamuse score. Means-like scores are normalised to the top (no more halving).
- **Everything is cached, the cut-off is applied when the terms are read:** `expanded.json`/`expanded.csv` hold ALL candidates with hop, via, forward, back, combined, frequency, accepted and the reason. `python run.py expand --min-score 0.2` re-filters in a second without calling Datamuse (and saves the value); `--show-rejected` lists the best rejected ones; `--refresh` asks Datamuse again. Changing `min_blocks`/`target` no longer triggers a refetch (the cache key is blocks + topics + algorithm version).
- Cost: about 40 Datamuse calls per seed (first run 3, second run 6, comparison up to `EXPAND_VALIDATE` = 60, minus reused lists), cached for 60 days.

**What I could verify and what not.** Verified offline on your real rows: the frequency floors alone remove 21 of the 36 rows that carry a frequency (all the junk forms such as `coupley`, `healthen`, `effectism`, `satisfactional`, `couplet`, `coupler`, plus `twosome`). Not verifiable from here: the round-trip scores, because Datamuse is unreachable from my sandbox. The tests use a fake Datamuse with the SHAPES of your data (no synonym for `online`, tiny score for `couples`, `span` not pointing back), not live scores. **0.30 is therefore a starting value:** run `expand`, read `expanded.csv`, and tune with `--min-score`.

**Known limits.** Datamuse is a general-English thesaurus: it cannot know that `web-based`, `telehealth` or `eHealth` belong with `online`. Words that genuinely point back but are polysemous (`pair`, `match`) can still pass; veto them in `search_blocklist.txt`. A rare but relevant word is dropped by the frequency floor (e.g. `interventional`, 0.39 per million): add it as an extra SEED word in the block (`"intervention": ["intervention", "interventional"]`), which always bypasses the filters.

## 2026-11-15: v3.3, batching and resume (from the author's search log)

**What the log showed (min_blocks 3, 20 combinations):**
- **OpenAIRE** answered `Too many logical operators found. Max allowed is 4`. v3.2 shrank the query 30, 18, 10, 6, 3 and then DROPPED the `couple` and `intervention` blocks (matching them locally), which left `online` alone: 1,539,370 hits, ~15,400 requests, skipped as over the 800,000 guard. The limit was never a reason to lose terms.
- **OpenAlex** found 500,738 hits, estimated $2.62 against a $1 daily budget and skipped EVERYTHING.
- **Scopus** answered HTTP 401 `AUTHORIZATION_ERROR` and v3.2 retried all 20 combinations (20 identical failures).
- **ClinicalTrials.gov** returned 93,546 hits for a three-block AND, implausibly broad: its search (Essie) expands synonyms by itself.
- DOAJ (66,621 hits, sliced by year) and PubMed (92,127 hits in the first combination, sliced by year) worked.

**Batching (`queryplan.build_units`, `sources/combos.py`).** A combination is split into BATCHES: each block's ranked term list is cut into chunks so that every request stays inside the source's operator limit, and the Cartesian product of the chunks is searched. Their union is exactly the original query (a test checks that every term tuple is covered), so no term and no block is dropped and nothing relies on a local filter for precision. Seeds are in the first chunks, so the first batches are seed-only searches. To keep the number of requests sane there is a cap per source (`config.MAX_BATCHES` = 300): when the total would exceed it, the LOWEST-ranked non-seed terms are trimmed from every block (never a seed). Untrimmed, the 20 combinations with ten synonyms per block would be ~88,000 requests at limit 4, which is why the cap exists. If the AND operators alone exceed the limit (limit 1 with three blocks) the combination cannot be batched and the old negotiation applies; this is reported (`unbatchable`).
- **The limit is read from the refusal text** (`explicit_limit`: "Max allowed is 4") and remembered, instead of shrinking blindly; `config.QUERY_BUDGET["openaire"]` is 4 from the start. When a limit is discovered in the middle of a run, the REST of the work is re-planned with it.
- Operator count of a batch = sum(terms - 1) + (blocks - 1). With limit 4 and three blocks that leaves two OR operators, so a batch is e.g. 2 + 2 + 1 terms.

**Resume ledger (`ledger.py`).** Finished batches and their records are written to `01_search/state/<source>/` as they complete. A crash, Ctrl-C, a failed batch or an exhausted budget no longer loses finished work: running the same `search` again continues (it logs `resuming: N batches ...`) and only repeats the unfinished ones. The state is tied to the terms and threshold (changing either discards it) and expires after 14 days. When a source finishes completely its state is deleted, so the next search starts fresh. `search --fresh` deletes all state first. A failing batch is reported (`incomplete: 1 of 6 batches failed`) and kept for the retry; at the end of `search`, UNFINISHED sources are listed explicitly.

**OpenAlex.** The year slices that fit today's remaining budget are downloaded, the others are deferred (`deferred_years`, `resumable`), and each finished year is saved in the ledger. Run the same search after the reset (`resets_at` is printed) to continue; years finished earlier are not downloaded again. At the free $1/day (about 1,000 calls, roughly 200,000 records) a harvest of several hundred thousand records takes several days; that is a property of the budget, not of the code.

**Scopus.** `view=COMPLETE` is refused without an entitlement: the adapter falls back once to `STANDARD` (titles and metadata, NO abstracts; remembered for the rest of the run; `view` is in the log) and, if every view is refused, raises a skip that stops the whole source at once with instructions (university VPN or `SCOPUS_INSTTOKEN`; or export from the web interface and `import --source scopus`). Any skip now aborts a source immediately instead of trying the other batches. UNVERIFIED: that STANDARD allows 200 records per page and is not refused too.

**ClinicalTrials.gov.** Every block is now re-checked locally on the title and summary received, because Essie's synonym expansion makes the server-side AND far broader than the seeds.

**The query files** (`01_search/queries/openaire.txt` etc.) show the batches (first eight) and the limit, instead of a first attempt that dropped blocks.

**Size warning.** With `min_blocks` 3 the first combination alone is 92,127 PubMed hits; the union of 20 combinations may be well above 1,000,000. Run `python run.py calibrate` before a long harvest (or set `min_blocks` to `"auto"`): it estimates the total for each k against your target.

## 2026-11-15 (evening): v3.3.1, second search log

**Worked as designed:** OpenAIRE batching (server limit now 3: 120 batches, hits 72/11/48/98 per batch, local filter keeps most), OpenAlex budget batching (6 year slices for $0.99 now, 141 deferred, resume after the reset), PubMed and DOAJ year slicing, OSF (66,520 preprints).

**Bugs the log exposed (mine):**
- **Scopus:** after the fallback to the STANDARD view every query was refused with HTTP 400 `INVALID_INPUT`, at every size down to 0 operators. The only thing that changed at that moment was my guess `count=200` for STANDARD (the status text starts with "E", consistent with "Exceeds the maximum number allowed"). Fixed: count stays 25 in both views. INFERRED, not confirmed: if the error persists the log now shows the full status text (300 characters) after ONE request.
- **The planner treated every HTTP 400 as "query too big"** and sent eight identical failing requests per batch (42, 25, 15, 9, 5, 3, 1, 0 operators), 20 batches in a row. Now refusals that are not about size (`INVALID_INPUT`, syntax, unauthorised, forbidden) are raised at once, and a source that fails the same way 3 batches in a row (`ABORT_AFTER_IDENTICAL_FAILURES`) is stopped with its finished work kept.
- **Europe PMC** answers a long query with HTTP 500 pages, and each probe retried for ~70 s before shrinking. Probes now use `attempts=2` (EPMC, OpenAIRE, ClinicalTrials.gov, Scopus), and EPMC starts with an operator budget of 30 so long queries are batched. Whether the 500 is a size problem or an outage cannot be told from here; the budget is a guess that the adaptive logic corrects.
- `MAX_BATCHES` raised from 300 to 1,000 (OpenAIRE batches are tiny: one request each), so fewer synonyms are trimmed.

**Still open / your call:** DOAJ is batched at an assumed limit of 30 (97 batches); if DOAJ accepts more, raise `config.QUERY_BUDGET["doaj"]`. ClinicalTrials.gov still reports 93,546 server-side hits (now verified locally). Scopus needs the VPN or an institutional token for COMPLETE (abstracts); without it the STANDARD view has no abstracts.

## 2026-11-23: v3.3.3, third search log (min_blocks 5, partial run)

**Calibration worked:** k = 5 gave 71,732 PubMed hits (estimate 143,464 in total); k = 4 would be 681,191 (1.36 M).

**Bugs found in the log (all mine):**
- **DOAJ returned only the first page of every batch.** The adapter asked for `pageSize=100`, DOAJ answers with 50, and the loop stopped as soon as a page was shorter than asked. Every batch therefore kept at most 50 hits (`50/2700`, `50/6294`, `50/1163` ...); only year-sliced batches, whose slices are small, were complete. Fixed: the page size the server really uses is learned from the first answer, paging restarts from page 1 with it (so offsets stay consistent) and it is remembered for the next batch. **Everything DOAJ found in earlier runs is incomplete.** Saved state from earlier versions is discarded automatically (ledger version 4), so the next `search` downloads DOAJ again.
- **OpenAlex with $0 budget** made calls, got HTTP 429 and ended with "stopped after 3 identical failures". Now the adapter raises `Defer` BEFORE any paid call when less than four calls remain; the runner stops that source at once, keeps and returns everything finished earlier, and reports "stopped for today (... resets 2026-11-23T00:00:00Z); N of M batches are saved". A server refusal that only means "quota used up" (`Insufficient budget`, `daily quota`) is treated the same way for every source, not as a failure.
- **OpenAIRE with five blocks per combination:** the AND operators alone need 4 but the limit is 3, so batching was impossible and v3.3 fell back to `online+couple` with one extra OR term, then filtered locally (1,825 hits per batch). New ANCHOR mode: the first `limit` blocks (priority order) are batched with all their terms (room for one OR), the remaining blocks travel with the batch and are verified locally on title + abstract against ALL their terms (`queryplan.anchors`, `Unit.extra`, `use_extra`; every adapter's `local_filter` includes them). Anchors are chosen by the order in the seeds file, not by selectivity: put the most selective blocks first.
- **Log noise:** with more than 20 batches routine lines (page counters, per-batch filters, "0 hits" notices for legitimately empty batches) are hidden; warnings, failures, limits, deferrals and a progress line every 10 batches remain.

**Observed, not changed:** ClinicalTrials.gov still reports 76,685 server-side hits for a five-block AND (its search expands synonyms); every block is verified locally, but each combination downloads those records (~380 requests). OSF screens ~67,000 preprints locally ("at least 5 of 6 blocks", 621 matches after 35,000 screened). Scopus: `ENTITLEMENTS_ERROR: Use of the cursor parameter is restricted` is the institutional login (author: not set up yet).

## 2026-11-23 (later): v3.3.4, a minimal run with min_blocks 6, and easy seed editing

**From the log (6 of 6 blocks = one combination):**
- **Guessed limits removed.** v3.3.x hard-coded 30 operators for Europe PMC and DOAJ, which split ONE combination into 324 and 486 requests that were probably never needed. Only limits a server has told us stay in `config.QUERY_BUDGET` (OpenAIRE: 3). Every other source starts unlimited, probes fail in seconds, a refusal shrinks the query and the size that worked is remembered. A limit is now also remembered after two refusals followed by a success at a smaller size (an outage fails at every size, a single blip is not remembered).
- **DOAJ "0 hits: check the query syntax"** was printed in long runs because the message contained the word "HTTP" (which the quiet filter treats as important). Empty batches are normal; the text no longer contains it and is hidden in long runs.
- **Ctrl-C message** said raw files are kept. What is kept are the finished batches in `01_search/state/`; the message now says so and how to continue.
- **Real bug found by a new test:** after a process kill left a half-written line in the ledger, the next record was appended onto the damaged line and lost. The ledger now starts a new line first, writes `done.json` atomically (temporary file, then rename) and skips a damaged line when reading. Ctrl-C ends the process immediately, so this matters.
- OpenAIRE with 6 blocks: three anchor blocks are batched (14 terms each at most, 882 batches), the other three are verified locally. Yield is small by nature (all six blocks must match: 3,229 PubMed hits). If it is too slow, lower `config.MAX_BATCHES`; anchors follow the order of the blocks in the seeds file.

**Editing seeds.** Block names and words are normalised instead of rejected (`Well Being` becomes `well_being`; `"effect, outcome"` in one string becomes two words); a `required` block that you deleted is dropped quietly; `min_blocks` above the number of blocks is clamped (and `seeds list` says so). The file carries a `_help` note. New commands: `seeds add --block NAME words...` (new blocks go last, existing blocks get the words appended), `seeds remove --block NAME` (delete a block), `seeds remove --block NAME word...` (delete words; an empty block disappears), `seeds order NAME NAME ...` (priority), `seeds required NAME ...|none`, plus the existing `list`, `edit`, `set`, `threshold`. Friendly messages instead of tracebacks.

**The synonym cache is per seed word** (algorithm version 3; the first run after updating asks Datamuse once for every word). Adding a block or a word asks only about the new words, removing one asks nothing, changing the `topics` hint or `--refresh` asks again for all, and a Datamuse failure keeps the words fetched before it. Calibration and saved batches follow the terms automatically.
