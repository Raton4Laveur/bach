# Plan: Rebuild the DOI -> PDF harvester for ~200,000 papers

## Instructions for the AI reading this
You are refactoring an existing Python script (`run_harvester()` in the current file) into a small, robust, resumable project. Work through the phases **in order**, one phase at a time. After each phase, make sure the code runs before moving on. Keep every module small. Do not add features that are not listed here without asking. Do not remove the "skip if already downloaded" behavior.

## 1. Goal
Input: a CSV of citations with a `doi` column (up to ~200,000 rows).
Output: as many legally open-access PDFs as possible in `data/pdfs/`, plus a status record for every DOI.
Constraints:
- Must be **fast**: use the full allowed rate limits of every service, in parallel.
- Must save **each PDF immediately** and record each result immediately (no end-of-run saving).
- Must be **resumable**: killing and restarting at any moment loses nothing and repeats nothing.
- Must **not run forever**: it needs clear stop conditions and a progress/ETA display.
- Must stay polite: per-host limits, backoff, honest User-Agent with contact email.

## 2. Problems in the current code (fix all of these)
1. Fully sequential: one DOI at a time, one HTTP request at a time. Throughput is roughly 1 DOI per 2-4 seconds, so 200k DOIs would take about a week.
2. `time.sleep(1)` after every DOI regardless of what was requested, which wastes the rate limit.
3. Uses `Unpywall.get_pdf_link`, which costs one API call per DOI and returns only a single URL. If that one URL fails, the DOI is marked failed even though other OA locations exist.
4. Results are only written to the log at the very end. A crash loses the whole log.
5. Failed DOIs are never retried and the failure reason is not distinguished (404 vs timeout vs paywall HTML).
6. `response.content` loads the entire PDF into memory; no streaming, no `.part` temp file, so crashes can leave corrupt PDFs.
7. `safe_name = doi.replace('/', '_').replace('.', '_')` can collide (e.g. `10.1/a_b` and `10.1/a.b`). Also 200k files in a single folder is slow on many filesystems.
8. DOIs are not normalized (case, `https://doi.org/` prefix, whitespace) and duplicates are not removed.
9. `import requests` sits inside the loop; the email address is hard-coded in the source.
10. Rows with empty/NaN DOIs are skipped silently and not logged.
11. No stop conditions, no ETA, no disk-space check.

## 3. Target architecture
Two decoupled stages sharing one SQLite database (`data/harvest.db`, WAL mode). This is the central design decision.

```
CSV -> [Stage 0: ingest/normalize/dedupe] -> SQLite
SQLite -> [Stage 1: resolve DOI -> candidate PDF URLs] -> SQLite
SQLite -> [Stage 2: download PDFs concurrently] -> disk + SQLite
SQLite -> [Stage 3: report / export CSV log]
```

Use `asyncio` with `aiohttp` (or `httpx`) for stages 1 and 2. Use `sqlite3` (or `aiosqlite`) for state. Keep `tqdm` for progress.

### Suggested file layout
```
harvester/
  config.py        # dataclass/YAML config + CLI args (argparse)
  db.py            # schema + helper functions (all SQL lives here)
  ingest.py        # Stage 0
  resolve.py       # Stage 1 (OpenAlex batch + Unpaywall fallback)
  download.py      # Stage 2
  ratelimit.py     # token bucket + per-host limiter + circuit breaker
  report.py        # Stage 3 + summary stats
  main.py          # CLI entrypoint: ingest | resolve | download | report | all
```

## 4. Phases

### Phase 1: Config and state (db.py, config.py, ingest.py)
- Read email from env var `CONTACT_EMAIL` (fail with a clear message if missing). Remove it from source code.
- CLI flags: `--csv`, `--pdf-dir`, `--db`, `--concurrency`, `--max-runtime-minutes`, `--max-downloads`, `--limit` (for test runs), `--retry-failed`.
- SQLite table `papers`:
  - `doi TEXT PRIMARY KEY` (normalized)
  - `status TEXT` one of: `pending`, `resolved`, `no_oa`, `downloaded`, `failed_temp`, `failed_perm`
  - `candidates_json TEXT` (list of candidate PDF URLs, best first, with source name)
  - `attempts INTEGER`, `last_error TEXT`, `next_retry_at REAL`
  - `file_path TEXT`, `sha256 TEXT`, `bytes INTEGER`, `updated_at REAL`
