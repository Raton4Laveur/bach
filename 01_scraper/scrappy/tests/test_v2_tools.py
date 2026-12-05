"""v2: cache, token refresh, Scopus, validate, enrich, OpenAlex citations, terms, portal, queries."""

import base64
import csv
import json
import os
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

import pytest
import requests

from lit_search import auth, config, http, query, runs, terms
from lit_search.commands import citations, enrich, keys, synonyms, validate
from lit_search.http import Client, Skip
from lit_search.io import write_csv
from lit_search.portal import base as portal
from lit_search.records import FIELDS, blank
from lit_search.sources.scopus import parse_scopus, search_scopus


class Resp:
    def __init__(self, payload, status=200):
        self._p, self.status_code, self.headers = payload, status, {}
        self.text = json.dumps(payload)

    def json(self):
        return self._p


def scripted(handler):
    calls = []

    def fake(self, method, url, ok=(200,), **kw):
        params = kw.get("params") or {}
        calls.append({"url": url, "params": dict(params), "headers": dict(self.headers)})
        out = handler(url, params)
        return out if isinstance(out, Resp) else Resp(out)

    return fake, calls


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "SEARCH_DIR", tmp_path / "01_search")
    monkeypatch.setattr(config, "SCREEN_DIR", tmp_path / "02_screen")
    monkeypatch.setattr(config, "DOCS_DIR", tmp_path / "docs")
    (tmp_path / "01_search").mkdir()
    return tmp_path


def read_csv(p):
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


# --- HTTP cache (T07) -------------------------------------------------------------------------
class FakeSession:
    n = 0

    def request(self, method, url, **kw):
        FakeSession.n += 1
        r = requests.Response()
        r.status_code = 200
        r._content = json.dumps({"n": FakeSession.n}).encode()
        return r


def _cached_client(tmp_path, monkeypatch, ttl=24):
    monkeypatch.setattr(config, "CACHE_ENABLED", True)
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(config, "CACHE_TTL_HOURS", ttl)
    monkeypatch.setattr(requests, "Session", FakeSession)
    FakeSession.n = 0
    http.reset_stats()
    return Client("t", 1000)


def test_second_identical_get_makes_zero_http_calls(tmp_path, monkeypatch):
    c = _cached_client(tmp_path, monkeypatch)
    a = c.request("GET", "http://x/y", params={"b": 2, "a": 1}).json()
    b = c.request("GET", "http://x/y", params={"a": 1, "b": 2}).json()  # same params, other order
    assert a == b and FakeSession.n == 1
    assert http.snapshot_stats()["cache_hits"] == 1


def test_cache_skips_post_unless_asked_and_honours_flags_and_ttl(tmp_path, monkeypatch):
    c = _cached_client(tmp_path, monkeypatch)
    c.request("POST", "http://x/p", data={"a": 1})
    c.request("POST", "http://x/p", data={"a": 1})
    assert FakeSession.n == 2  # NCBI-style POSTs are never cached by default
    c.request("POST", "http://x/count", data={"a": 1}, cache=True)
    c.request("POST", "http://x/count", data={"a": 1}, cache=True)
    assert FakeSession.n == 3
    c.request("GET", "http://x/rl", cache=False)
    c.request("GET", "http://x/rl", cache=False)
    assert FakeSession.n == 5
    c.request("GET", "http://x/ttl")
    monkeypatch.setattr(config, "CACHE_TTL_HOURS", 0)  # everything is stale now
    c.request("GET", "http://x/ttl")
    assert FakeSession.n == 7
    monkeypatch.setattr(config, "CACHE_ENABLED", False)
    c.request("GET", "http://x/off")
    c.request("GET", "http://x/off")
    assert FakeSession.n == 9


# --- token expiry / refresh (improve.md) ----------------------------------------------------------
def jwt(exp):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{b({'alg': 'none'})}.{b({'exp': exp})}.sig"


def test_jwt_expiry_and_description():
    assert auth.jwt_expiry(jwt(1000)) == 1000
    assert auth.jwt_expiry("not-a-jwt") is None
    assert "EXPIRED" in auth.describe_expiry(1000, now=5000)
    assert "min" in auth.describe_expiry(5000 + 600, now=5000)


