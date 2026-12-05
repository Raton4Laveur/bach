The simplest setup in VS Code is a .env file in your project folder plus python-dotenv.

1. Create the .env file in the project root (same folder as pubmed_search.py):

NCBI_API_KEY=your_key_here

2. Keep it out of git. If you use git, add this line to .gitignore so the key never gets committed:

.env

3. Install the loader:

pip install python-dotenv

4. Add two lines at the top of pubmed_search.py, right after the other imports and before API_KEY = ... is read:

python
from dotenv import load_dotenv
load_dotenv()

That’s it. os.environ.get("NCBI_API_KEY") in the script will now pick up the value. If the key is missing or misnamed, the script still runs, just at the slower 3 requests per second limit. You can add a quick print(bool(API_KEY)) to confirm it loaded.

Alternative without a package: set it in the VS Code terminal for the current session.

Windows PowerShell: $env:NCBI_API_KEY="your_key_here"
macOS/Linux: export NCBI_API_KEY=your_key_here

Then run python pubmed_search.py from that same terminal. The variable disappears when you close the terminal, which is why the .env file is more convenient.

Two VS Code tips:

Make sure the Python interpreter selected in the bottom right (or via Ctrl+Shift+P → “Python: Select Interpreter”) is the one where you ran pip install. Otherwise you’ll get “module not found” errors.
Run the script with the working directory set to the project root, so load_dotenv() finds the .env file and the 01_search/ folder lands where you expect.

OpenAlex is returning 429s, which confirms it was throttling you. I loosened it per your point, and it pushed back. I still don’t know whether it’s rate or budget, but the script now tells you.

What the docs say

Rate ceiling: OpenAlex documents 100 requests per second, so 15 per second with 12 workers should have been fine.
Daily budget: a free key gets a $1/day budget, and a list call costs about $0.0001. At 100 results per page, your 39,860 hits is about 400 calls, or $0.04. That’s tiny, unless your search-filter queries cost far more than the docs suggest or your earlier test runs used more than I think.

Neither explanation fits cleanly, so the script now collects evidence instead of guessing.

What changed in lit_search.py

Server’s reason shown: the first retry of each failed request now prints OpenAlex’s own error message, so you’ll see whether it says “rate” or “budget”.
Budget printout: at the start it calls OpenAlex’s /rate-limit endpoint and prints your remaining budget.
Gentler defaults: OA_RATE is now 6 requests per second and OA_WORKERS is 4. Retries also get random jitter, so workers don’t all retry in lockstep. Raise the two values again only if the log stays clean.

What to run: python lit_search.py search --sources openalex on its own, so the output isn’t mixed with PubMed. Paste the first lines here, especially the rate-limit status line and the first server says: message. If the budget is the problem, we’d rather wait for it to reset than spend more calls on retries.

Europe PMC: your run still showed [epmc] 500/688, so it’s still returning the wrong number of results. I still need the output of python lit_search.py diagnose.

Lit search
PY 