- Normalization: strip whitespace, lowercase, strip `https://doi.org/`, `http://dx.doi.org/`, and `doi:` prefixes. Drop invalid DOIs (must match `^10\.\d{4,9}/\S+$`) but record them in the table as `failed_perm` with `last_error='invalid_doi'` so nothing disappears silently.
- Deduplicate on insert (`INSERT OR IGNORE`). Re-running ingest must be safe and must not reset existing rows.
- File naming: shard by hash, e.g. `sha1(doi)[:2]/sha1(doi)[2:4]/<url-safe-doi>.pdf`, where `url-safe-doi = urllib.parse.quote(doi, safe='')`. This is collision-free and keeps directories small.
- Commit to SQLite in small batches (every ~50 rows or 5 seconds), not per row and not at the end.

### Phase 2: Fast resolution (resolve.py)
Goal: find candidate PDF URLs for 200k DOIs with as few API calls as possible.

**Primary: OpenAlex (batched).**
- Query `https://api.openalex.org/works?filter=doi:<doi1>|<doi2>|...&per-page=50&mailto=<email>&select=doi,open_access,best_oa_location,locations` with up to 50 DOIs per request. That is ~4,000 requests for 200k DOIs instead of 200,000.
- From each work collect every `pdf_url` from `best_oa_location` and `locations` where `is_oa` is true, ordered best first, de-duplicated. Store as `candidates_json`.
- DOIs that OpenAlex returns nothing for stay `pending` for the fallback.

**Fallback: Unpaywall REST API directly** (not the `unpywall` wrapper).
- `GET https://api.unpaywall.org/v2/<doi>?email=<email>` returns `best_oa_location` and `oa_locations`; collect all `url_for_pdf` values.
- Only call it for DOIs OpenAlex could not resolve. Unpaywall's documented limit is about 100,000 calls per day; track a daily counter in SQLite and stop the fallback stage when it reaches ~90,000 so the run never gets blocked. (Verify the current limits in the official docs at the start of implementation and put the numbers in config, not hard-coded.)

**Optional extra fallbacks, implement only after everything else works:** Europe PMC (PMCID PDFs), arXiv (if DOI is `10.48550/arxiv.*`, the PDF is `https://arxiv.org/pdf/<id>`), CORE. Each one is a small function returning a list of URLs.

Rules for all resolvers:
- Run concurrently with a shared token-bucket rate limiter (see Phase 4).
- Handle HTTP 429 / 5xx with exponential backoff + jitter, and honor `Retry-After`.
- Mark DOI `resolved` (has candidates) or `no_oa` (all sources checked, nothing found). Write to the DB as results come in.

### Phase 3: Fast, safe downloading (download.py)
- Worker pool with a global concurrency limit (default 32) **and** a per-host limit (default 3 concurrent, plus a minimum delay of ~0.5s between requests to the same host). Hosts like `europepmc.org`, `arxiv.org`, `ncbi.nlm.nih.gov` get explicit stricter entries in config.
- For each `resolved` paper: try its candidate URLs **in order** until one works.
- Download with streaming (`async for chunk in resp.content.iter_chunked(64KB)`) to `<path>.part`:
  - Check the first bytes are `%PDF` before writing more; abort immediately otherwise (many "PDF" links are HTML landing pages).
  - Enforce a max size (default 100 MB) and a total timeout per file (default 60s) plus a connect timeout (10s).
  - On success: compute sha256 while streaming, `fsync`, then atomic `os.replace(part, final)`.
  - Always clean up `.part` files on failure; at startup delete any leftover `.part` files.
- Immediately after each file finishes, update the DB row (`downloaded` + path + sha256 + bytes). This is the "save continually" requirement.
- Duplicate content: if the sha256 already exists in the DB for another DOI, delete the new file and point this DOI to the existing path.
- Error classification:
  - Temporary (timeout, 429, 5xx, connection reset): `failed_temp`, increment `attempts`, set `next_retry_at` with exponential backoff; give up after 4 attempts (`failed_perm`).
  - Permanent (404, 410, 401/403 on every candidate, not-a-PDF on every candidate): `failed_perm` with a short reason.
- Respect `Retry-After` on 429/503 and pause only that host, not the whole program.
- Use an honest User-Agent: `OAHarvester/1.0 (mailto:<email>)`. Do not pretend to be a browser.
- Only fetch URLs that came from the OA resolvers. Do not try to bypass paywalls, login pages, or shadow libraries.

