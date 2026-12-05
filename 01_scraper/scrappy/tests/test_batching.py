"""v3.3: batching under operator limits, the resume ledger, OpenAlex budget resume, Scopus fallback.
Scenarios are taken from a real log: OpenAIRE 'Max allowed is 4', OpenAlex $1 budget, Scopus 401."""

import itertools
import json
import math
from unittest import mock

import pytest

import conftest
from lit_search import config, ledger, query
from lit_search.http import Client, Skip
from lit_search.queryplan import (
    Term, build_units, count_batches, count_ops, explicit_limit, learned_limit, negotiate, plan_batches,
)
from lit_search.sources.combos import run_combos

NAMES = ["online", "couple", "intervention", "health", "outcome", "satisfaction"]
SEEDS = {"online": 3, "couple": 2, "intervention": 1, "health": 1, "outcome": 2, "satisfaction": 1}


def blocks(extra=10):
    return {n: [Term(f"{n}{i}", "seed" if i < SEEDS[n] else "syn", 1 - i / 30, n) for i in range(SEEDS[n] + extra)] for n in NAMES}


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SEARCH_DIR", tmp_path / "01_search")
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("LIT_SEARCH_SEEDS", str(tmp_path / "seeds.json"))
    monkeypatch.setattr(config, "EMAIL", "tests@example.org")
    saved = dict(config.QUERY_BUDGET)  # tests below change per-source budgets: always restore them
    yield tmp_path
    config.QUERY_BUDGET.clear()
    config.QUERY_BUDGET.update(saved)
    conftest.use_test_blocks()


# --- the limit named by the server -------------------------------------------------------------------------------------
def test_explicit_limit_is_read_from_the_refusal_text():
    msg = 'openaire: HTTP 400: {"message":"Too many logical operators found. Max allowed is 4, found: 9"}'
    assert explicit_limit(RuntimeError(msg)) == 4
    assert explicit_limit(RuntimeError("doaj: HTTP 400: Maximum of 12 boolean clauses")) == 12
    assert explicit_limit(RuntimeError("HTTP 400: Max allowed is 50 requests")) is None  # not about operators
    assert explicit_limit(RuntimeError("HTTP 500: boom")) is None


def test_negotiate_jumps_straight_to_the_named_limit(work):
    sent = []

    def probe(q):
        sent.append(int(q))
        if int(q) > 4:
            raise RuntimeError('openaire: HTTP 400: {"message":"Too many logical operators found. Max allowed is 4, found: 9"}')
        return {"ok": 1}

    neg = negotiate("openaire", blocks(), lambda p: str(p.ops), probe, budget0=30)
    assert len(sent) == 2 and neg.plan.ops <= 4  # one refusal, then exactly the limit (v3.2 needed five tries)
    assert learned_limit("openaire") == 4  # exact, not rounded up to the generic floor of 3


# --- batches ------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("limit", [2, 3, 4, 6, 10])
def test_every_batch_fits_the_limit_and_their_union_is_the_full_query(limit):
    combo = {b: blocks(5)[b] for b in ("online", "couple", "intervention")}
    batches = plan_batches(combo, limit)
    assert batches and all(count_ops({b: len(t) for b, t in bt.items()}) <= limit for bt in batches)
    # exactness: every tuple of terms (one per block) occurs together in at least one batch
    for tup in itertools.product(*[combo[b] for b in combo]):
        assert any(all(t in bt[b] for b, t in zip(combo, tup)) for bt in batches), tup
    assert len(batches) == count_batches(combo, limit)


def test_batches_are_ordered_so_the_seed_batches_run_first():
    combo = {b: blocks(5)[b] for b in ("online", "couple")}
    first = plan_batches(combo, 3)[0]
    assert all(t.origin == "seed" for ts in first.values() for t in ts)


def test_and_structure_that_cannot_fit_is_reported_not_faked():
    combo = {b: blocks()[b] for b in ("online", "couple", "intervention")}
    assert plan_batches(combo, 1) is None and count_batches(combo, 1) is None  # two ANDs alone need 2 operators