@pytest.mark.parametrize("code", [401, 403])
def test_client_refreshes_token_once_after_401_or_403(monkeypatch, code):
    class Prov:
        n = 0

        def header(self, force=False):
            if force:
                Prov.n += 1
            return {"Authorization": "Bearer new" if Prov.n else "Bearer old"}

    sent = []

    class S:
        def request(self, method, url, headers=None, **kw):
            sent.append(headers["Authorization"])
            r = requests.Response()
            r.status_code = code if headers["Authorization"] == "Bearer old" else 200
            r._content = b"{}"
            return r

    monkeypatch.setattr(requests, "Session", S)
    c = Client("t", 1000, auth=Prov())
    assert c.request("GET", "http://x/a").status_code == 200
    assert sent == ["Bearer old", "Bearer new"]


# --- Scopus (T10) -----------------------------------------------------------------------------
def scopus_entry(i):
    return {"eid": f"2-s2.0-{i}", "dc:title": f"Online couple therapy {i}", "prism:doi": f"10.1/S{i}",
            "dc:description": f"Abstract {i}", "prism:coverDate": "2021-05-01", "pubmed-id": str(i),
            "prism:publicationName": "J Test", "dc:creator": "Smith J", "subtypeDescription": "Article"}


def test_parse_scopus_fields():
    r = parse_scopus(scopus_entry(3))
    assert r["source"] == "scopus" and r["source_id"] == "scopus:2-s2.0-3" and r["doi"] == "10.1/s3"
    assert r["year"] == "2021" and r["pmid"] == "3" and r["abstract"] == "Abstract 3" and r["language"] == ""
    assert set(r) == set(FIELDS)


def test_scopus_skips_without_key_and_pages_with_cursor():
    with mock.patch.dict(os.environ, {"SCOPUS_API_KEY": ""}):
        with pytest.raises(Skip, match="SCOPUS_API_KEY"):
            search_scopus()

    def handler(url, params):
        assert "LANGUAGE" not in params["query"]  # v3: no language limit
        if params["cursor"] == "*":
            return {"search-results": {"opensearch:totalResults": "3", "entry": [scopus_entry(1), scopus_entry(2)], "cursor": {"@next": "C2"}}}
        return {"search-results": {"opensearch:totalResults": "3", "entry": [scopus_entry(3)], "cursor": {"@next": "C3"}}}

    fake, calls = scripted(handler)
    with mock.patch.dict(os.environ, {"SCOPUS_API_KEY": "k", "SCOPUS_INSTTOKEN": "it"}), mock.patch.object(Client, "request", fake):
        recs, meta = search_scopus()
    assert len(recs) == 3 and meta["hits"] == 3 and len(calls) == 2
    assert calls[0]["headers"]["X-ELS-APIKey"] == "k" and calls[0]["headers"]["X-ELS-Insttoken"] == "it"


# --- validate (T04) -----------------------------------------------------------------------------
def _merged_run(rows):
    run = runs.get_run(create=True)
    write_csv(run.path / "merged_deduped.csv", rows, FIELDS[1:])
    return run


def test_validate_recall_overall_and_per_source(work):
    rows = [
        blank(sources="pubmed; epmc", doi="10.1/a", title="Paper A about online couple therapy for pain"),
        blank(sources="epmc", pmid="22", title="Paper B"),
        blank(sources="pubmed", title="Online couple therapy for depression: a randomized trial of effects"),
    ]
    run = _merged_run(rows)
    items = work / "known.csv"
    items.write_text("doi,pmid,title,note\n10.1/A,,,by doi\n,22,,by pmid\n,,Online couple therapy for depression - a randomised trial of effects,by title\n10.9/missing,,Not there at all,gone\n", encoding="utf-8")
    rep = validate.run(str(items))
    assert rep["found"] == 3 and rep["known_items"] == 4 and rep["recall"] == 0.75
    assert rep["per_source"]["pubmed"]["found"] == 2 and rep["per_source"]["epmc"]["found"] == 2
    assert rep["missing"][0]["doi"] == "10.9/missing"
    log = json.loads((run.path / "search_log.json").read_text())
    assert log["known_item_validation"]["recall"] == 0.75


