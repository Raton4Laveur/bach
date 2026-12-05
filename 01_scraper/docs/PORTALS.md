# Browser databases: record once, replay (PsycINFO, Embase, CINAHL, CENTRAL, Web of Science, ICTRP)

No selector is guessed anywhere. Every library's page is different, so you show the program ONE search and
ONE export per platform, and it replays exactly that with the generated query. About 5 minutes per platform.

**Before you start:** check your library's terms for automated access, and use the university network/VPN as
usual. The browser is always visible; YOU log in (SSO / MFA) and solve any captcha. The replay pauses between steps
and stops at the first captcha / block page (nothing is retried).

## One-time, per platform (example: psycinfo)

1. `.env`: `PSYCINFO_START_URL=<the library link that opens PsycINFO>` (others: `EMBASE_`, `CINAHL_`, `CENTRAL_`,
   `WOS_START_URL`; ICTRP defaults to the public WHO portal).
2. `python run.py portal login --platform psycinfo` : log in in the window, press Enter in the terminal. The session is
   kept in `.auth/psycinfo/` (git-ignored). Passwords are never stored by the program.
3. `python run.py portal record --platform psycinfo` : a browser and the Playwright Inspector open, already logged in.
   - Type exactly **`@@QUERY@@`** into the search box.
   - Run the search, use the platform's own **export** (RIS, or CSV with abstracts; all results).
   - Close the window. The recording is saved to `recordings/psycinfo.py` and scanned: it is rejected if it contains a
     password field or never typed `@@QUERY@@`.
4. `python run.py portal run --platform psycinfo --dry-run` : shows the steps and the query that would be typed.

## Every time

`python run.py portal run --platform psycinfo` (or `--platform all` for every platform that has a recording) replays the steps,
once PER BLOCK COMBINATION ("at least k of the blocks" = several searches; `--combos N` replays only the first N), saves the downloads to `exports/<platform>/<time>/`, imports them (`import`) and re-merges into the deduplicated table.

## Which query text each platform gets

psycinfo: `ebsco_psycinfo.txt` (EBSCO syntax; if your PsycINFO is Ovid set `PSYCINFO_QUERY_FILE=ovid.txt`, but Ovid takes
the query line by line, so record one line per step), embase: `embase_com.txt`, cinahl: `ebsco_cinahl.txt`,
central: `central.txt` (syntax unverified: check the hit count), wos: `wos.txt`, ictrp: `ictrp.txt`.
The text is generated fresh from your seeds on every run.

## Troubleshooting

- *"No recording"*: do step 3. *"mentions a password field"*: run `portal login` first, then record again.
- *Export capped (e.g. 1,000 per file)*: record the export of the first chunk, then ask for slicing by year (placeholders
  `@@YEAR_FROM@@` / `@@YEAR_TO@@` are supported in recordings).
- *STOPPED: block page detected*: wait, solve it by hand with `portal check`, run again. Do not loop.
- Selectors change when the platform is redesigned: record again.
