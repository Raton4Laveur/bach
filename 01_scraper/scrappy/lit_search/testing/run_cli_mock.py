"""CLI helper: full search_openalex path, zero live OpenAlex calls."""

from lit_search import config
from lit_search.commands import search
from lit_search.testing.openalex_patch import openalex_mock


def run_mocked_openalex_search():
    if not config.OPENALEX_KEY:
        config.OPENALEX_KEY = "mock-openalex-key"
    config.SEARCH_DIR = config.PROJECT_ROOT / "01_search" / "_mock_openalex"
    print(
        "[openalex] MOCK workflow — api.openalex.org is intercepted. "
        "No quota is spent. Output: 01_search/_mock_openalex/"
    )
    with openalex_mock(block_other_hosts=True):
        search.run(["openalex"])
