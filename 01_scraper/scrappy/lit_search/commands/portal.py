"""`portal`: record once, replay with the generated query, import and merge (see portal/__init__.py).

  python run.py portal login  --platform psycinfo   1. log in yourself (SSO/MFA); the session is kept
  python run.py portal record --platform psycinfo   2. do ONE search + export by hand while recording;
                                                       type  @@QUERY@@  into the search box
  python run.py portal run    --platform psycinfo   3. replay with the generated query -> import -> merge
  python run.py portal run    --platform psycinfo --dry-run    show the steps and the query, no browser
  python run.py portal check  --platform psycinfo   reachable? still logged in?
"""

import os
import re
import subprocess
import sys
from datetime import datetime

from lit_search import config, query
from lit_search.portal import PLATFORMS
from lit_search.portal import recording as rec
from lit_search.portal.base import (
    AUTH_DIR, Blocked, check_page, ensure_logged_in, human_pause, launch, looks_like_login, write_portal_log,
)

INSTRUCTIONS = """
Recording {platform}: a browser and the Playwright Inspector open, already logged in.
  1. Search box: type exactly   {token}   (the code replaces it with the generated query)
  2. Run the search, then use the platform's own EXPORT (RIS / CSV with abstracts, all results).
     If it caps the export, record ONE export; slicing by year can be added later.
  3. Close the browser window when the export file has downloaded.
Do NOT type your password during recording: log in first with `portal login`.
"""


def recording_path(platform):
    return config.PROJECT_ROOT / "recordings" / f"{platform}.py"


def start_url(platform):
    cfg = PLATFORMS[platform]
    url = (os.environ.get(cfg["url_env"]) or "").strip() or cfg.get("default_url")
    if not url:
        raise SystemExit(f"{cfg['url_env']} is not set in .env (the library link that opens {platform}).")
    return url


def query_variants(platform):
    """[(combination label, query text)] generated NOW from the seeds, one per block combination
    ("at least k of the blocks" = a union of searches). Never a stale file."""
    cfg = PLATFORMS[platform]
    fname = (os.environ.get(f"{platform.upper()}_QUERY_FILE") or "").strip() or cfg["query_file"]
    known = [f for f, _l, _t in query.manual_queries()]
    if fname not in known:
        raise SystemExit(f"No generated query called {fname}. Known: {known}")
    return query.manual_variants(fname)


def query_text(platform):
    """All variants as one text (what the import log records for PRISMA-S)."""
    v = query_variants(platform)
    return v[0][1] if len(v) == 1 else "\n\n".join(f"# combination {i}/{len(v)}: {label}\n{q}" for i, (label, q) in enumerate(v, 1))


def login(platform):
    url = start_url(platform)
    pw, ctx = launch(platform)
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url)
        input(f"Log in to {platform} in the browser window (SSO / MFA), then press Enter here... ")
    finally:
        ctx.close()
        pw.stop()
    print(f"Session saved in {AUTH_DIR / platform} (git-ignored). Next: portal record --platform {platform}")


def record(platform):
    url = start_url(platform)
    path = recording_path(platform)
    path.parent.mkdir(parents=True, exist_ok=True)
    print(INSTRUCTIONS.format(platform=platform, token=rec.TOKEN_QUERY))
    cmd = [sys.executable, "-m", "playwright", "codegen", "--target", "python", "-o", str(path),
           "--user-data-dir", str(AUTH_DIR / platform), url]
    subprocess.run(cmd, check=False)
    if not path.is_file():
        raise SystemExit("No recording was written.")
    issues = rec.scan(path.read_text(encoding="utf-8"))
    if issues:
        print("PROBLEMS with this recording:\n  - " + "\n  - ".join(issues))
        raise SystemExit(f"Fix and record again (file kept for inspection: {path})")
    print(f"Recording saved: {path}\nTry it without a browser:  portal run --platform {platform} --dry-run")


def _prepare(platform, max_combos=0):
    """(steps per combination, text for the log): one replay per block combination."""
    path = recording_path(platform)
    if not path.is_file():
        raise SystemExit(f"No recording for {platform}: run `portal record --platform {platform}` first ({path}).")
    src = path.read_text(encoding="utf-8")
    issues = rec.scan(src)
    if issues:
        raise SystemExit(f"{path}: " + "; ".join(issues))
    base = rec.load_steps(src)
    variants = query_variants(platform)
    if max_combos:
        variants = variants[:max_combos]
    plans = []
    for label, text in variants:
        steps, hits = rec.substitute(base, {rec.TOKEN_QUERY: text})
        if not hits.get(rec.TOKEN_QUERY):
            raise SystemExit(f"{path}: {rec.TOKEN_QUERY} was not found in any step")
        plans.append((label, text, steps))
    return plans


