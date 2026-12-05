"""v3: seeds, automatic expansion, query planning (the DOAJ/OpenAIRE fix), env location, auth, portal replay."""

import base64
import json
import os
import time
from pathlib import Path
from unittest import mock

import pytest
import requests

import conftest
from lit_search import auth, config, env, expand, query, seeds
from lit_search.commands import portal as portal_cmd
from lit_search.http import Client
from lit_search.portal import recording as rec
from lit_search.queryplan import (
    Term, build_plan, count_ops, learned_limit, local_filter, negotiate, remember_limit,
)
from lit_search.sources.epmc import search_epmc


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "SEARCH_DIR", tmp_path / "01_search")
    (tmp_path / "01_search").mkdir()
    monkeypatch.setenv("LIT_SEARCH_SEEDS", str(tmp_path / "seeds.json"))
    yield tmp_path
    conftest.use_test_blocks()


def six_blocks(per_block=6):
    """Six blocks like the real search: 1-2 seeds then ranked synonyms."""
    names = ["online", "couple", "intervention", "health", "outcome", "satisfaction"]
    out = {}
    for n in names:
        seeds_ = ["effect", n] if n == "outcome" else [n]
        out[n] = [Term(s, "seed", 1.0, s) for s in seeds_] + [Term(f"{n}_syn{i}", "syn", 1 - i / 10, n) for i in range(per_block)]
    return out


# --- planning: the operator arithmetic and what gets dropped ---------------------------------------------------
def test_count_ops():
    assert count_ops({"a": 3, "b": 2, "c": 1}) == 2 + 1 + 0 + 2
    assert count_ops({"a": 1}) == 0 and count_ops({}) == 0


@pytest.mark.parametrize("budget", [0, 1, 5, 6, 10, 20, 40, 200])
def test_plan_never_exceeds_budget_and_keeps_seeds_first(budget):
    blocks = six_blocks()
    plan = build_plan(blocks, budget, wildcard=False)
    assert plan.ops <= max(budget, 0) or (len(plan.blocks) == 1 and budget == 0)
    for b, ts in plan.blocks.items():
        seeds_in = [t for t in ts if t.origin == "seed"]
        assert seeds_in, b  # every kept block still has its seed words
        assert ts == sorted(ts, key=Term.key)  # ranked: seeds, then best synonyms
    # blocks are dropped from the END of the seeds file, and only whole blocks
    kept = list(plan.blocks)
    assert kept == list(blocks)[: len(kept)] and plan.dropped == list(blocks)[len(kept):]


def test_plan_prefers_seeds_then_round_robin_synonyms():
    # minimum for six blocks: 5 ANDs + 1 OR (outcome has two seeds) = 6 operators
    plan = build_plan(six_blocks(), budget=6, wildcard=False)
    assert list(plan.blocks) == list(six_blocks()) and plan.ops == 6
    extras = [t for ts in plan.blocks.values() for t in ts if t.origin != "seed"]
    assert extras == []  # the whole budget was needed for the AND operators and the seeds
    assert build_plan(six_blocks(), budget=5, wildcard=False).dropped == ["satisfaction"]  # last block goes first
    plus6 = build_plan(six_blocks(), budget=12, wildcard=False)
    assert [sum(1 for t in ts if t.origin == "syn") for ts in plus6.blocks.values()] == [1] * 6  # one each, round robin
    wider = build_plan(six_blocks(), budget=20, wildcard=False)
    per_block = {b: sum(1 for t in ts if t.origin == "syn") for b, ts in wider.blocks.items()}
    assert max(per_block.values()) - min(per_block.values()) <= 1  # no block starves


def test_unlimited_budget_sends_everything_up_to_the_cap(monkeypatch):
    monkeypatch.setattr(config, "MAX_TERMS_PER_BLOCK", 4)
    plan = build_plan(six_blocks(), None)
    assert all(len(ts) <= 4 for ts in plan.blocks.values()) and plan.dropped == []


def test_forms_are_dropped_where_wildcards_cover_them():
    blocks = {"couple": [Term("couple", "seed", 1), Term("couples", "form", 0.9), Term("dyad", "syn", 0.5)]}
    assert [t.text for t in build_plan(blocks, None, wildcard=True).blocks["couple"]] == ["couple", "dyad"]
    assert [t.text for t in build_plan(blocks, None, wildcard=False).blocks["couple"]] == ["couple", "couples", "dyad"]


