"""Synthetic works in the real OpenAlex JSON shape used by sources.openalex."""

from lit_search.query import q_openalex
from lit_search.sources.openalex import OA_SELECT

HOST = "https://api.openalex.org"
WORKS = f"{HOST}/works"
RATE_LIMIT = f"{HOST}/rate-limit"

# Live 429 body (HISTORY_day1): operator cap, not daily USD budget.
BROAD_429 = {
    "error": "Rate limit exceeded",
    "message": (
        "Your query uses {n} boolean operators (OR/AND/NOT). Broad boolean "
        "searches are heavy for our search cluster, so queries with more than "
        "5 operators are limited to a lower request rate."
    ),
}

SAMPLE_QUERY = q_openalex()


def invert_abstract(text: str) -> dict:
    inv: dict[str, list[int]] = {}
    for i, w in enumerate(text.split()):
        inv.setdefault(w, []).append(i)
    return inv


def work(
    n: int,
    year: int,
    *,
    title: str | None = None,
    abstract: str | None = None,
) -> dict:
    wid = f"W{n:010d}"
    title = title or f"Online couple intervention trial {n}"
    abstract = abstract or f"Partners completed a web-based therapy program {n}."
    return {
        "id": f"https://openalex.org/{wid}",
        "doi": f"https://doi.org/10.1000/mock.{n}",
        "title": title,
        "publication_year": year,
        "abstract_inverted_index": invert_abstract(abstract),
        "authorships": [{"author": {"display_name": f"Author {n}"}}],
        "primary_location": {"source": {"display_name": "Mock Journal of Couples"}},
        "ids": {
            "pmid": f"https://pubmed.ncbi.nlm.nih.gov/{9000000 + n}",
            "pmcid": f"https://www.ncbi.nlm.nih.gov/pmc/articles/PMC{8000000 + n}",
        },
        "type": "article",
        "open_access": {"oa_url": f"https://example.org/pdf/{wid}.pdf"},
        "language": "en",
    }


def default_works() -> list[dict]:
    """101 in 2021 (forces a second cursor page at per_page=100) + 2 in 2019."""
    rows = [work(i, 2021) for i in range(1, 102)]
    rows.append(work(200, 2019, title="Dyadic telehealth program for spouses"))
    rows.append(
        work(
            201,
            2019,
            title="Short",  # below merge title-length threshold; unused here
            abstract="mHealth couple training",
        )
    )
    return rows


def slim(w: dict, select: str | None) -> dict:
    if not select:
        return w
    keys = {k.strip() for k in select.split(",") if k.strip()}
    return {k: w[k] for k in keys if k in w}


assert set(OA_SELECT.split(",")) <= set(work(1, 2020))