def test_units_for_the_openaire_log_scenario_20_combinations_limit_4():
    combos = list(itertools.combinations(NAMES, 3))
    units, info = build_units(combos, blocks(), 4)
    assert info["limit"] == 4 and info["batches"] == len(units) <= config.MAX_BATCHES
    assert all(count_ops({b: len(t) for b, t in u.blocks.items()}) <= 4 for u in units)
    assert {u.label.split(" [")[0] for u in units} == {"+".join(c) for c in combos}  # EVERY combination is covered
    assert info["trimmed"] and info["terms_per_block"] >= 3 and not info["unbatchable"]
    # no block was dropped: each batch has all three blocks of its combination
    assert all(len(u.blocks) == 3 for u in units)


def test_trimming_removes_synonyms_first_and_never_a_seed():
    combos = list(itertools.combinations(NAMES, 3))
    units, info = build_units(combos, blocks(extra=30), 4, cap=60)
    seeds_all = {b: {t.text for t in ts if t.origin == "seed"} for b, ts in blocks().items()}
    used = {}
    for u in units:
        for b, ts in u.blocks.items():
            used.setdefault(b, set()).update(t.text for t in ts)
    assert all(seeds_all[b] <= used[b] for b in NAMES)  # every seed still used
    assert info["trimmed"] and info["batches"] == len(units) <= 60  # trimmed until it fits the cap
    wide, winfo = build_units(combos, blocks(extra=30), 4, cap=10**9)
    assert winfo["batches"] > 50000 and not winfo["trimmed"]  # why the cap exists: untrimmed this is ~88,000 requests


def test_no_limit_means_one_unit_per_combination():
    combos = list(itertools.combinations(NAMES, 3))
    units, info = build_units(combos, blocks(), None)
    assert len(units) == 20 and info["limit"] is None and all(len(u.blocks) == 3 for u in units)


# --- running batches with the ledger -----------------------------------------------------------------------------------------------
def rec(i):
    return {"source_id": f"s:{i}", "doi": "", "title": f"t{i}"}


def test_openaire_scenario_runs_small_batches_not_a_dropped_block(work):
    conftest.use_test_blocks(blocks(2), min_blocks=3)
    config.QUERY_BUDGET["openaire"] = 4
    seen = []

    def fn():
        b = query.get_blocks()
        seen.append({k: [t.text for t in v] for k, v in b.items()})
        return [rec(len(seen))], {"hits": 1, "operators": count_ops({k: len(v) for k, v in b.items()})}

    recs, meta = run_combos("openaire", fn)
    assert all(count_ops({k: len(v) for k, v in s.items()}) <= 4 for s in seen)
    assert all(len(s) == 3 for s in seen)  # three blocks in every request: nothing dropped, nothing matched only locally
    assert meta["operator_limit"] == 4 and meta["batches"] == len(seen) == len(recs) and meta["batches"] > 20
    assert not (work / "01_search" / "state" / "openaire").exists()  # finished: state removed


def test_a_crash_keeps_finished_batches_and_the_next_run_resumes(work):
    conftest.use_test_blocks(blocks(2), min_blocks=3)
    config.QUERY_BUDGET["openaire"] = 4
    calls = {"n": 0}

    def crashing():
        calls["n"] += 1
        if calls["n"] == 8:
            raise KeyboardInterrupt  # Ctrl-C in the middle of the harvest
        return [rec(calls["n"])], {"hits": 1}

    with pytest.raises(KeyboardInterrupt):
        run_combos("openaire", crashing)
    state = work / "01_search" / "state" / "openaire"
    done = json.loads((state / "done.json").read_text())["keys"]
    assert len(done) == 7 and len((state / "records.jsonl").read_text().splitlines()) == 7

    ran = []
    recs, meta = run_combos("openaire", lambda: (ran.append(1) or [rec(100 + len(ran))], {"hits": 1}))
    assert meta["batches_resumed"] == 7 and len(ran) == meta["batches"] - 7  # only the unfinished batches run again
    assert len(recs) == meta["batches"]  # earlier + new records are all returned
    assert not state.exists()


def test_changed_terms_or_threshold_invalidate_old_state(work):
    conftest.use_test_blocks(blocks(2), min_blocks=3)
    config.QUERY_BUDGET["openaire"] = 4
    n = {"i": 0}

    def crash_at_3():
        n["i"] += 1
        if n["i"] == 3:
            raise KeyboardInterrupt
        return [rec(n["i"])], {}

    with pytest.raises(KeyboardInterrupt):
        run_combos("openaire", crash_at_3)
    conftest.use_test_blocks(blocks(3), min_blocks=3)  # different synonyms
    ran = []
    run_combos("openaire", lambda: (ran.append(1) or [], {}))
    assert len(ran) > 20  # nothing was reused