# --- local filter restores precision for dropped blocks ---------------------------------------------------------
def test_local_filter_applies_dropped_blocks_and_keeps_records_without_abstract():
    blocks = {"online": [Term("online")], "health": [Term("health"), Term("wellbeing", "syn", 0.5)]}
    recs = [
        {"title": "Online couple study", "abstract": "effects on mental health", "flags": ""},
        {"title": "Online couple study", "abstract": "effects on sleep only", "flags": ""},
        {"title": "Online couple study", "abstract": "", "flags": ""},
    ]
    kept, removed = local_filter(recs, blocks, ["health"])
    assert removed == 1 and len(kept) == 2
    assert "unverified_local_filter" in kept[1]["flags"] and kept[0]["flags"] == ""
    assert local_filter(recs, blocks, [])[1] == 0


# --- negotiation: the part that stops OpenAIRE / DOAJ from "giving up" ------------------------------------------------
def test_negotiate_shrinks_until_accepted_and_reports_every_refusal(work):
    refused = []

    def probe(q):
        if q.count(" OR ") + q.count(" AND ") > 14:
            refused.append(q)
            raise RuntimeError("openaire: HTTP 400: too many logical operators")
        return {"ok": True}

    neg = negotiate("openaire", six_blocks(), lambda p: " AND ".join("(" + " OR ".join(t.text for t in ts) + ")" for ts in p.blocks.values()), probe, budget0=None)
    assert neg.first == {"ok": True} and neg.plan.ops <= 14 and refused
    assert [a["operators"] for a in neg.attempts] == sorted((a["operators"] for a in neg.attempts), reverse=True)
    assert neg.plan.dropped or neg.plan.ops < 40  # smaller than what was first sent
    assert learned_limit("openaire") == max(neg.plan.ops, 3)  # remembered for the next run


def test_negotiate_starts_at_the_learned_limit(work):
    remember_limit("doaj", 9)
    sent = []
    neg = negotiate("doaj", six_blocks(), lambda p: str(p.ops), lambda q: sent.append(int(q)) or {"ok": 1}, budget0=30)
    assert sent == [neg.plan.ops] and neg.plan.ops <= 9 and neg.attempts == []


def test_negotiate_goes_down_to_a_single_term_before_giving_up(work):
    seen = []

    def probe(q):
        seen.append(int(q))
        if int(q) > 0:
            raise RuntimeError("doaj: HTTP 400: too many logical operators")
        return {"ok": 1}

    neg = negotiate("doaj", six_blocks(), lambda p: str(p.ops), probe)
    assert seen[-1] == 0 and neg.plan.ops == 0 and len(neg.plan.blocks) == 1 and len(neg.plan.blocks["online"]) == 1
    assert len(neg.plan.dropped) == 5  # the other five blocks become local filters


def test_negotiate_does_not_shrink_on_syntax_errors_or_remember_after_outage(work):
    def syntax(q):
        raise RuntimeError("doaj: HTTP 400: Query contains disallowed Lucene features")

    with pytest.raises(RuntimeError, match="disallowed"):
        negotiate("doaj", six_blocks(), lambda p: "x", syntax)
    n = {"i": 0}

    def outage_then_ok(q):
        n["i"] += 1
        if n["i"] == 1:
            raise RuntimeError("doaj: failed after retries (503)")
        return {"ok": 1}

    negotiate("doaj", six_blocks(), lambda p: "x", outage_then_ok, budget0=20)
    assert learned_limit("doaj") is None  # a 5xx outage must not become a permanent tiny limit