def run(platform, dry_run=False, do_merge=True, max_combos=0):
    plans = _prepare(platform, max_combos)
    text = "\n\n".join(f"# {label}\n{t}" for label, t, _ in plans)
    if dry_run:
        print(f"{len(plans)} search(es) on {platform} (one per block combination). First query ({len(plans[0][1])} characters):")
        print(f"{plans[0][1][:600]}{' ...' if len(plans[0][1]) > 600 else ''}\n\nSteps replayed for each:")
        print("\n".join(rec.describe(plans[0][2])))
        print(f"\nCombinations: {[label for label, _, _ in plans]}")
        return []
    from playwright.sync_api import expect  # imported late: playwright is optional

    url = start_url(platform)
    out_dir = config.PROJECT_ROOT / "exports" / platform / datetime.now().strftime("%Y%m%d-%H%M%S")
    downloads = rec.Downloads(out_dir)
    pw, ctx = launch(platform)
    blocked = ""
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        downloads.attach_context(ctx, page)
        page.goto(url)
        ensure_logged_in(page, lambda p: not looks_like_login(p.url))
        check_page(page)
        ns = {"page": page, "context": ctx, "expect": expect, "re": re}
        for i, (label, _t, steps) in enumerate(plans, 1):
            print(f"[{platform}] search {i}/{len(plans)}: {label}")
            rec.execute(steps, ns, pause=lambda: human_pause(1.5, 4.0),
                        check=lambda: [check_page(p) for p in ctx.pages], after=downloads.flush)
            human_pause(4.0, 9.0)  # a longer pause between two searches
    except Blocked as e:
        blocked = str(e)
    finally:
        downloads.flush()
        ctx.close()
        pw.stop()
    write_portal_log(out_dir / "portal_log.json", platform=platform, query=text, files=downloads.saved, stopped=blocked)
    if blocked:
        print(f"STOPPED: {blocked}\nNothing was retried. {len(downloads.saved)} file(s) were saved before the stop.")
    if not downloads.saved:
        raise SystemExit("Nothing was downloaded. Does the recording include the export step?")
    from lit_search.commands import importer
    from lit_search.commands import merge as merge_cmd

    importer.run(PLATFORMS[platform]["source"], downloads.saved, text)
    if do_merge:
        merge_cmd.run()
    return downloads.saved


def check(platform):
    pw, ctx = launch(platform)
    try:
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(start_url(platform))
        ensure_logged_in(page, lambda p: not looks_like_login(p.url))
        check_page(page)
        print(f"{platform}: reachable and logged in at {page.url}")
    except Blocked as e:
        raise SystemExit(f"{platform}: {e}")
    finally:
        ctx.close()
        pw.stop()


def ready_platforms():
    """Platforms that have a recording AND a start URL: what `portal run --platform all` replays."""
    out = []
    for p, cfg in PLATFORMS.items():
        if recording_path(p).is_file() and ((os.environ.get(cfg["url_env"]) or "").strip() or cfg.get("default_url")):
            out.append(p)
    return out


def run_all(dry_run=False, max_combos=0):
    ready = ready_platforms()
    skipped = [p for p in PLATFORMS if p not in ready]
    print(f"Replaying: {ready or 'nothing'}. Skipped (no recording or no start URL): {skipped}")
    for p in ready:
        try:
            run(p, dry_run, do_merge=False, max_combos=max_combos)
        except SystemExit as e:
            print(f"[{p}] {e}")
    if ready and not dry_run:
        from lit_search.commands import merge as merge_cmd

        merge_cmd.run()


def dispatch(action, platform, dry_run=False, max_combos=0):
    if platform == "all":
        if action != "run":
            raise SystemExit("--platform all only works with `portal run`")
        return run_all(dry_run, max_combos)
    if action == "login":
        login(platform)
    elif action == "record":
        record(platform)
    elif action == "run":
        run(platform, dry_run, max_combos=max_combos)
    elif action == "check":
        check(platform)
