"""
Offline tests for the DOAJ / OpenAIRE / OSF adapters, their query translators, and the
OpenCitations `citations` command.

Never talks to the network: Client.request is replaced by a scripted fake, so the real adapter
code (query building, paging, budget checks, fallbacks, parsing) runs unchanged.
Run:  pytest scrappy/tests/test_new_sources.py
"""

import csv
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from lit_search import config
from lit_search.commands import citations
from lit_search.http import Client, Skip
from lit_search.merge import merge
from lit_search.query import get_blocks, plan_for, q_doaj, q_openaire
from lit_search.queryplan import block_matcher, is_too_complex, local_filter
from lit_search.records import FIELDS, blank
from lit_search.sources import ADAPTERS
from lit_search.sources.doaj import parse_doaj, search_doaj
from lit_search.sources.openaire import parse_openaire, search_openaire
from lit_search.sources.osf import parse_osf, search_osf

TOKEN_VARS = (
    "OPENAIRE_TOKEN",
    "OPENAIRE_CLIENT_ID",
    "OPENAIRE_CLIENT_SECRET",
    "OSF_TOKEN",
    "OPENCITATIONS_TOKEN",
)


# --- test helpers ---------------------------------------------------------------------------
class Resp:
    def __init__(self, payload, status=200):
        self._p, self.status_code, self.headers = payload, status, {}
        self.text = json.dumps(payload)

    def json(self):
        return self._p


def scripted(handler):
    """Fake for Client.request. handler(url, params) -> payload | Resp, or raises."""
    calls = []

    def fake(self, method, url, ok=(200,), **kw):
        params = kw.get("params") or {}
        calls.append({"url": url, "params": dict(params), "headers": dict(self.headers)})
        out = handler(url, params)
        return out if isinstance(out, Resp) else Resp(out)

    return fake, calls


def no_tokens():
    return mock.patch.dict(os.environ, {k: "" for k in TOKEN_VARS})


def with_env(**kw):
    return mock.patch.dict(os.environ, {**{k: "" for k in TOKEN_VARS}, **kw})


def doaj_item(i, year="2021"):
    return {
        "id": f"d{i}",
        "bibjson": {
            "title": f"Online couple therapy {i}",
            "abstract": f"<p>Abstract {i}</p>",
            "year": year,
            "journal": {"title": "J Test"},
            "author": [{"name": "Doe, J"}, {"name": "Roe, R"}],
            "identifier": [
                {"type": "pissn", "id": "1234-5678"},
                {"type": "doi", "id": f"10.1000/DOAJ.{i}"},
            ],
            "link": [{"type": "fulltext", "url": f"https://example.org/{i}"}],
        },
    }


def oa_item(i):
    return {
        "id": f"openaire____::{i}",
        "type": "publication",
        "mainTitle": f"Web-based couples program {i}",
        "descriptions": ["short", f"A longer abstract about partners {i}."],
        "publicationDate": "2022-03-01",
        "authors": [{"fullName": "Ada Lovelace"}, {"fullName": "Alan Turing"}],
        "container": {"name": "Journal of Couples"},
        "pids": [{"scheme": "pmid", "value": f"90{i}"}],
        "instances": [
            {
                "type": "Article",
                "pids": [
                    {"scheme": "doi", "value": f"10.5555/OA.{i}"},
                    {"scheme": "pmc", "value": f"{8000 + i}"},
                ],
                "urls": [f"https://x.org/{i}"],
                "accessRight": {"label": "OPEN"},
            }
        ],
    }


def osf_item(i, title, desc, doi=None):
    return {
        "id": f"p{i}",
        "type": "preprints",
        "attributes": {
            "title": title,
            "description": desc,
            "date_published": "2023-05-02T10:00:00",
            "doi": doi,
        },
        "links": {"preprint_doi": f"https://doi.org/10.31234/OSF.IO/P{i}"},
    }


# --- registration ---------------------------------------------------------------------------
def test_adapters_registered_everywhere():
    assert set(ADAPTERS) == set(config.ALL_SOURCES)
    for s in ("doaj", "openaire", "osf", "citations"):
        assert s in config.PRIORITY
    assert {"doaj", "openaire", "osf"} <= set(ADAPTERS)