def test_epmc_adapter_applies_dropped_blocks_locally(work):
    conftest.use_test_blocks(six_blocks(2))
    texts = {"online": "online", "couple": "couple", "intervention": "intervention", "health": "health", "outcome": "outcome", "satisfaction": "satisfaction"}
    full = " ".join(texts.values())
    pages = []

    def fake(self, method, url, ok=(200,), **kw):
        q = kw["params"]["query"]
        pages.append(q)
        if q.count(" AND ") > 2:
            raise RuntimeError("epmc: HTTP 400: too many boolean operators")
        r = mock.Mock()
        r.json.return_value = {"hitCount": 2, "resultList": {"result": [
            {"source": "MED", "id": "1", "pmid": "1", "title": "A " + full, "abstractText": ""},
            {"source": "MED", "id": "2", "pmid": "2", "title": "online couple intervention only", "abstractText": "no more terms here"}]}}
        return r

    with mock.patch.object(Client, "request", fake):
        recs, meta = search_epmc()
    assert [r["pmid"] for r in recs] == ["1"]  # record 2 lacks the blocks that did not fit
    assert meta["blocks_applied_locally"] and meta["local_filter_removed"] == 1 and meta["retrieved"] == 2
    assert meta["refused_attempts"] and meta["blocks_sent"][0] == "online"


# --- query rendering: no vocabulary in code, only syntax -----------------------------------------------------------------
def test_renderers_use_wildcards_only_where_allowed():
    conftest.use_test_blocks()
    assert "online*[tiab]" in query.q_pubmed() and '"web-based"[tiab]' in query.q_pubmed()
    assert "couples" not in query.q_pubmed()  # the form is covered by couple*
    assert "TITLE_ABS:couple*" in query.q_epmc() and query.q_scopus().startswith("TITLE-ABS-KEY(")
    for q in (query.q_doaj(), query.q_openaire(), query.q_openalex(), query.q_ctgov(), query.q_ictrp()):
        assert "*" not in q and '"couples"' in q  # forms spelled out where wildcards are forbidden
    assert query.q_central().count(":ti,ab,kw") == 3 and "online*:ti,ab" in query.q_embase_com()
    for q in (query.q_pubmed(), query.q_wos(), query.q_ebsco(), query.q_ovid()):
        assert "english" not in q.lower()


def test_short_seed_gets_no_wildcard_and_phrases_are_quoted():
    blocks = {"a": [Term("ehr", "seed"), Term("mobile app", "syn", 0.5)], "b": [Term("couple", "seed")]}
    conftest.use_test_blocks(blocks)
    q = query.q_pubmed()
    assert '"ehr"[tiab]' in q and "ehr*" not in q and '"mobile app"[tiab]' in q and "couple*[tiab]" in q
    conftest.use_test_blocks()


# --- seeds ----------------------------------------------------------------------------------------------------------------
def test_default_seeds_are_the_six_blocks_and_file_is_created(work):
    d = seeds.load()
    assert list(d["blocks"]) == ["online", "couple", "intervention", "health", "outcome", "satisfaction"]
    assert d["blocks"]["outcome"] == ["effect", "outcome"] and (work / "seeds.json").is_file()


def test_seed_validation_cleans_input():
    d = seeds.validate({"blocks": {"couple": ["Couple*", " (dyad) ", "couple"]}, "topics": ["a", "b", "c", "d", "e", "f"]})
    assert d["blocks"]["couple"] == ["couple", "dyad"] and len(d["topics"]) == 5
    for bad in ({"blocks": {}}, {"blocks": {"a": []}}, {"blocks": {"1x": ["x"]}}):
        with pytest.raises(ValueError):
            seeds.validate(bad)
    # harmless slips are cleaned instead of rejected
    d2 = seeds.validate({"blocks": {"Well Being": "mood, stress; sleep", "my-block": ["x"]}, "_help": ["ignored"]})
    assert d2["blocks"] == {"well_being": ["mood", "stress", "sleep"], "my_block": ["x"]} and "_help" not in d2


def test_interactive_edit_keeps_replaces_removes_and_adds(work):
    answers = iter(["", "pair, duo", "-", "", "", "", "wellbeing", "attachment, bonding", "", "", "3", "couple"])
    # order: online keep, couple replace, intervention remove, health keep, outcome keep, satisfaction keep,
    # then new block name, its seeds, end of new blocks, topics keep, min_blocks 3, required couple
    out = seeds.edit_interactive(input_fn=lambda prompt: next(answers), print_fn=lambda *a: None)
    assert out["blocks"]["couple"] == ["pair", "duo"] and "intervention" not in out["blocks"]
    assert out["blocks"]["wellbeing"] == ["attachment", "bonding"] and out["blocks"]["online"] == ["online"]
    assert out["min_blocks"] == 3 and out["required"] == ["couple"]


