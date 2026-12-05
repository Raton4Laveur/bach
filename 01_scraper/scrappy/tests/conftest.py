import os
import sys
import tempfile
from pathlib import Path

# Allow `pytest` from project root or scrappy/ without installing the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# Tests must never depend on the author's files, secrets or the network:
#  - no real .env, no search_seeds.json written into the project
#  - a fixed contact address; the HTTP cache is off unless a test turns it on
#  - FIXED search terms (below): the real ones come from Datamuse, which tests must not call
_tmp = Path(tempfile.gettempdir())
os.environ["LIT_SEARCH_ENV"] = str(_tmp / "no_such.env")
os.environ["LIT_SEARCH_SEEDS"] = str(_tmp / "test_search_seeds.json")

from lit_search import config, query  # noqa: E402
from lit_search.queryplan import Term  # noqa: E402

config.EMAIL = "tests@example.org"
config.CACHE_ENABLED = False
# Never write into the real project: data folders default to a throw-away directory. Tests that
# need their own folders still monkeypatch these per test.
_data = Path(tempfile.mkdtemp(prefix="lit_search_tests_"))
config.SEARCH_DIR = _data / "01_search"
config.SCREEN_DIR = _data / "02_screen"
config.DOCS_DIR = _data / "docs"
config.CACHE_DIR = _data / "cache"

TEST_BLOCKS = {
    "online": [Term("online", "seed", 1.0, "online"), Term("web-based", "syn", 0.9, "online"),
               Term("internet", "syn", 0.8, "online"), Term("digital", "syn", 0.7, "online")],
    "couple": [Term("couple", "seed", 1.0, "couple"), Term("couples", "form", 0.8, "couple"),
               Term("dyad", "syn", 0.9, "couple"), Term("partner", "syn", 0.8, "couple"),
               Term("spouse", "syn", 0.7, "couple")],
    "intervention": [Term("intervention", "seed", 1.0, "intervention"), Term("therapy", "syn", 0.9, "intervention"),
                     Term("program", "syn", 0.8, "intervention"), Term("training", "syn", 0.7, "intervention")],
}


def use_test_blocks(blocks=None, min_blocks=99):
    """Pin the search terms and the threshold (99 = all blocks, a strict AND; tests that exercise the
    "at least k blocks" logic pass their own k and call this again afterwards)."""
    query.set_blocks(dict(blocks or TEST_BLOCKS), "test fixture")
    query.set_min_blocks(min_blocks)


use_test_blocks()


# A typical `playwright codegen --target python` recording (shared by the portal tests)
GOOD_RECORDING = '''
import re
from playwright.sync_api import Playwright, sync_playwright, expect


def run(playwright: Playwright) -> None:
    browser = playwright.chromium.launch(headless=False)
    context = browser.new_context()
    page = context.new_page()
    page.goto("https://search.example.org/")
    page.get_by_role("textbox", name="Search").fill("@@QUERY@@")
    page.get_by_role("button", name="Search").click()
    with page.expect_download() as download_info:
        page.get_by_role("link", name="Export").click()
    download = download_info.value

    # ---------------------
    context.close()
    browser.close()


with sync_playwright() as playwright:
    run(playwright)
'''