[openalex] rate-limit status: {"api_key":"0P4...ove","is_grandfathered":false,"rate_limit":{"daily_budget_usd":1,"daily_used_usd":0.244,"daily_remaining_usd":0.756,"prepaid_balance_usd":0,"prepaid_remaining_usd":0,"prepaid_expires_at":null,"resets_at":"2026-10-16T00:00:00.000Z","resets_in_seconds":50254,"endpoint_costs_usd":{"singleton":0,"list":0.0001,"search":0.001,"search_rerank":0.002,"rerank_extra":0.001,"content":0.01,"semantic":0.001,"text":0.01},"credits_limit":10000,"credits_used":2440,"credits_remaining":7560,"onet
[pubmed] 13510 hits
[openalex] 39860 hits in 60 year slices (health/psychology fields only)
[openalex] HTTP 429, retry 1/6 in 2s | server says: '{"error":"Rate limit exceeded","message":"Your query uses 35 boolean operators (OR/AND/NOT). Broad boolean searches are heavy for our search cluster, so queries with more than 5 operators are limited '
[pubmed] 1964-1995: 72 hits
[epmc] 500/688
[openalex] HTTP 429, retry 1/6 in 2s | server says: '{"error":"Rate limit exceeded","message":"Your query uses 35 boolean operators (OR/AND/NOT). Broad boolean searches are heavy for our search cluster, so queries with more than 5 operators are limited '
[openalex] HTTP 429, retry 1/6 in 1s | server says: '{"error":"Rate limit exceeded","message":"Your query uses 35 boolean operators (OR/AND/NOT). Broad boolean searches are heavy for our search cluster, so queries with more than 5 operators are limited '
[epmc] 688/688
[pubmed] batch 1/1
[openalex] HTTP 429, retry 2/6 in 3s
[epmc] 688/688
[epmc] done: 688 records (reported hits: 688)
[pubmed] 1996-2011: 906 hits
[openalex] HTTP 429, retry 1/6 in 2s | server says: '{"error":"Rate limit exceeded","message":"Your query uses 35 boolean operators (OR/AND/NOT). Broad boolean searches are heavy for our search cluster, so queries with more than 5 operators are limited '
[openalex] HTTP 429, retry 1/6 in 1s | server says: '{"error":"Rate limit exceeded","message":"Your query uses 35 boolean operators (OR/AND/NOT). Broad boolean searches are heavy for our search cluster, so queries with more than 5 operators are limited '
[pubmed] batch 5/5
[openalex] HTTP 429, retry 1/6 in 1s | server says: '{"error":"Rate limit exceeded","message":"Your query uses 35 boolean operators (OR/AND/NOT). Broad boolean searches are heavy for our search cluster, so queries with more than 5 operators are limited '
[openalex] 25 pages fetched (~2500 of 39860 records)
[openalex] HTTP 429, retry 1/6 in 1s | server says: '{"error":"Rate limit exceeded","message":"Your query uses 35 boolean operators (OR/AND/NOT). Broad boolean searches are heavy for our search cluster, so queries with more than 5 operators are limited '

That output explains it. OpenAlex told us the reason: your query has 35 Boolean operators, and it limits queries with more than 5 operators because they’re heavy for its search cluster. The message got cut off at the point where it would have said how it limits them, so I don’t know the exact limit. The script now prints the full message once and adapts to it.

Your budget: $0.244 of $1.00 is used today, and the reset is at 2026-10-16 00:00 UTC. Calls with a search filter cost $0.001, ten times a plain list call. Your full pull is about 400 pages, so roughly $0.40. One complete run fits in what’s left, but two don’t. Please don’t re-run OpenAlex repeatedly until the reset.

What changed in lit_search.py

Adaptive throttling: a 429 now halves the request speed (at most once per second), and each success speeds it back up. It finds the server’s actual limit without me guessing, and logs 429 received, throttling to ~X req/s.
Full server message: the first 429 prints the full text of OpenAlex’s explanation, up to 700 characters.
Budget check before downloading: it reads your remaining budget, estimates the cost of the pull, and stops without downloading anything if the estimate exceeds what’s left.
Cheaper pages: it tries 200 results per page, which halves the cost if OpenAlex allows it, and falls back to 100 if not.
Failed years are kept: if one year fails after all retries, the other years’ records are kept and the failed years are listed in the log (incomplete_years). Before, one failure threw everything away.

I tested all of this against a mock server, not the live API.

The current run: the paste ends mid-run, with pages being fetched slowly. If it’s still making progress, let it finish. Those pages are already paid for, and the changes only apply to the next run.

Europe PMC: it’s still showing 500/688, so it’s still returning the wrong number of results. I still need the output of python lit_search.py diagnose. It’s cheap and only prints counts, but it does run one OpenAlex count per row, so run it after the reset or skip the OpenAlex column by leaving OPENALEX_API_KEY unset for that run.

Lit search
PY 

blocks                        pubmed      epmc  epmc+SRC:MED  openalex
online                        756010    131294        124345   9886466
couple                        895532     78713         73792   4770485
intervention                 6653255   6892441       6378673  23735529
online+couple                  34586      1351          1210    241229
online+couple+intervention     13510       688           667     85099

Europe PMC contains all of PubMed, so its count should be >= PubMed's (roughly). The first row where it collapses shows which block's translation is wrong.
PS C:\Users\leone\Desktop\AUFBAU_KEK\_BACHELORARBEIT>

The table pins this down, and it also shows a precision problem in your PubMed query that I’ll come back to below.

Intervention block: Europe PMC 6.89M vs PubMed 6.65M. This is fine.
Couple block: Europe PMC 79k vs PubMed 896k.
Online block: Europe PMC 131k vs PubMed 756k.

The intervention block looks healthy, but I think that’s misleading. Its huge words (“therapy”, “trial”) drown out any single term that misbehaves, such as the wildcards. The two blocks that collapse each contain something the intervention block doesn’t: MeSH terms in both, and in the couple block wildcard terms where nothing masks them. I can’t tell which from block totals alone, so I’m adding a per-term comparison.