# --- enrich (T08) ---------------------------------------------------------------------------------
def test_enrich_120_dois_three_requests_and_never_overwrites(work):
    rows = [blank(source="pubmed", doi=f"10.1/d{i}", title=f"t{i}", year="", abstract="keep me" if i == 0 else "") for i in range(120)]
    p = work / "in.csv"
    write_csv(p, rows, FIELDS)

    def handler(url, params):
        dois = [d.replace("https://doi.org/", "") for d in params["filter"][4:].split("|")]
        assert len(dois) <= 50
        return {"results": [{"doi": f"https://doi.org/{d}", "abstract_inverted_index": {"New": [0], "text": [1]},
                             "language": "de", "publication_year": 2020} for d in dois]}

    fake, calls = scripted(handler)
    with mock.patch.object(config, "OPENALEX_KEY", "k"), mock.patch.object(Client, "request", fake):
        s = enrich.run(str(p))
    assert len(calls) == 3 and s["requests"] == 3
    out = read_csv(work / "in_enriched.csv")
    assert out[0]["abstract"] == "keep me" and out[1]["abstract"] == "New text"
    assert out[1]["language"] == "de" and out[1]["year"] == "2020"
    assert out[1]["flags"] == ""  # no language flags in v3
    assert "10.1/d0" in read_csv(p)[0]["doi"]  # input untouched


# --- citations via OpenAlex (T09) ------------------------------------------------------------------
def oa_work(n, refs=(), **extra):
    w = {"id": f"https://openalex.org/W{n}", "doi": f"https://doi.org/10.1/w{n}", "ids": {"pmid": f"https://pubmed.ncbi.nlm.nih.gov/{n}"},
         "title": f"Work {n}", "publication_year": 2020, "language": "en", "type": "article",
         "abstract_inverted_index": {"abs": [0]}, "authorships": [], "primary_location": {"source": {"display_name": "J"}},
         "referenced_works": [f"https://openalex.org/W{r}" for r in refs]}
    w.update(extra)
    return w


def test_citations_openalex_few_requests_and_same_ranking(work):
    seeds = list(range(1, 11))  # 10 seeds W1..W10
    shared_ref = 100
    refs_of = {s: [shared_ref, 200 + s, 300 + s, 400 + s, 500 + s] for s in seeds}  # 41 distinct references
    citing = {601: seeds[:3], 602: seeds[:1]}  # two works that cite seeds

    def handler(url, params):
        f = params["filter"]
        if f.startswith("doi:"):
            ds = [d.replace("https://doi.org/10.1/w", "") for d in f[4:].split("|")]
            return {"results": [oa_work(int(d), refs_of[int(d)]) for d in ds], "meta": {}}
        if f.startswith("openalex:"):
            ids = [int(x[1:]) for x in f[9:].split("|")]
            return {"results": [oa_work(i) for i in ids], "meta": {}}
        if f.startswith("cites:"):
            return {"results": [oa_work(c, refs=[s for s in ss]) for c, ss in citing.items()], "meta": {}}
        raise AssertionError(f)

    run = runs.get_run(create=True)
    p = work / "inc.csv"
    write_csv(p, [{"doi": f"10.1/W{s}"} for s in seeds], ["doi"])
    fake, calls = scripted(handler)
    with mock.patch.object(config, "OPENALEX_KEY", "k"), mock.patch.object(Client, "request", fake):
        citations.run(str(p))
    old_path_requests = 2 * len(seeds) + 41  # OpenCitations 2/seed + one Crossref lookup per candidate
    assert len(calls) <= 0.1 * old_path_requests + 1, (len(calls), old_path_requests)
    rows = read_csv(run.path / "citation_chasing.csv")
    assert rows[0]["doi"] == "10.1/w100" and rows[0]["n_seeds"] == "10"  # the shared reference ranks first
    top_fwd = next(r for r in rows if r["doi"] == "10.1/w601")
    assert top_fwd["n_citing_seeds"] == "3" and top_fwd["title"] == "Work 601" and top_fwd["language"] == "en"


# --- terms / synonyms (improve.md) ---------------------------------------------------------------------


# --- portal base (T11) ----------------------------------------------------------------------------------
def test_portal_block_detection_login_and_pause():
    assert portal.detect_block("Please solve this CAPTCHA") and portal.detect_block("", "https://x/blocked?reason=Access Denied")
    assert portal.detect_block("Results for couples", "https://x/search") is None
    assert portal.looks_like_login("https://idp.uzh.ch/idp/profile/SAML2/x") and not portal.looks_like_login("https://search.ebscohost.com/results")
    slept = []
    d = portal.human_pause(2, 6, sleep=slept.append, uniform=lambda a, b: 4.0)
    assert d == 4.0 and slept == [4.0]