# --- expansion: Datamuse, automatic, cached ---------------------------------------------------------------------------------


def test_expand_falls_back_to_seeds_when_datamuse_is_unreachable(work):
    class Down:
        def request(self, *a, **k):
            raise RuntimeError("no network")

    ex = expand.ensure(client=Down())
    assert ex["status"].startswith("seeds only")
    assert [t["text"] for t in ex["blocks"]["couple"]] == ["couple"]


# --- .env location (item 9) -----------------------------------------------------------------------------------------------------
def test_env_file_is_the_one_in_the_folder_above_the_project(monkeypatch):
    monkeypatch.delenv("LIT_SEARCH_ENV", raising=False)
    p = env.env_file()
    assert p.name == ".env" and p.parent == env.project_root().parent
    assert p != env.project_root() / ".env" and p != env.project_root() / "scrappy" / ".env"
    monkeypatch.setenv("LIT_SEARCH_ENV", "/somewhere/else/.env")
    assert str(env.env_file()) == "/somewhere/else/.env"


def test_bootstrap_loads_the_parent_env_without_printing_values(tmp_path, monkeypatch, capsys):
    f = tmp_path / ".env"
    f.write_text("V3_TEST_SECRET=hunter2\n")
    monkeypatch.setenv("LIT_SEARCH_ENV", str(f))
    monkeypatch.delenv("V3_TEST_SECRET", raising=False)
    env.bootstrap()
    assert os.environ["V3_TEST_SECRET"] == "hunter2"
    assert "hunter2" not in capsys.readouterr().out
    monkeypatch.delenv("V3_TEST_SECRET")


# --- auth: service credentials only (item 7) --------------------------------------------------------------------------------------
class R:
    def __init__(self, code, payload=None, text=""):
        self.status_code, self._p, self.text = code, payload, text or json.dumps(payload)

    def json(self):
        return self._p


CLEAN = {"OPENAIRE_TOKEN": "", "OPENAIRE_CLIENT_ID": "", "OPENAIRE_CLIENT_SECRET": "", "OPENAIRE_TOKEN_URL": ""}


def test_no_refresh_token_logic_is_left():
    import inspect

    src = inspect.getsource(auth) + inspect.getsource(config)
    assert "refresh_token" not in src.replace("`", "") and "OPENAIRE_REFRESH" not in src and "getAccessToken" not in src
    assert not any(k[0] == "OPENAIRE_REFRESH_TOKEN" for k in auth.KEYS)


def test_service_credentials_beat_a_static_token_and_410_endpoints_are_skipped():
    env_ = {**CLEAN, "OPENAIRE_TOKEN": "static", "OPENAIRE_CLIENT_ID": "cid", "OPENAIRE_CLIENT_SECRET": "s", "OPENAIRE_TOKEN_URL": "https://aai.openaire.eu/oidc/token"}
    seen = []

    def post(url, **kw):
        seen.append(url)
        return R(410, text="410 Gone") if url.endswith("/oidc/token") else R(200, {"access_token": "svc", "expires_in": 3600})

    with mock.patch.dict(os.environ, env_), mock.patch.object(requests, "post", post):
        tp = auth.TokenProvider()
        assert tp.header() == {"Authorization": "Bearer svc"} and tp.how == "registered service"
    assert seen[0].endswith("/oidc/token") and seen[-1].endswith("/openid-connect/token")


def test_static_token_is_only_a_fallback_and_403_triggers_a_new_token():
    with mock.patch.dict(os.environ, {**CLEAN, "OPENAIRE_TOKEN": "static"}):
        assert auth.TokenProvider().header() == {"Authorization": "Bearer static"}
    tokens = iter(["first", "second"])
    env_ = {**CLEAN, "OPENAIRE_CLIENT_ID": "cid", "OPENAIRE_CLIENT_SECRET": "s"}
    sent = []

    class S:
        def request(self, method, url, headers=None, **kw):
            sent.append(headers["Authorization"])
            r = requests.Response()
            r.status_code = 403 if headers["Authorization"] == "Bearer first" else 200
            r._content = b"{}"
            return r

    with mock.patch.dict(os.environ, env_), mock.patch.object(requests, "post", lambda *a, **k: R(200, {"access_token": next(tokens), "expires_in": 3600})), mock.patch.object(requests, "Session", S):
        c = Client("openaire", 1000, auth=auth.TokenProvider())
        assert c.request("GET", "http://x/y").status_code == 200
    assert sent == ["Bearer first", "Bearer second"]