def test_failed_batches_are_reported_kept_for_a_retry_and_only_they_run_again(work):
    conftest.use_test_blocks(blocks(2), min_blocks=5)  # 6 combinations = 6 batches
    n = {"i": 0}

    def flaky():
        n["i"] += 1
        if n["i"] == 2:
            raise RuntimeError("HTTP 502")
        return [rec(n["i"])], {"hits": 1}

    recs, meta = run_combos("pubmed", flaky)
    assert len(recs) == 5 and meta["incomplete"] == "1 of 6 batches failed" and "502" in meta["failed_batches"][0]
    state = work / "01_search" / "state" / "pubmed"
    assert state.exists() and len(json.loads((state / "done.json").read_text())["keys"]) == 5

    ran = []
    recs2, meta2 = run_combos("pubmed", lambda: (ran.append(1) or [rec(99)], {"hits": 1}))
    assert len(ran) == 1 and len(recs2) == 6 and "incomplete" not in meta2  # only the failed batch was repeated
    assert not state.exists()


def test_a_skip_in_any_batch_stops_the_source_immediately(work):
    conftest.use_test_blocks(blocks(2), min_blocks=3)
    n = {"i": 0}

    def not_authorised():
        n["i"] += 1
        raise Skip("Scopus refused this key")

    with pytest.raises(Skip):
        run_combos("scopus", not_authorised)
    assert n["i"] == 1  # v3.2 tried all 20 combinations and logged 20 identical failures


def test_learning_a_limit_midway_replans_the_remaining_work(work):
    conftest.use_test_blocks(blocks(2), min_blocks=3)
    seen = []

    def fn():
        b = query.get_blocks()
        ops = count_ops({k: len(v) for k, v in b.items()})
        seen.append(ops)
        from lit_search.queryplan import remember_limit

        if len(seen) == 1:
            remember_limit("doaj", 4)  # the adapter's negotiation discovered the server limit
        return [rec(len(seen))], {"hits": 1}

    run_combos("doaj", fn)
    assert seen[0] > 4 and all(o <= 4 for o in seen[1:])  # the first request was unlimited, all later ones fit


# --- OpenAlex: partial download within the daily budget --------------------------------------------------------------------------------
def test_openalex_downloads_what_fits_then_resumes_after_the_reset(work, monkeypatch):
    from lit_search.testing.openalex_patch import MockOpenAlex, openalex_mock
    from lit_search.sources.openalex import search_openalex

    conftest.use_test_blocks(None, min_blocks=99)
    monkeypatch.setattr(config, "OPENALEX_KEY", "k")
    monkeypatch.setattr(config, "OA_RATE", 1000)
    monkeypatch.setattr(config, "OPENALEX_RESTRICT", False)
    api = MockOpenAlex(broad_mode="never", daily_remaining_usd=0.0045)  # room for one year slice only
    with openalex_mock(api):
        recs, meta = run_combos("openalex", search_openalex)
    assert meta.get("resumable") and "run `search` again" in meta["incomplete"]
    first = len(recs)
    assert 0 < first < 103  # some year slices, not all
    assert (work / "01_search" / "state" / "openalex").exists()  # the rest is waiting

    api2 = MockOpenAlex(broad_mode="never", daily_remaining_usd=10)  # the next day: plenty of budget
    with openalex_mock(api2):
        recs2, meta2 = run_combos("openalex", search_openalex)
    assert len(recs2) == 103 and not meta2.get("resumable") and "incomplete" not in meta2
    assert not (work / "01_search" / "state" / "openalex").exists()
    year_pages = [q for p, q in api2.calls if p == "GET /works" and "publication_year:" in q.get("filter", "")]
    assert len({q["filter"] for q in year_pages}) == 1  # only the deferred year: yesterday's was not downloaded again


# --- Scopus: view fallback and early stop ----------------------------------------------------------------------------------------------
AUTH = 'scopus: HTTP 401: {"service-error":{"status":{"statusCode":"AUTHORIZATION_ERROR","statusText":"The requestor is not authorized to access the requested view or resource."}}}'


