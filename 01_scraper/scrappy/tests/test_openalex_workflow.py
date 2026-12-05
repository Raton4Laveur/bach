"""
Offline OpenAlex workflow — same Client, search_openalex(), query, pagination,
429 broad-boolean handling, budget Skip, and CLI merge path as production.

Never talks to api.openalex.org. Run:  pytest scrappy/tests/test_openalex_workflow.py
"""

from pathlib import Path

import pytest

from lit_search import config
from lit_search.http import Skip
from lit_search.query import q_openalex
from lit_search.records import FIELDS
from lit_search.sources.openalex import abstract_from_inverted, parse_openalex, search_openalex
from lit_search.testing.openalex_api import MockOpenAlex, count_boolean_operators
from lit_search.testing.openalex_corpus import SAMPLE_QUERY, work
from lit_search.testing.openalex_patch import openalex_mock


@pytest.fixture
def oa_key(monkeypatch):
    monkeypatch.setattr(config, "OPENALEX_KEY", "test-openalex-key")
    monkeypatch.setattr(config, "OPENALEX_RESTRICT", True)
    monkeypatch.setattr(config, "OA_WORKERS", 1)
    monkeypatch.setattr(config, "OA_RATE", 100.0)


def _paths(calls):
    return [p for p, _ in calls]


def test_production_query_exceeds_openalex_operator_cap():
    n = count_boolean_operators(q_openalex())
    assert n == count_boolean_operators(SAMPLE_QUERY)
    assert n > 5


def test_parse_matches_live_work_shape():
    w = work(7, 2022, abstract="Partners completed a web-based therapy program 7.")
    rec = parse_openalex(w)
    assert rec["source"] == "openalex"
    assert rec["source_id"] == "openalex:W0000000007"
    assert rec["pmid"] == "9000007"
    assert rec["pmcid"] == "PMC8000007"
    assert rec["doi"] == "10.1000/mock.7"
    assert rec["year"] == 2022
    assert rec["authors"] == "Author 7"
    assert rec["journal"] == "Mock Journal of Couples"
    assert rec["pub_types"] == "article"
    assert rec["oa_pdf_url"].endswith("W0000000007.pdf")
    assert rec["abstract"] == "Partners completed a web-based therapy program 7."
    assert abstract_from_inverted(w["abstract_inverted_index"]) == rec["abstract"]


def test_full_search_call_graph_matches_adapter(oa_key):
    api = MockOpenAlex(broad_mode="never")
    with openalex_mock(api):
        recs, meta = search_openalex()

    paths = _paths(api.calls)
    assert paths[0] == "GET /rate-limit"
    assert paths[1] == "GET /works"
    assert api.calls[1][1]["group_by"] == "publication_year"
    assert "title_and_abstract.search:" in api.calls[1][1]["filter"]
    assert config.OPENALEX_FIELD_FILTER in api.calls[1][1]["filter"]

    assert api.calls[2][1]["per_page"] == "200"
    assert api.calls[2][1]["select"] == "id"

    year_calls = [p for p, q in api.calls[3:] if p == "GET /works" and "publication_year:" in q.get("filter", "")]
    assert year_calls, "adapter must page works per publication_year"
    first_year = next(q for p, q in api.calls[3:] if "publication_year:" in q.get("filter", ""))
    assert first_year["cursor"] == "*"
    assert first_year["select"] == (
        "id,doi,title,publication_year,abstract_inverted_index,authorships,"
        "primary_location,ids,type,open_access,language"
    )
    # 101 works at max_per_page 100 => a follow-up cursor (not *)
    cursors = [q["cursor"] for p, q in api.calls if q.get("cursor") and q["cursor"] != "*"]
    assert cursors, "second page must use next_cursor like the live API"

    assert meta["query"] == SAMPLE_QUERY
    assert meta["hits"] == 104  # 103 works + extra_unyearned
    assert meta["retrieved"] == 103
    assert meta["hits_not_in_year_slices"] == 1
    assert meta["incomplete_years"] == {}
    assert len(recs) == 103
    assert {r["year"] for r in recs} == {2021, 2019}
    assert all(r["source"] == "openalex" for r in recs)
    assert recs[0].keys() >= set(FIELDS)


def test_broad_boolean_429_then_success_like_live(oa_key):
    api = MockOpenAlex(broad_mode="once")
    with openalex_mock(api):
        recs, meta = search_openalex()
    assert any(c[0] == "GET /works" for c in api.calls)
    assert meta["retrieved"] == 103
    assert len(recs) == 103


def test_always_429_exhausts_client_retries(oa_key):
    api = MockOpenAlex(broad_mode="always")
    with openalex_mock(api):
        with pytest.raises(RuntimeError, match="failed after retries"):
            search_openalex()


def test_budget_too_small_defers_before_any_paid_call(oa_key):
    from lit_search.http import Defer

    api = MockOpenAlex(broad_mode="never", daily_remaining_usd=0.001)
    with openalex_mock(api):
        with pytest.raises(Defer, match="daily budget used up"):  # v3.3.3: no 429s, no "identical failures"
            search_openalex()
    year_pages = [
        q
        for p, q in api.calls
        if p == "GET /works" and "publication_year:" in q.get("filter", "")
    ]
    assert year_pages == []


def test_missing_key_skips_without_http(monkeypatch):
    monkeypatch.setattr(config, "OPENALEX_KEY", None)
    api = MockOpenAlex()
    with openalex_mock(api):
        with pytest.raises(Skip, match="OPENALEX_API_KEY"):
            search_openalex()
    assert api.calls == []


def test_incomplete_year_kept(oa_key):
    api = MockOpenAlex(broad_mode="never", fail_year=2021)
    with openalex_mock(api):
        recs, meta = search_openalex()
    assert 2021 in meta["incomplete_years"]
    assert all(r["year"] != 2021 for r in recs)
    assert any(r["year"] == 2019 for r in recs)


def test_per_page_200_when_api_allows(oa_key):
    api = MockOpenAlex(broad_mode="never", max_per_page=200)
    with openalex_mock(api):
        recs, meta = search_openalex()
    year_pp = [
        q["per_page"]
        for p, q in api.calls
        if "publication_year:" in q.get("filter", "")
    ]
    assert year_pp
    assert all(x == "200" for x in year_pp)
    assert meta["retrieved"] == 103
    assert len(recs) == 103


def test_cli_search_writes_csv_without_live_api(oa_key, tmp_path, monkeypatch):
    from lit_search.commands import search as search_cmd

    monkeypatch.setattr(config, "SEARCH_DIR", tmp_path)
    api = MockOpenAlex(broad_mode="never")
    with openalex_mock(api):
        search_cmd.run(["openalex"])
    from lit_search import runs

    run_dir = runs.latest_run().path
    raw = run_dir / "raw_openalex.csv"
    merged = run_dir / "merged_deduped.csv"
    log = run_dir / "search_log.json"
    assert raw.is_file() and merged.is_file() and log.is_file()
    lines = raw.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 104  # header + 103
    assert "openalex" in log.read_text(encoding="utf-8")