def test_key_audit_lists_start_urls_and_never_values():
    names = [k[0] for k in auth.KEYS]
    assert "PSYCINFO_START_URL" in names and "WOS_API_KEY" in names
    with mock.patch.dict(os.environ, {"PSYCINFO_START_URL": "https://secret.example/x", "SCOPUS_API_KEY": "SECRETVALUE"}):
        assert "SECRETVALUE" not in json.dumps(auth.audit()) and "secret.example" not in json.dumps(auth.audit())


# --- portal: record once, replay (item 2) ------------------------------------------------------------------------------------------------
GOOD = conftest.GOOD_RECORDING


class FakeLocator:
    def __init__(self, page, label):
        self.page, self.label = page, label

    def fill(self, v):
        self.page.log.append(("fill", self.label, v))

    def click(self):
        self.page.log.append(("click", self.label))
        if self.label == "Export":
            self.page.fire_download()


class FakeDownload:
    suggested_filename = "psy export (1).ris"

    def __init__(self):
        self.saved = None

    def save_as(self, p):
        self.saved = p
        Path(p).write_text("TY  - JOUR\nER  - \n")


class FakeInfo:
    def __init__(self, page):
        self.page = page

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    @property
    def value(self):
        return self.page.last


class FakePage:
    url = "https://search.example.org/results"

    def __init__(self):
        self.log, self.handlers, self.last = [], [], None

    def on(self, ev, fn):
        self.handlers.append(fn)

    def goto(self, u):
        self.log.append(("goto", u))

    def get_by_role(self, role, name=""):
        return FakeLocator(self, name)

    def expect_download(self):
        return FakeInfo(self)

    def fire_download(self):
        self.last = FakeDownload()
        for h in self.handlers:
            h(self.last)


def test_recording_scan_refuses_passwords_and_missing_placeholder():
    assert rec.scan(GOOD) == []
    assert any("password" in i for i in rec.scan(GOOD + '\npage.get_by_label("Password").fill("x")'))
    assert any("@@QUERY@@" in i for i in rec.scan(GOOD.replace("@@QUERY@@", "fixed query")))
    assert any("e-mail" in i for i in rec.scan(GOOD + '\npage.get_by_label("User").fill("me@uni.ch")'))


def test_recording_steps_drop_setup_and_substitute_the_query():
    steps = rec.load_steps(GOOD)
    text = "\n".join(rec.describe(steps))
    assert "launch" not in text and "new_page" not in text and "close()" not in text and "goto" in text
    new, hits = rec.substitute(steps, {rec.TOKEN_QUERY: 'TS=("couple" AND "it\'s")'})
    assert hits == {"@@QUERY@@": 1} and "@@QUERY@@" not in "\n".join(rec.describe(new))
    with pytest.raises(ValueError):
        rec.load_steps("def run(p):\n    pass\n")


def test_replay_types_the_generated_query_saves_downloads_and_pauses_between_steps(tmp_path):
    steps, _ = rec.substitute(rec.load_steps(GOOD), {rec.TOKEN_QUERY: "THE QUERY"})
    page, dls = FakePage(), rec.Downloads(tmp_path / "exp")
    dls.attach(page)
    pauses, checks = [], []
    rec.execute(steps, {"page": page, "context": None, "expect": None, "re": __import__("re")},
                pause=lambda: pauses.append(1), check=lambda: checks.append(1), after=dls.flush)
    assert ("fill", "Search", "THE QUERY") in page.log and ("click", "Export") in page.log
    assert len(pauses) == len(checks) == len(steps)  # a pause and a block check after EVERY step
    assert len(dls.saved) == 1 and dls.saved[0].endswith("01_psy_export_1_.ris") and Path(dls.saved[0]).is_file()