def entry(i):
    return {"eid": f"2-s2.0-{i}", "dc:title": f"Online couple {i}", "prism:doi": f"10.1/s{i}", "prism:coverDate": "2020-01-01", "dc:creator": "A"}


def test_scopus_falls_back_to_standard_view_once_and_keeps_going(work, monkeypatch):
    from lit_search.sources import scopus

    conftest.use_test_blocks(None, min_blocks=99)
    monkeypatch.setitem(scopus._VIEW, "v", "COMPLETE")
    monkeypatch.setenv("SCOPUS_API_KEY", "k")
    views = []

    def fake(self, method, url, ok=(200,), **kw):
        views.append(kw["params"]["view"])
        if kw["params"]["view"] == "COMPLETE":
            raise RuntimeError(AUTH)
        r = mock.Mock()
        r.json.return_value = {"search-results": {"opensearch:totalResults": "1", "entry": [entry(1)], "cursor": {"@next": "x"}}}
        return r

    with mock.patch.object(Client, "request", fake):
        recs, meta = scopus.search_scopus()
    assert views[:2] == ["COMPLETE", "STANDARD"] and meta["view"] == "STANDARD" and len(recs) == 1
    views.clear()
    with mock.patch.object(Client, "request", fake):
        scopus.search_scopus()
    assert "COMPLETE" not in views  # remembered: no second refused request in the next batch
    scopus._VIEW["v"] = "COMPLETE"


def test_scopus_refused_in_every_view_skips_with_instructions(work, monkeypatch):
    from lit_search.sources import scopus

    conftest.use_test_blocks(None, min_blocks=3)
    monkeypatch.setitem(scopus._VIEW, "v", "COMPLETE")
    monkeypatch.setenv("SCOPUS_API_KEY", "k")
    n = {"i": 0}

    def fake(self, method, url, ok=(200,), **kw):
        n["i"] += 1
        raise RuntimeError(AUTH)

    with mock.patch.object(Client, "request", fake):
        with pytest.raises(Skip, match="VPN|SCOPUS_INSTTOKEN"):
            run_combos("scopus", scopus.search_scopus)
    assert n["i"] == 2  # COMPLETE, then STANDARD, then the whole source stops (v3.2: 20 identical failures)
    scopus._VIEW["v"] = "COMPLETE"


# --- ClinicalTrials.gov: Essie expands synonyms, so every block is verified locally -------------------------------------------------------
def test_ctgov_verifies_every_block_locally(work):
    from lit_search.sources.ctgov import search_ctgov

    conftest.use_test_blocks(None, min_blocks=99)

    def study(nct, title, summary):
        return {"protocolSection": {"identificationModule": {"nctId": nct, "briefTitle": title},
                                    "descriptionModule": {"briefSummary": summary}}}

    r = mock.Mock()
    r.json.return_value = {"totalCount": 2, "studies": [study("NCT00000001", "Online couples program", "a web-based intervention"),
                                                        study("NCT00000002", "Diabetes drug trial", "a pill versus placebo")]}
    with mock.patch.object(Client, "request", lambda *a, **k: r):
        recs, meta = search_ctgov()
    assert [x["trial_id"] for x in recs] == ["NCT00000001"] and meta["local_filter_removed"] == 1


# --- the files and messages a person reads -------------------------------------------------------------------------------------------------
def test_openaire_query_file_shows_the_batches_not_a_dropped_block(work):
    conftest.use_test_blocks(blocks(2), min_blocks=3)
    config.QUERY_BUDGET["openaire"] = 4
    text = {f: t for f, _l, t in query.api_queries()}["openaire.txt"]
    assert text.startswith("# operator limit 4: 20 combination(s) are sent as") and "# batch 1: online+couple+intervention [1/" in text
    assert "more batches" in text and "union of the batches is the full query" in text
    assert "satisfaction" not in text.split("# batch 1")[0]  # the header does not pretend a block was dropped