def test_portal_slice_plan_and_resume_state(tmp_path):
    plan = portal.plan_slices({2018: 400, 2019: 500, 2020: 300, 2021: 900}, cap=1000)
    assert [s["years"] for s in plan] == [(2018, 2019), (2020, 2020), (2021, 2021)] and not any(s["over_cap"] for s in plan)
    assert portal.plan_slices({2020: 5000}, cap=1000)[0]["over_cap"]
    st = portal.State(tmp_path / "s.json")
    st.mark("2018-2019")
    assert portal.State(tmp_path / "s.json").is_done("2018-2019") and not st.is_done("2020-2021")


# --- query rules (T03) ----------------------------------------------------------------------------------


# --- regressions for the v1 bugs (T02) -------------------------------------------------------------------
def test_openalex_without_field_restriction_no_longer_crashes(work, monkeypatch):
    from lit_search.sources.openalex import search_openalex
    from lit_search.testing.openalex_patch import MockOpenAlex, openalex_mock

    monkeypatch.setattr(config, "OPENALEX_KEY", "k")
    monkeypatch.setattr(config, "OPENALEX_RESTRICT", False)
    monkeypatch.setattr(config, "OA_RATE", 1000)
    with openalex_mock(MockOpenAlex(broad_mode="never")):
        recs, meta = search_openalex()
    assert len(recs) > 0


def test_pubmed_parser_reads_language_and_warning_text():
    from lit_search.sources.pubmed import parse_pm_article

    xml = """<PubmedArticle><MedlineCitation><PMID>7</PMID><Article><Journal><JournalIssue><PubDate><Year>2020</Year></PubDate></JournalIssue><Title>J</Title></Journal>
    <ArticleTitle>Paar</ArticleTitle><Language>ger</Language><Language>eng</Language></Article></MedlineCitation><PubmedData/></PubmedArticle>"""
    r = parse_pm_article(ET.fromstring(xml))
    assert r["language"] == "ger; eng" and r["pmid"] == "7"


# --- portal base: fake page objects (T11) -----------------------------------------------------------------
class FakePage:
    def __init__(self, url="https://x/search", body="results"):
        self.url, self._body = url, body

    def inner_text(self, sel):
        return self._body


def test_ensure_logged_in_returns_when_check_flips_and_times_out_otherwise():
    state, t = {"n": 0}, [0.0]

    def check(page):
        state["n"] += 1
        return state["n"] >= 3

    sleeps = []
    portal.ensure_logged_in(FakePage(), check, timeout=100, poll=2, sleep=lambda d: (sleeps.append(d), t.__setitem__(0, t[0] + d)), clock=lambda: t[0], announce=lambda m: None)
    assert state["n"] == 3 and sleeps == [2, 2]
    t[0] = 0.0
    with pytest.raises(portal.LoginTimeout):
        portal.ensure_logged_in(FakePage(), lambda p: False, timeout=10, poll=2, sleep=lambda d: t.__setitem__(0, t[0] + d), clock=lambda: t[0], announce=lambda m: None)


def test_check_page_raises_on_captcha_and_chunks_cover_every_record_once():
    portal.check_page(FakePage())
    with pytest.raises(portal.Blocked):
        portal.check_page(FakePage(body="Please verify you are human (captcha)"))
    for hits, cap in ((0, 100), (1, 100), (100, 100), (101, 100), (2500, 1000)):
        covered = [n for a, b in portal.plan_chunks(hits, cap) for n in range(a, b + 1)]
        assert covered == list(range(1, hits + 1)), (hits, cap)


def test_reconcile_fails_on_any_mismatch_and_log_is_written(tmp_path):
    portal.reconcile(10, 10)
    with pytest.raises(portal.ReconcileError):
        portal.reconcile(10, 9)
    portal.write_portal_log(tmp_path / "logs" / "p.json", platform="psycinfo", hits=10)
    assert json.loads((tmp_path / "logs" / "p.json").read_text())["hits"] == 10


# --- OpenAIRE step-by-step diagnosis ---------------------------------------------------------------------
class _R:
    def __init__(self, code, payload=None, text=""):
        self.status_code, self._p = code, payload
        self.text = text or json.dumps(payload)

    def json(self):
        return self._p


# --- OpenAIRE 410 Gone / DOAJ no-wildcard regressions (reported by the author) --------------------------------