# --- query translators ----------------------------------------------------------------------
def test_q_doaj_structure():
    q = q_doaj()
    assert q.count("(") == q.count(")")
    assert q.count(" AND ") == len(get_blocks()) - 1
    assert "bibjson." not in q  # unfielded: DOAJ searches all fields, the title/abstract check is local
    assert 'OR "web-based"' in q  # phrases quoted
    assert "*" not in q  # DOAJ forbids wildcards (HTTP 400 "disallowed Lucene features")
    assert '"couples"' in q and '"dyad"' in q  # spelled out instead
    assert len(q) < 6000


def test_q_openaire_has_no_wildcards_and_dedupes():
    q = q_openaire()
    assert "*" not in q
    assert q.count(" AND ") == len(get_blocks()) - 1
    assert '"couples"' in q and '"dyad"' in q
    assert q.count('"online"') == 1  # no term is repeated


def test_which_errors_shrink_the_query():
    assert is_too_complex(RuntimeError("doaj: HTTP 414: URI Too Long"))
    assert is_too_complex(RuntimeError("openaire: HTTP 400: too many logical operators"))
    assert is_too_complex(RuntimeError("doaj: HTTP 400: Query contains too many boolean clauses"))
    # a SYNTAX refusal fails at any size: shrinking would only hide the real problem
    assert not is_too_complex(RuntimeError('doaj: HTTP 400: Query contains disallowed Lucene features'))
    assert not is_too_complex(RuntimeError("doaj: HTTP 401: unauthorised"))


def test_local_matcher_semantics():
    blocks = get_blocks()
    all_blocks = lambda text: all(block_matcher(ts)(text) for ts in blocks.values())  # noqa: E731
    ok = "A web based program for partners: randomized trial. Effects shown."
    assert all_blocks(ok)  # 'web based' ~ 'web-based', 'partners' ~ partner, 'program' is a synonym
    assert not all_blocks(ok.replace("partners", "adults"))  # block 'couple' missing
    assert not all_blocks("couples intervention")  # block 'online' missing
    assert all_blocks("couples online intervention")
    assert all_blocks("Internet-delivered couples therapy trial: results and effects.")
    assert not all_blocks("matchmaking")


# --- DOAJ -----------------------------------------------------------------------------------
def test_parse_doaj():
    r = parse_doaj(doaj_item(1))
    assert r["source"] == "doaj" and r["source_id"] == "doaj:d1"
    assert r["doi"] == "10.1000/doaj.1"
    assert r["title"] == "Online couple therapy 1"
    assert r["abstract"] == "Abstract 1"  # tags stripped
    assert r["authors"] == "Doe, J; Roe, R"
    assert r["journal"] == "J Test" and r["year"] == "2021"
    assert r["oa_pdf_url"] == "https://example.org/1"
    assert set(r) == set(FIELDS)


def test_doaj_paging_and_url_building():
    def handler(url, params):
        assert "+" not in url.split("?")[0], "path segment must use %20, not +"
        page = params["page"]
        items = [doaj_item(i) for i in range((page - 1) * 100, min(page * 100, 150))]
        return {"total": 150, "page": page, "pageSize": 100, "results": items}

    fake, calls = scripted(handler)
    with mock.patch.object(Client, "request", fake):
        recs, meta = search_doaj()
    assert len(recs) == 150 and meta["hits"] == 150 and meta["retrieved"] == 150
    assert meta["blocks_sent"] == list(get_blocks()) and meta["blocks_applied_locally"] == []
    assert [c["params"]["page"] for c in calls] == [1, 2]
    assert all(c["params"]["pageSize"] == 100 for c in calls)
    first = calls[0]["url"]
    assert first.startswith(config.DOAJ_BASE)
    assert "%20AND%20" in first
    assert unquote(first[len(config.DOAJ_BASE) :]) == q_doaj(plan_for("doaj"))


def test_doaj_shrinks_the_query_when_it_is_refused_and_never_gives_up():
    n = {"i": 0}

    def handler(url, params):
        n["i"] += 1
        if n["i"] <= 3:
            raise RuntimeError("doaj: HTTP 400: too many logical operators")
        return {"total": 1, "results": [doaj_item(1)]}

    fake, calls = scripted(handler)
    with mock.patch.object(Client, "request", fake):
        recs, meta = search_doaj()
    assert len(recs) == 1 and len(meta["refused_attempts"]) == 3
    ops = [a["operators"] for a in meta["refused_attempts"]] + [meta["operators"]]
    assert ops == sorted(ops, reverse=True) and ops[0] > ops[-1]  # every retry is smaller than the one before
    assert len(calls[-1]["url"]) < len(calls[0]["url"])