### Phase 4: Rate limiting and adaptive speed (ratelimit.py)
- `TokenBucket(rate, burst)` async class for API calls (OpenAlex, Unpaywall).
- `HostLimiter`: per-host semaphore + minimum interval.
- `CircuitBreaker` per host: after 10 consecutive failures, pause that host for 5 minutes; after 3 pauses, skip that host for the rest of the run and record `host_blocked` as the reason.
- Adaptive concurrency (simple AIMD): if the last 100 requests had < 5% errors, raise global concurrency by 2 (up to the configured max); if > 20% errors or any 429, halve it.
- Keep one shared `aiohttp.ClientSession` with a `TCPConnector(limit=..., limit_per_host=...)` and DNS caching.

### Phase 5: Not running forever (stop conditions and visibility)
- `--max-runtime-minutes`, `--max-downloads`, and `--limit` all trigger a **graceful** shutdown: stop taking new work, let in-flight downloads finish (max 30s), commit, exit with a summary.
- Handle `SIGINT`/`SIGTERM` the same graceful way. Ctrl+C must never corrupt anything.
- Stall detector: if no successful download in 10 minutes while workers are active, print a warning and stop.
- Disk check before starting and every 1,000 downloads: stop if free space < 10 GB. Expect roughly 200-400 GB for 200k PDFs at typical sizes; print an estimate at startup based on the average size so far.
- Progress bar with live stats: resolved / downloaded / no_oa / failed, current PDFs per minute, ETA, and the daily API usage counter.
- Stop automatically when nothing is left to do: all papers are in a terminal state (`downloaded`, `no_oa`, `failed_perm`).

### Phase 6: Reporting (report.py)
- `python main.py report` writes `data/download_log.csv` from the DB (`doi, status, file_path, bytes, sha256, attempts, last_error`) and prints a summary: counts per status, top 10 failure reasons, top 10 failing hosts, success rate, total size.
- Also write `data/failed_for_manual_review.csv` containing `no_oa` and `failed_perm` DOIs so the user can chase them via a library or interlibrary loan.
- The CSV log can be regenerated at any time, even while the harvester is running (read-only query).

### Phase 7: Tests and verification
- Unit tests (pytest) for: DOI normalization, filename generation (no collisions on tricky DOIs such as `10.1/a_b` vs `10.1/a.b`), PDF magic-byte check, retry/backoff scheduling, DB resumability.
- Integration test with a local fake HTTP server (aiohttp test server) that serves: a valid PDF, an HTML page, a 404, a 429 with `Retry-After`, a slow response, and a truncated download. Assert correct statuses and that no `.part` files remain.
- Dry run on `--limit 200` against real services before any large run. Verify the log, throughput, and that killing the process mid-run and restarting continues cleanly.

## 5. Expected performance (targets to check against)
- Resolution of 200k DOIs through OpenAlex batching: roughly 4,000 requests, which should take well under an hour at modest concurrency.
- Downloads: with ~32 concurrent workers and per-host limits, aim for at least 3-10 PDFs/second sustained (roughly 10k-35k per hour). Realistically only about 40-60% of DOIs will have an OA PDF, so plan for ~80k-120k PDFs, not 200k. Say this in the final summary instead of pretending the target is reachable.
- The whole run should finish in about 1-2 days of wall time, not indefinitely, and the user can stop and resume at will.

## 6. Acceptance criteria
- [ ] Killing the program with `kill -9` at any point and restarting loses no finished PDFs and re-downloads nothing.
- [ ] A PDF appears on disk and in the DB within seconds of finishing, not at the end of the run.
- [ ] No file ever exists in `data/pdfs/` that does not start with `%PDF`.
- [ ] No `.part` files remain after a clean or unclean shutdown + restart.
- [ ] Every input DOI ends in exactly one terminal status with a reason.
- [ ] Per-host and API rate limits are never exceeded (no sustained 429s).
- [ ] `--max-runtime-minutes 5` really stops within about 5.5 minutes with a summary.
- [ ] Email address is not present anywhere in the source code.

## 7. Notes for the AI doing the work
- Prefer standard library + `aiohttp`, `tqdm`, `pandas` (ingest only). Avoid heavy frameworks.
- Put all SQL in `db.py`; other modules call small helper functions.
- Write the code in small functions with docstrings and type hints.
- When an API detail is uncertain (exact rate limits, response field names), check the official docs for OpenAlex and Unpaywall and put the values in `config.py`, with a comment pointing to the doc URL.
- At the end of each phase, print what was done and what command the user can run to test it.