def test_replay_stops_at_the_first_block_page(tmp_path):
    from lit_search.portal.base import Blocked

    steps, _ = rec.substitute(rec.load_steps(GOOD), {rec.TOKEN_QUERY: "q"})
    page, n = FakePage(), {"i": 0}

    def check():
        n["i"] += 1
        if n["i"] == 2:
            raise Blocked("captcha")

    with pytest.raises(Blocked):
        rec.execute(steps, {"page": page, "context": None}, check=check)
    assert ("click", "Export") not in page.log  # nothing after the block was executed


def test_portal_dry_run_uses_the_current_generated_query_and_refuses_bad_recordings(work, capsys, monkeypatch):
    conftest.use_test_blocks()
    monkeypatch.setenv("PSYCINFO_START_URL", "https://library.example.org/psycinfo")
    with pytest.raises(SystemExit, match="portal record"):
        portal_cmd.run("psycinfo", dry_run=True)  # no recording yet: says what to do, invents nothing
    path = portal_cmd.recording_path("psycinfo")
    path.parent.mkdir(parents=True)
    path.write_text(GOOD.replace("@@QUERY@@", "fixed"))
    with pytest.raises(SystemExit, match="@@QUERY@@"):
        portal_cmd.run("psycinfo", dry_run=True)
    path.write_text(GOOD)
    portal_cmd.run("psycinfo", dry_run=True)
    out = capsys.readouterr().out
    assert "TI (" in out and "online*" in out and "goto" in out  # EBSCO syntax, built from the seeds
    with pytest.raises(SystemExit, match="PSYCINFO_START_URL|EMBASE_START_URL"):
        monkeypatch.delenv("EMBASE_START_URL", raising=False)
        portal_cmd.start_url("embase")


def test_portal_all_only_replays_platforms_with_recording_and_url(work, monkeypatch, capsys):
    for v in ("PSYCINFO_START_URL", "EMBASE_START_URL", "CINAHL_START_URL", "CENTRAL_START_URL", "WOS_START_URL", "ICTRP_START_URL"):
        monkeypatch.delenv(v, raising=False)
    monkeypatch.setenv("PSYCINFO_START_URL", "https://x")
    monkeypatch.setenv("EMBASE_START_URL", "https://y")  # URL but no recording
    p = portal_cmd.recording_path("psycinfo")
    p.parent.mkdir(parents=True)
    p.write_text(GOOD)
    ictrp = portal_cmd.recording_path("ictrp")
    ictrp.write_text(GOOD)  # ICTRP has a built-in public start URL
    assert portal_cmd.ready_platforms() == ["psycinfo", "ictrp"]
    portal_cmd.run_all(dry_run=True)
    assert "Skipped" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="only works with"):
        portal_cmd.dispatch("record", "all")


def test_every_manual_query_file_a_platform_needs_exists():
    from lit_search.portal import PLATFORMS

    files = {f for f, _, _ in query.manual_queries()}
    assert {cfg["query_file"] for cfg in PLATFORMS.values()} <= files