def test_doaj_does_not_swallow_other_errors():
    fake, _ = scripted(lambda u, p: (_ for _ in ()).throw(RuntimeError("doaj: HTTP 500: boom")))
    with mock.patch.object(Client, "request", fake):
        try:
            search_doaj()
        except RuntimeError as e:
            assert "500" in str(e)
        else:
            raise AssertionError("expected RuntimeError")


def test_doaj_slices_by_year_beyond_paging_window():
    def handler(url, params):
        q = unquote(url[len(config.DOAJ_BASE) :])
        if "bibjson.year:" not in q:
            return {"total": 12000, "results": []}
        if q.endswith("bibjson.year:2020"):
            return {"total": 2, "results": [doaj_item(1, "2020"), doaj_item(2, "2020")]}
        return {"total": 0, "results": []}

    fake, calls = scripted(handler)
    with mock.patch.object(Client, "request", fake):
        recs, meta = search_doaj()
    assert meta["sliced_by_year"] is True and meta["hits"] == 12000
    assert sorted(r["source_id"] for r in recs) == ["doaj:d1", "doaj:d2"]
    years = [unquote(c["url"]).rsplit("bibjson.year:", 1)[-1] for c in calls[1:]]
    assert years[0] == str(config.DOAJ_YEAR_FROM) and "2020" in years


def test_doaj_partial_result_is_flagged_not_lost():
    state = {"i": 0}

    def handler(url, params):
        state["i"] += 1
        if state["i"] == 2:
            raise RuntimeError("doaj: failed after retries (503)")
        return {"total": 250, "results": [doaj_item(i) for i in range(100)]}

    fake, _ = scripted(handler)
    with mock.patch.object(Client, "request", fake):
        recs, meta = search_doaj()
    assert len(recs) == 100 and "incomplete" in meta


# --- OpenAIRE -------------------------------------------------------------------------------
def test_parse_openaire():
    r = parse_openaire(oa_item(1))
    assert r["source"] == "openaire" and r["source_id"] == "openaire:openaire____::1"
    assert r["doi"] == "10.5555/oa.1"  # from instances, lower-cased
    assert r["pmid"] == "901" and r["pmcid"] == "PMC8001"
    assert r["abstract"] == "A longer abstract about partners 1."  # longest description
    assert r["authors"] == "Ada Lovelace; Alan Turing"
    assert r["year"] == "2022" and r["journal"] == "Journal of Couples"
    assert r["pub_types"] == "Article" and r["oa_pdf_url"] == "https://x.org/1"
    assert set(r) == set(FIELDS)


def test_openaire_cursor_paging_anonymous():
    def handler(url, params):
        if params["cursor"] == "*":
            return {
                "header": {"numFound": 150, "nextCursor": "c2"},
                "results": [oa_item(i) for i in range(100)],
            }
        return {"header": {"numFound": 150}, "results": [oa_item(i) for i in range(100, 150)]}

    fake, calls = scripted(handler)
    with no_tokens(), mock.patch.object(Client, "request", fake):
        recs, meta = search_openaire()
    assert len(recs) == 150 and meta["hits"] == 150 and meta["auth"] == "anonymous"
    assert [c["params"]["cursor"] for c in calls] == ["*", "c2"]
    assert calls[0]["url"] == f"{config.OPENAIRE_BASE}/researchProducts"
    p = calls[0]["params"]
    assert p["search"] == q_openaire(plan_for("openaire")) and p["type"] == "publication" and p["pageSize"] == 100
    assert "Authorization" not in calls[0]["headers"]


def test_openaire_sends_bearer_token():
    fake, calls = scripted(
        lambda u, p: {"header": {"numFound": 1}, "results": [oa_item(1)]}
    )
    with with_env(OPENAIRE_TOKEN="tok123"), mock.patch.object(Client, "request", fake):
        recs, meta = search_openaire()
    assert calls[0]["headers"]["Authorization"] == "Bearer tok123"
    assert meta["auth"] == "personal token" and len(recs) == 1