def test_search_announces_unfinished_sources_and_fresh_clears_state(work, capsys):
    from lit_search.commands import search as search_cmd

    conftest.use_test_blocks(None, min_blocks=99)
    state = ledger.state_dir("pubmed")
    state.mkdir(parents=True)
    (state / "done.json").write_text("{}")

    def fake_adapter():
        return [{"source": "pubmed", "source_id": "p:1", "title": "Online couple intervention", "pmid": "1"}], \
            {"hits": 5, "retrieved": 1, "incomplete": "daily budget: 3 of 9 year slices not downloaded yet"}

    with mock.patch.dict(search_cmd.ADAPTERS, {"pubmed": fake_adapter}):
        search_cmd.run(["pubmed"], fresh=True)
    out = capsys.readouterr().out
    assert "UNFINISHED" in out and "pubmed: daily budget" in out and "run the same" in out
    assert not state.exists()  # --fresh removed the old state first


# --- v3.3.1: what the author's second log exposed ----------------------------------------------------------------------------------------------
INVALID = 'scopus: HTTP 400: {"service-error":{"status":{"statusCode":"INVALID_INPUT","statusText":"Exceeds the maximum number allowed for the service level"}}}'


def test_invalid_input_is_not_a_size_problem_so_nothing_is_shrunk(work):
    from lit_search.queryplan import is_too_complex

    assert not is_too_complex(RuntimeError(INVALID))
    assert not is_too_complex(RuntimeError("scopus: HTTP 401: AUTHORIZATION_ERROR The requestor is not authorized"))
    assert is_too_complex(RuntimeError("openaire: HTTP 400: Too many logical operators found. Max allowed is 3"))
    sent = []

    def probe(q):
        sent.append(q)
        raise RuntimeError(INVALID)

    with pytest.raises(RuntimeError, match="INVALID_INPUT"):
        negotiate("scopus", blocks(), lambda p: str(p.ops), probe)
    assert len(sent) == 1  # v3.3 sent EIGHT identical failing requests per batch, 20 batches in a row


def test_a_source_failing_identically_is_stopped_after_three_batches_with_its_work_kept(work):
    conftest.use_test_blocks(blocks(2), min_blocks=3)
    n = {"i": 0}

    def fn():
        n["i"] += 1
        if n["i"] <= 2:
            return [rec(n["i"])], {"hits": 1}
        raise RuntimeError("scopus: no query size was accepted; attempts: [{\"operators\": %d}]" % (40 - n["i"]))

    with pytest.raises(RuntimeError, match="stopped after 3 identical failures"):
        run_combos("scopus", fn)
    assert n["i"] == 5  # 2 good + 3 failures, not 20
    assert len(json.loads((work / "01_search" / "state" / "scopus" / "done.json").read_text())["keys"]) == 2


def test_two_different_failures_do_not_trigger_the_stop(work):
    conftest.use_test_blocks(blocks(2), min_blocks=5)
    n = {"i": 0}

    def fn():
        n["i"] += 1
        if n["i"] % 2:
            raise RuntimeError("HTTP 502 bad gateway")
        return [rec(n["i"])], {"hits": 1}

    recs, meta = run_combos("pubmed", fn)
    assert len(recs) == 3 and "3 of 6 batches failed" in meta["incomplete"]


def test_scopus_standard_view_uses_count_25_and_a_real_input_error_is_not_retried_eight_times(work, monkeypatch):
    from lit_search.sources import scopus

    conftest.use_test_blocks(None, min_blocks=99)
    monkeypatch.setitem(scopus._VIEW, "v", "COMPLETE")
    monkeypatch.setenv("SCOPUS_API_KEY", "k")
    seen = []

    def fake(self, method, url, ok=(200,), **kw):
        seen.append((kw["params"]["view"], kw["params"]["count"], kw.get("attempts")))
        if kw["params"]["view"] == "COMPLETE":
            raise RuntimeError(AUTH)
        if kw["params"]["count"] > 25:
            raise RuntimeError(INVALID)
        r = mock.Mock()
        r.json.return_value = {"search-results": {"opensearch:totalResults": "1", "entry": [entry(1)], "cursor": {"@next": "x"}}}
        return r

    with mock.patch.object(Client, "request", fake):
        recs, meta = scopus.search_scopus()
    assert len(recs) == 1 and meta["view"] == "STANDARD"
    assert all(c <= 25 for _v, c, _a in seen) and all(a == 2 for _v, _c, a in seen[:2])  # probes fail fast
    scopus._VIEW["v"] = "COMPLETE"