# --- expansion: second run + round trip to the seed (v3.2), modelled on the author's real expanded.csv ---------------------
class FakeDatamuse:
    """Tiny Datamuse. Raw scores are made up but the SHAPES come from the author's data: 'online' has no
    WordNet synonym, 'couples' has a tiny sp score while 'couplet' has a big one, 'span' does not point back."""

    SP = {"online*": [("online", 900, 20), ("onliness", 80, 0.0026), ("onliner", 70, 0.0)],
          "couple*": [("couple", 900, 100), ("couplet", 330, 0.9), ("coupled", 330, 10.8), ("couples", 1, 9.9), ("coupley", 0, 0.0)]}
    SYN = {"online": [], "couple": [("dyad", 300, 0.69), ("pair", 273, 28.6), ("span", 231, 11.0), ("twosome", 235, 0.07)]}
    ML = {
        "online": [("networking", 1000, 3.5), ("electronic", 850, 24.3), ("internet", 800, 23.9), ("cyber", 860, 0.6)],
        "electronic": [("digital", 1000, 45.0), ("electronics", 900, 6.7), ("online", 600, 20.0)],
        "internet": [("online", 1000, 20.0), ("web", 900, 60.0)],
        "networking": [("social", 1000, 50.0), ("computer", 900, 80.0)],  # no "online" in it
        "cyber": [("online", 700, 20.0), ("cyberspace", 600, 1.0)],
        "digital": [("electronic", 1000, 24.3), ("online", 500, 20.0)],
        "couple": [("spouse", 1000, 7.4), ("conjugal", 900, 1.1)],
        "pair": [("couple", 900, 100.0), ("two", 800, 200.0)],
        "dyad": [("couple", 800, 100.0)],
        "span": [("length", 1000, 30.0)],  # no "couple"
        "couples": [("couple", 1000, 100.0)],
        "coupled": [("linked", 1000, 5.0)],
        "spouse": [("couple", 700, 100.0)],
    }

    def __init__(self):
        self.calls = []

    def request(self, method, url, **kw):
        p = dict(kw["params"])
        self.calls.append(p)
        r = mock.Mock()
        row = lambda lst: [{"word": w, "score": s, "tags": [f"f:{f}"]} for w, s, f in lst]  # noqa: E731
        if "sp" in p:
            r.json.return_value = row(self.SP.get(p["sp"], []))
        elif "rel_syn" in p:
            r.json.return_value = row(self.SYN.get(p["rel_syn"], []))
        else:
            r.json.return_value = row(self.ML.get(p["ml"], []))
        return r


DATA = {"blocks": {"online": ["online"], "couple": ["couple"]}, "topics": ["psychology", "relationship"], "min_blocks": "auto", "required": [], "target": [1, 2], "min_score": None}


def judged_rows(cands, data=DATA, min_score=0.3):
    _acc, judged = expand.select(cands, data, min_score)
    return {b: {r["text"]: r for r in rows} for b, rows in judged.items()}


def test_second_run_finds_digital_and_the_round_trip_rejects_words_that_do_not_point_back(work):
    cands = expand.fetch(DATA, FakeDatamuse())
    rows = judged_rows(cands)
    on, co = rows["online"], rows["couple"]
    assert on["digital"]["accepted"] and on["digital"]["hop"] == 2 and on["digital"]["via"] == "electronic"  # online -> electronic -> digital
    assert on["internet"]["accepted"] and on["internet"]["hop"] == 1 and 0 < on["internet"]["back"] <= 1
    assert not on["networking"]["accepted"] and "does not point back" in on["networking"]["reason"]
    assert co["pair"]["accepted"] and co["dyad"]["accepted"]
    assert not co["span"]["accepted"] and "does not point back" in co["span"]["reason"]  # the polysemy the author saw
    assert on["digital"]["back"] == pytest.approx(0.5)  # score of the seed in ml(digital), top = 1.0


def test_forms_are_judged_by_frequency_not_by_datamuse_score(work):
    rows = judged_rows(expand.fetch(DATA, FakeDatamuse()))
    co, on = rows["couple"], rows["online"]
    assert co["couples"]["accepted"]  # Datamuse sp score 1 of 900, but a frequent real form that points back
    assert not co["coupley"]["accepted"] and "too rare" in co["coupley"]["reason"]
    assert not co["couplet"]["accepted"] and "too rare" in co["couplet"]["reason"]  # 0.9 per million: a poem
    assert not on["onliness"]["accepted"] and "too rare" in on["onliness"]["reason"]


def test_means_like_scores_are_normalised_to_the_top_not_halved(work):
    cands = expand.fetch(DATA, FakeDatamuse())
    internet = next(c for c in cands["online"] if c["text"] == "internet")
    assert internet["forward"] == pytest.approx(800 / 1000) and internet["hop"] == 1  # v3.0 multiplied this by 0.5


def test_cut_off_is_applied_when_reading_so_retuning_needs_no_datamuse(work):
    fake = FakeDatamuse()
    cands = expand.fetch(DATA, fake)
    n = len(fake.calls)
    loose = judged_rows(cands, min_score=0.05)["online"]
    strict = judged_rows(cands, min_score=0.9)["online"]
    assert sum(r["accepted"] for r in loose.values()) > sum(r["accepted"] for r in strict.values())
    assert "below the cut-off" in strict["digital"]["reason"] or not strict["digital"]["accepted"]
    assert len(fake.calls) == n  # no new request