def test_openaire_service_credentials_fetch_token():
    posted = {}

    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"access_token": "svc-token", "token_type": "Bearer"}

    def fake_post(url, **kw):
        posted.update(url=url, **kw)
        return R()

    fake, calls = scripted(lambda u, p: {"header": {"numFound": 0}, "results": []})
    env = with_env(OPENAIRE_CLIENT_ID="cid", OPENAIRE_CLIENT_SECRET="sec")
    with env, mock.patch("lit_search.sources.openaire.requests.post", fake_post):
        with mock.patch.object(Client, "request", fake):
            _, meta = search_openaire()
    from lit_search import auth

    assert posted["url"] == auth.token_urls()[0]
    assert posted["auth"] == ("cid", "sec") and posted["data"] == {"grant_type": "client_credentials"}
    assert calls[0]["headers"]["Authorization"] == "Bearer svc-token"
    assert meta["auth"] == "registered service"


def test_openaire_skips_before_downloading_when_unauthenticated_budget_exceeded():
    fake, calls = scripted(
        lambda u, p: {"header": {"numFound": 7000, "nextCursor": "x"}, "results": [oa_item(1)]}
    )
    with no_tokens(), mock.patch.object(Client, "request", fake):
        try:
            search_openaire()
        except Skip as e:
            assert "OPENAIRE_TOKEN" in str(e) and "60 requests/hour" in str(e)
        else:
            raise AssertionError("expected Skip")
    assert len(calls) == 1  # only the probe request was spent


def test_openaire_skips_over_record_cap_even_with_token():
    fake, calls = scripted(
        lambda u, p: {"header": {"numFound": config.OPENAIRE_MAX_RECORDS + 1}, "results": []}
    )
    with with_env(OPENAIRE_TOKEN="t"), mock.patch.object(Client, "request", fake):
        try:
            search_openaire()
        except Skip as e:
            assert "OPENAIRE_MAX_RECORDS" in str(e)
        else:
            raise AssertionError("expected Skip")


def test_openaire_stops_on_repeated_cursor():
    fake, calls = scripted(
        lambda u, p: {
            "header": {"numFound": 500, "nextCursor": "*"},
            "results": [oa_item(1)],
        }
    )
    with with_env(OPENAIRE_TOKEN="t"), mock.patch.object(Client, "request", fake):
        recs, _ = search_openaire()
    assert len(calls) == 1 and len(recs) == 1


# --- OSF ------------------------------------------------------------------------------------
def test_parse_osf():
    r = parse_osf(osf_item(1, "T", "D", doi="10.1000/Published.1"), "psyarxiv")
    assert r["source"] == "osf" and r["source_id"] == "osf:psyarxiv:p1"
    assert r["doi"] == "10.1000/published.1"  # published-article DOI wins -> merges with journal
    assert r["year"] == "2023" and r["pub_types"] == "preprint"
    assert r["journal"] == "psyarxiv (preprint)"
    assert parse_osf(osf_item(2, "T", "D"), "psyarxiv")["doi"] == "10.31234/osf.io/p2"


def test_osf_harvest_filters_locally_and_follows_next_links():
    match_a = ("Web-based couples program", "Partners completed an online intervention: health effects.")
    miss = ("Cognitive load in students", "Undergraduates solved puzzles; results and effects.")
    match_b = ("Digital therapy for couples", "A smartphone program for spouses; wellbeing outcomes.")
    next_url = f"{config.OSF_BASE}/preprints/?page=2"

    def handler(url, params):
        if url == next_url:
            return {"data": [osf_item(3, *match_b)], "links": {"next": None}}
        return {
            "data": [osf_item(1, *match_a), osf_item(2, *miss)],
            "links": {"next": next_url, "meta": {"total": 3, "per_page": 100}},
        }

    fake, calls = scripted(handler)
    with no_tokens(), mock.patch.object(Client, "request", fake):
        recs, meta = search_osf()
    assert sorted(r["source_id"] for r in recs) == ["osf:psyarxiv:p1", "osf:psyarxiv:p3"]
    assert meta["screened"] == 3 and meta["hits"] == 2 and meta["mode"].startswith("provider harvest")
    p = calls[0]["params"]
    assert p["filter[provider]"] == "psyarxiv" and p["filter[is_published]"] == "true"
    assert p["page[size]"] == 100
    assert calls[1]["url"] == next_url and calls[1]["params"] == {}