def test_probes_ask_for_two_attempts_and_only_told_limits_are_hard_coded(work):
    from lit_search.sources.combos import effective_limit
    from lit_search.sources.epmc import search_epmc

    # only what the server told us is fixed (OpenAIRE); EPMC and DOAJ are DISCOVERED, not guessed (v3.3.x guessed 30)
    assert effective_limit("openaire") == 3 and effective_limit("epmc") is None and effective_limit("doaj") is None
    assert config.MAX_BATCHES >= 1000
    conftest.use_test_blocks(None, min_blocks=99)
    attempts = []

    def fake(self, method, url, ok=(200,), **kw):
        attempts.append(kw.get("attempts"))
        r = mock.Mock()
        r.json.return_value = {"hitCount": 0, "resultList": {"result": []}}
        return r

    with mock.patch.object(Client, "request", fake):
        search_epmc()
    assert attempts[0] == 2  # the first (probe) request fails in seconds, not after ~70 s of retries


def test_client_attempts_limit_the_retries(monkeypatch):
    import time as _time

    import requests as rq

    calls = []

    class S:
        def request(self, method, url, headers=None, **kw):
            calls.append(1)
            r = rq.Response()
            r.status_code = 500
            r._content = b"<html>Error: 500</html>"
            return r

    monkeypatch.setattr(rq, "Session", S)
    monkeypatch.setattr(_time, "sleep", lambda s: None)
    c = Client("epmc", 1000)
    with pytest.raises(RuntimeError, match="failed after retries"):
        c.request("GET", "http://x/y", attempts=2)
    assert len(calls) == 2
    calls.clear()
    with pytest.raises(RuntimeError):
        c.request("GET", "http://x/y")
    assert len(calls) == 6  # the default is unchanged


# --- v3.3.3: what the third log exposed --------------------------------------------------------------------------------------------------------
def test_doaj_pages_through_everything_even_when_the_server_caps_the_page_size(work):
    from lit_search.sources import doaj

    conftest.use_test_blocks(None, min_blocks=99)
    doaj._EFF["size"] = doaj.PAGE
    asked = []

    def item(i):
        return {"id": f"d{i}", "bibjson": {"title": f"Online couple therapy {i}", "abstract": "an intervention", "year": "2020"}}

    def fake(self, method, url, ok=(200,), **kw):
        size, page = kw["params"]["pageSize"], kw["params"]["page"]
        asked.append((page, size))
        got = min(size, 50)  # the real server never returns more than 50, whatever is asked
        start = (page - 1) * size
        r = mock.Mock()
        r.json.return_value = {"total": 120, "results": [item(i) for i in range(start, min(start + got, 120))]}
        return r

    with mock.patch.object(Client, "request", fake):
        recs, meta = doaj.search_doaj()
    assert len(recs) == 120  # v3.3 returned 50 of 120 (log: "50/2700", "50/6294" ...)
    assert asked[0] == (1, doaj.PAGE) and (1, 50) in asked and (2, 50) in asked and (3, 50) in asked
    assert doaj._EFF["size"] == 50
    asked.clear()
    with mock.patch.object(Client, "request", fake):
        doaj.search_doaj()
    assert all(size == 50 for _p, size in asked)  # the next batch starts with the size the server really uses
    doaj._EFF["size"] = doaj.PAGE


def test_openalex_without_budget_defers_cleanly_and_keeps_earlier_work(work, monkeypatch):
    from lit_search.http import Defer

    conftest.use_test_blocks(blocks(2), min_blocks=5)
    calls = {"n": 0}

    def no_budget():
        calls["n"] += 1
        raise Defer("OpenAlex daily budget used up ($0 left), it resets 2026-11-23T00:00:00Z")

    recs, meta = run_combos("openalex", no_budget)
    assert calls["n"] == 1 and recs == []  # stopped at once: not 3 failures, not 6 batches
    assert meta["resumable"] and "stopped for today" in meta["incomplete"] and "resets 2026-11-23" in meta["incomplete"]


