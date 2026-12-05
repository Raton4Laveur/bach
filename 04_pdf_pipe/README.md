# OA Harvester

Feed it a CSV of citations, get the legally open-access PDFs. Built to be **fast for a short run**,
**resumable at any moment**, and polite to every server it talks to.

```
CSV -> ingest -> SQLite --+--> resolve (OpenAlex -> Europe PMC -> Unpaywall) --+
                          |                                                    |  overlapped
                          +--> download (per-host queues, 48 parallel) <-------+
                                      |
                           <doi>_<hash>.pdf   +  data/download_log.csv
```

## What changed in this fix
* **Root cause of "mapped but nothing downloads":** 97% of the CSV rows have a PMCID and were seeded with one URL,
  Europe PMC's `ptpmcrender.fcgi`, which Europe PMC decommissioned in 2026 (it accepts the request and sends 0 bytes).
  The failures were treated as temporary, so papers sat behind backoff timers/circuit breakers and the OpenAlex/Unpaywall
  fallback was never reached.
* Seeds are now the PMC Open Access bucket on AWS + Europe PMC `?pdf=render`; if every seeded URL fails the paper goes
  **immediately** to OpenAlex/Europe PMC/Unpaywall. Paused/dead hosts no longer clog the queue; a race that could leave papers
  stuck in `downloading` is fixed; API errors are logged instead of silently deferred; secrets removed from the source.
* `python -m harvester diagnose --limit 5` shows, per paper, what each source returns on *your* network.

## Quick start
```bash
pip install -r requirements.txt
cp .env.example .env   # then put CONTACT_EMAIL / OPENALEX_API_KEY in it
export CONTACT_EMAIL=you@example.org       # required by OpenAlex / Unpaywall (polite pool)
# export OPENALEX_API_KEY=...              # optional; use it if OpenAlex asks for one

python -m harvester run --limit 50         # 1) small test run first
python -m harvester run --max-runtime-minutes 60     # 2) real run, hard stop after 1 h
python -m harvester status                 # progress any time (even while running)
python -m harvester report                 # writes data/download_log.csv + failed_for_manual_review.csv
```
Stop with **Ctrl+C** whenever you like (second Ctrl+C = force). Start the same command again to resume;
nothing finished is ever fetched twice.

### CSV format
Needs a `doi` column. Optional and used automatically: `pmcid` (PDF straight from Europe PMC, no API lookup
needed), `oa_pdf_url` (tried first), `pmid`. Rows with a PMCID but no DOI are fine. Bad rows are kept in the
log as `failed_perm` (`invalid_doi` / `no_identifier`) - nothing disappears silently.

## Commands
| command | what it does |
|---|---|
| `run` (default) | ingest + resolve + download, overlapped, then report |
| `ingest` / `resolve` / `download` | single stages |
| `report` / `status` | CSV exports / live summary |

Useful flags: `--max-runtime-minutes N`, `--max-downloads N`, `--limit N` (ingest first N rows),
`--concurrency 48`, `--retry-failed` (also re-checks `no_oa`), `--csv`, `--pdf-dir`, `--db`, `--fsync`, `--no-progress`.
All tuning knobs (per-host limits, timeouts, budgets, backoff) are in `harvester/config.py`.

## Why it is fast
* **Seeds without API calls**: a `pmcid` / `oa_pdf_url` in the CSV goes straight to the downloader; OpenAlex etc. are
  only asked if every seeded URL failed.
* **Batched lookups**: OpenAlex 50 DOIs/request, Europe PMC 25 DOIs/request; Unpaywall (1 DOI/request) only for the rest,
  with a persistent daily budget (default 90k).
* **Overlapped stages**: downloads start while the resolver is still working.
* **No head-of-line blocking**: one queue per host, served round-robin, so a slow or rate-limited host never stalls the others.
* **Adaptive**: global concurrency shrinks on errors/429 and grows back (AIMD); `Retry-After` pauses only that host;
  a circuit breaker parks hosts that keep failing.
* **Better recall**: tries *all* OA locations of a paper, and follows `citation_pdf_url` on publisher landing pages.
* The code itself sustains >1,000 PDFs/s against a local server, so the remote hosts' politeness limits are the only bottleneck.

## Safety / correctness
Streamed to `.part` then atomic rename; `%PDF-` magic check; size/time limits; Content-Length check; SHA-256 de-duplication;
every result committed to SQLite immediately; `kill -9` safe (stale `downloading` rows and `.part` files are recovered on start,
finished files are re-adopted without re-downloading). Stops on: `--max-runtime-minutes`, `--max-downloads`, Ctrl+C/SIGTERM,
a 10-minute stall, or low disk (< 5 GB). Only legitimate OA sources; shadow-library hosts are hard-blocked (test run disagrees).
Honest `User-Agent` with your contact email.

## Statuses
`pending` -> `resolved` -> `downloading` -> **`downloaded`** | `no_oa` (nothing open found) | `failed_temp` (will retry, backoff) | `failed_perm`
(see `last_error`, e.g. `http_403`, `html_no_pdf_link`, `all_candidates_failed`).

## Remote storage (prototype: ON)
I used my NAS directly mounted to Windows as a drive to store the pdfs remotely

Uploads run in the worker threads (overlapping other downloads); a failed upload never loses the PDF (it is flagged `upload_failed`).
The remote URI is stored in the `remote_uri` column.

## Tests
`python -m unittest discover -s tests -v` - 30 tests against a local fake publisher/OpenAlex/Europe PMC/Unpaywall server, including
kill -9 resume, Ctrl+C, per-host limits, retries, duplicates, truncated/HTML/403/429 cases. No network needed.

## Layout
```
harvester/  config.py db.py util.py ingest.py resolve.py fetch.py download.py ratelimit.py http.py storage.py report.py pipeline.py main.py
tests/      fakeserver.py test_harvester.py        docs/PLAN.md   data/raw_citations.csv
```