def test_osf_skips_without_token_when_harvest_too_big_and_sends_token_otherwise():
    big = {"data": [], "links": {"next": None, "meta": {"total": 20000}}}
    fake, calls = scripted(lambda u, p: big)
    with no_tokens(), mock.patch.object(Client, "request", fake):
        try:
            search_osf()
        except Skip as e:
            assert "OSF_TOKEN" in str(e)
        else:
            raise AssertionError("expected Skip")
    assert len(calls) == 1
    fake, calls = scripted(lambda u, p: big)
    with with_env(OSF_TOKEN="pat"), mock.patch.object(Client, "request", fake):
        recs, meta = search_osf()  # empty page, no Skip with a token
    assert calls[0]["headers"]["Authorization"] == "Bearer pat" and meta["auth"] == "token"


# --- end to end through the real `search` command -------------------------------------------
def test_search_command_runs_new_sources_and_writes_log():
    from lit_search.commands import search as search_cmd

    def handler(url, params):
        if "doaj.org" in url:
            return {"total": 2, "results": [doaj_item(1), doaj_item(2)]}
        if "openaire.eu" in url:
            return {"header": {"numFound": 1}, "results": [oa_item(1)]}
        if "osf.io" in url:  # too big for the unauthenticated budget -> must be SKIPPED, not crash
            return {"data": [], "links": {"next": None, "meta": {"total": 50000}}}
        raise AssertionError(url)

    fake, _ = scripted(handler)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        with no_tokens(), mock.patch.object(config, "SEARCH_DIR", root), mock.patch.object(
            Client, "request", fake
        ):
            search_cmd.run(["doaj", "openaire", "osf"])
            from lit_search import runs

            sd = runs.latest_run().path
        assert (sd / "raw_doaj.csv").is_file() and (sd / "raw_openaire.csv").is_file()
        assert not (sd / "raw_osf.csv").exists()
        assert len(_read_csv(sd / "raw_doaj.csv")) == 2
        log = json.loads((sd / "search_log.json").read_text(encoding="utf-8"))
        assert log["sources"]["doaj"]["hits"] == 2
        assert "OSF_TOKEN" in log["sources"]["osf"]["skipped"]
        assert log["records_after_dedup"] == 3
        merged = _read_csv(sd / "merged_deduped.csv")
        assert {r["sources"] for r in merged} == {"doaj", "openaire"}


# --- merge integration ----------------------------------------------------------------------
def test_new_records_deduplicate_against_existing_sources():
    pm = blank(source="pubmed", source_id="pubmed:1", pmid="1", doi="10.1000/doaj.1", title="Same paper")
    by = {"pubmed": [pm], "doaj": [parse_doaj(doaj_item(1))], "openaire": [parse_openaire(oa_item(2))]}
    out = merge(by)
    assert len(out) == 2
    both = next(m for m in out if m["pmid"] == "1")
    assert both["sources"] == "pubmed; doaj"


# --- citations ------------------------------------------------------------------------------
def test_parse_pids():
    p = citations.parse_pids("omid:br/06101801781 doi:10.7717/PeerJ-CS.421 pmid:33817056 openalex:W1")
    assert p == {"doi": "10.7717/peerj-cs.421", "pmid": "33817056", "omid": "br/06101801781"}
    assert citations.parse_pids("") == {"doi": "", "pmid": "", "omid": ""}


def _write_csv(path, rows, fields):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)


def _read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def _oc_handler(url, params):
    if "api.crossref.org" in url:
        doi = unquote(url.rsplit("/works/", 1)[1])
        return {
            "message": {
                "title": [f"Title of {doi}"],
                "abstract": "<jats:p>Abstract: about couples</jats:p>",
                "container-title": ["Some Journal"],
                "issued": {"date-parts": [[2019, 5]]},
                "author": [{"family": "Smith", "given": "Ann"}],
                "type": "journal-article",
            }
        }
    op, ident = unquote(url.split("/index/v2/", 1)[1]).split("/", 1)
    table = {
        ("references", "doi:10.1/a"): [
            {"citing": "doi:10.1/a", "cited": "omid:br/2 doi:10.1/x pmid:11"},
            {"citing": "doi:10.1/a", "cited": "doi:10.1/known"},
        ],
        ("citations", "doi:10.1/a"): [{"citing": "omid:br/4 doi:10.1/y", "cited": "doi:10.1/a"}],
        ("references", "doi:10.1/b"): [{"citing": "doi:10.1/b", "cited": "doi:10.1/x"}],
    }
    if (op, ident) not in table:
        return Resp([], 404)  # OpenCitations answers 404 for DOIs it does not index
    return table[(op, ident)]