def test_a_quota_refusal_from_the_server_is_a_deferral_not_a_failure(work):
    conftest.use_test_blocks(blocks(2), min_blocks=5)
    n = {"i": 0}

    def fn():
        n["i"] += 1
        if n["i"] <= 2:
            return [rec(n["i"])], {"hits": 1}
        raise RuntimeError('openalex: HTTP 429, server asks to wait 3120s. {"message":"Insufficient budget. This request costs $0.001 but you only have $0 remaining. Resets at midnight UTC."}')

    recs, meta = run_combos("openalex", fn)
    assert n["i"] == 3 and len(recs) == 2  # the two finished batches are returned, the rest waits
    assert meta["resumable"] and "stopped for today" in meta["incomplete"] and "failed_batches" not in meta
    state = work / "01_search" / "state" / "openalex"
    assert len(json.loads((state / "done.json").read_text())["keys"]) == 2
    ran = []
    recs2, meta2 = run_combos("openalex", lambda: (ran.append(1) or [rec(50 + len(ran))], {"hits": 1}))  # the next day
    assert len(ran) == meta2["batches"] - 2 and not meta2.get("resumable")


def test_anchor_mode_when_the_ands_alone_exceed_the_limit(work):
    from lit_search.queryplan import anchors, local_filter

    names5 = ("online", "couple", "intervention", "health", "outcome")
    assert anchors(names5, 3) == (("online", "couple", "intervention"), ("health", "outcome"))
    assert anchors(names5[:3], 3) == (names5[:3], ())  # three blocks need 2 ANDs: they fit
    combos = list(itertools.combinations(NAMES, 5))
    units, info = build_units(combos, blocks(), 3)
    assert info["anchored"] and len(info["anchored"]) == 6 and not info["unbatchable"]
    for u in units:
        assert len(u.blocks) == 3 and len(u.extra) == 2  # three blocks are sent, two are checked locally
        assert count_ops({b: len(t) for b, t in u.blocks.items()}) <= 3
        assert all(len(ts) > 3 for ts in u.extra.values())  # the local check knows ALL terms of those blocks
    assert info["batches"] == len(units) <= config.MAX_BATCHES


def test_extra_blocks_are_verified_locally_on_what_the_source_returns(work):
    from lit_search.queryplan import local_filter

    conftest.use_test_blocks(blocks(2), min_blocks=5)
    config.QUERY_BUDGET["openaire"] = 3
    seen = {}

    def fn():
        b = query.get_blocks()
        full = {t.text for ts in query.all_blocks().values() for t in ts}
        sent = [t.text for ts in b.values() for t in ts]
        good = {"source_id": f"good{len(seen)}", "title": " ".join(sent), "abstract": " ".join(sorted(full)), "flags": ""}
        bad = {"source_id": f"bad{len(seen)}", "title": " ".join(sent), "abstract": "nothing else here", "flags": ""}
        seen[len(seen)] = (len(b),)
        kept, _removed = local_filter([good, bad], b, list(b))
        return kept, {"hits": 2}

    recs, meta = run_combos("openaire", fn)
    assert recs and all(r["source_id"].startswith("good") for r in recs)  # the records lacking the other blocks are gone
    assert all(n == 3 for (n,) in seen.values())


def test_many_batches_hide_routine_lines_but_show_progress_and_warnings(work, capsys):
    from lit_search.http import log

    conftest.use_test_blocks(blocks(2), min_blocks=3)
    config.QUERY_BUDGET["openaire"] = 4
    n = {"i": 0}

    def fn():
        n["i"] += 1
        log("openaire", f"50/{n['i']}00")
        log("openaire", "local filter on online, couple: kept 5, removed 45")
        if n["i"] == 2:
            log("openaire", "WARNING: something worth reading")
        return [rec(n["i"])], {"hits": 1}

    run_combos("openaire", fn)
    out = capsys.readouterr().out
    assert "[openaire] 50/" not in out and "local filter" not in out  # hundreds of identical lines are hidden
    assert "WARNING: something worth reading" in out and "progress:" in out and "routine lines are hidden" in out


def test_saved_state_from_an_older_version_is_discarded(work):
    conftest.use_test_blocks(blocks(2), min_blocks=6)
    state = work / "01_search" / "state" / "doaj"
    state.mkdir(parents=True)
    (state / "done.json").write_text(json.dumps({"fingerprint": "written-by-v3.3", "keys": ["abc"]}))
    (state / "records.jsonl").write_text(json.dumps(rec(1)) + "\n")  # a record from a truncated batch
    ran = []
    recs, meta = run_combos("doaj", lambda: (ran.append(1) or [rec(2)], {"hits": 1}))
    assert len(ran) == 1 and [r["source_id"] for r in recs] == ["s:2"]  # nothing from the old state was reused