def test_blocklist_and_other_blocks_seeds_are_vetoed(work):
    (work / "search_blocklist.txt").write_text("# never\npair\n")
    data = {**DATA, "blocks": {"online": ["online"], "couple": ["couple", "internet"]}}
    cands = expand.fetch(data, FakeDatamuse())
    rows = judged_rows(cands, data)
    assert rows["couple"]["pair"]["reason"] == "blocklist"
    assert rows["online"]["internet"]["reason"] == "seed of another block"


def test_topics_are_sent_with_every_means_like_call_including_the_round_trip(work):
    fake = FakeDatamuse()
    expand.fetch(DATA, fake)
    ml_calls = [c for c in fake.calls if "ml" in c]
    assert len(ml_calls) > 4 and all(c["topics"] == "psychology,relationship" for c in ml_calls)
    # the round trip asked for the candidates' own lists, e.g. ml=digital
    assert any(c["ml"] == "digital" for c in ml_calls) and any(c["ml"] == "span" for c in ml_calls)
    assert all(c["md"] == "f" for c in fake.calls)
    assert len(fake.calls) < 60  # a bounded number of Datamuse calls for two seeds


def test_ensure_caches_all_candidates_filters_on_read_and_ignores_unrelated_settings(work):
    fake = FakeDatamuse()
    seeds.save({**seeds.DEFAULT, "blocks": {"online": ["online"], "couple": ["couple"]}})
    ex = expand.ensure(client=fake)
    assert ex["status"].startswith("fetched now") and (work / "01_search" / "terms" / "expanded.csv").is_file()
    texts = [t["text"] for t in ex["blocks"]["online"]]
    assert texts[0] == "online" and "digital" in texts and "networking" not in texts
    n = len(fake.calls)
    csv_text = (work / "01_search" / "terms" / "expanded.csv").read_text()
    assert "does not point back" in csv_text and ",no," in csv_text and ",yes," in csv_text  # rejected rows are kept, with reasons
    seeds.save({**seeds.load(), "min_blocks": 2, "target": [5, 50]})  # changes nothing about the WORDS
    assert expand.ensure(client=fake)["status"].startswith("cached") and len(fake.calls) == n
    seeds.set_min_score(0.95)  # a stricter cut-off: re-filtered from the cache, still no request
    strict = expand.ensure(client=fake)
    assert len(strict["blocks"]["online"]) < len(ex["blocks"]["online"]) and len(fake.calls) == n
    seeds.save({**seeds.load(), "blocks": {"online": ["web"], "couple": ["couple"]}})  # new seed words DO refetch
    expand.ensure(client=fake)
    assert len(fake.calls) > n
    assert expand.ensure(refresh=True, client=fake)["status"].startswith("fetched now")


def test_accepted_terms_are_ranked_seed_first_then_forms_then_best_scores(work):
    seeds.save({**seeds.DEFAULT, "blocks": {"online": ["online"], "couple": ["couple"]}})
    ex = expand.ensure(client=FakeDatamuse())
    ts = expand.to_terms(ex["blocks"])["couple"]
    assert ts[0].text == "couple" and ts[0].origin == "seed"
    assert [t.origin for t in ts] == sorted((t.origin for t in ts), key=lambda o: {"seed": 0, "form": 1, "syn": 2}[o])
    syn_scores = [t.score for t in ts if t.origin == "syn"]
    assert syn_scores == sorted(syn_scores, reverse=True)


def test_min_score_validation_and_expand_command_reports(work, capsys):
    from lit_search.commands import seeds_cmd

    with pytest.raises(ValueError):
        seeds.validate({"blocks": {"a": ["x"]}, "min_score": 1.5})
    seeds.save({**seeds.DEFAULT, "blocks": {"online": ["online"], "couple": ["couple"]}})
    with mock.patch.object(expand, "Client", lambda *a, **k: FakeDatamuse()):
        seeds_cmd.run_expand(show_rejected=True)
    out = capsys.readouterr().out
    assert "2nd run via electronic" in out and "digital" in out and "rejected" in out and "does not point back" in out
    assert "expand --min-score" in out