def _run_citations(tmp, **kw):
    from lit_search import runs

    root = Path(tmp)
    with mock.patch.object(config, "SEARCH_DIR", root):
        sd = runs.get_run(create=True).path  # outputs go into the run folder
    _write_csv(sd / "included.csv", [{"doi": "10.1/A"}, {"doi": "10.1/b"}], ["doi"])
    _write_csv(sd / "merged_deduped.csv", [{"doi": "10.1/known", "pmid": ""}], ["doi", "pmid"])
    fake, calls = scripted(_oc_handler)
    with no_tokens(), mock.patch.object(config, "SEARCH_DIR", root), mock.patch.object(
        Client, "request", fake
    ):
        citations.run(str(sd / "included.csv"), engine="opencitations", **kw)
    return sd, calls


def test_citations_ranks_candidates_and_drops_known():
    with tempfile.TemporaryDirectory() as tmp:
        sd, calls = _run_citations(tmp)
        rows = _read_csv(sd / "citation_chasing.csv")
        assert [r["doi"] for r in rows] == ["10.1/x", "10.1/y"]  # x: linked to 2 seeds
        x = rows[0]
        assert x["n_seeds"] == "2" and x["n_cited_by_seeds"] == "2" and x["pmid"] == "11"
        assert rows[1]["n_citing_seeds"] == "1" and rows[1]["n_cited_by_seeds"] == "0"
        log = json.loads((sd / "citation_chasing_log.json").read_text(encoding="utf-8"))
        assert log["seeds_queried"] == 2 and log["already_known_dropped"] == 1
        assert not (sd / "raw_citations.csv").exists()  # must not touch the merged table
        ops = sorted(unquote(c["url"]).split("/index/v2/")[1] for c in calls)
        assert ops == [
            "citations/doi:10.1/a",
            "citations/doi:10.1/b",
            "references/doi:10.1/a",
            "references/doi:10.1/b",
        ]


def test_citations_min_seeds_direction_and_keep_known():
    with tempfile.TemporaryDirectory() as tmp:
        sd, _ = _run_citations(tmp, min_seeds=2)
        assert [r["doi"] for r in _read_csv(sd / "citation_chasing.csv")] == ["10.1/x"]
    with tempfile.TemporaryDirectory() as tmp:
        sd, calls = _run_citations(tmp, direction="backward", keep_known=True)
        assert {r["doi"] for r in _read_csv(sd / "citation_chasing.csv")} == {"10.1/x", "10.1/known"}
        assert all("/references/" in c["url"] for c in calls)


def test_citations_resolve_and_as_raw():
    with tempfile.TemporaryDirectory() as tmp:
        sd, _ = _run_citations(tmp, do_resolve=True, as_raw=True)
        rows = _read_csv(sd / "citation_chasing.csv")
        assert rows[0]["title"] == "Title of 10.1/x" and rows[0]["year"] == "2019"
        assert rows[0]["abstract"] == "about couples" and rows[0]["authors"] == "Smith Ann"
        raw = _read_csv(sd / "raw_citations.csv")
        assert list(raw[0].keys()) == FIELDS
        assert raw[0]["source"] == "citations" and raw[0]["source_id"] == "citations:10.1/x"


def test_citations_as_raw_requires_resolve():
    with tempfile.TemporaryDirectory() as tmp:
        try:
            _run_citations(tmp, as_raw=True)
        except SystemExit as e:
            assert "--resolve" in str(e)
        else:
            raise AssertionError("expected SystemExit")


# --- CLI wiring -----------------------------------------------------------------------------
def test_cli_routes_citations_and_new_search_sources():
    from lit_search import cli

    with mock.patch.object(cli.citations, "run") as run, mock.patch.object(
        sys, "argv", ["lit_search", "citations", "--input", "inc.csv", "--resolve", "--min-seeds", "2"]
    ):
        cli.main()
    run.assert_called_once_with(
        "inc.csv", direction="both", min_seeds=2, do_resolve=True, as_raw=False, keep_known=False, limit=0,
        engine="openalex", run_name=None,
    )
    with mock.patch.object(cli.search, "run") as run, mock.patch.object(
        sys, "argv", ["lit_search", "search", "--sources", "doaj", "osf"]
    ):
        cli.main()
    run.assert_called_once_with(["doaj", "osf"], append=False, run_name=None, fresh=False)
