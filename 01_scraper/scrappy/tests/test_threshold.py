"""v3.1: "a paper must match at least k of the n blocks": combinations, calibration, per-combination search."""

import itertools
import math
import threading
from unittest import mock

import pytest

import conftest
from lit_search import calibrate, config, query, seeds
from lit_search.http import Client, Skip
from lit_search.queryplan import Term
from lit_search.sources import ADAPTERS
from lit_search.sources.combos import run_combos

NAMES = ["online", "couple", "intervention", "health", "outcome", "satisfaction"]


def six(per=3):
    return {n: [Term(n, "seed", 1.0, n)] + [Term(f"{n}_syn{i}", "syn", 1 - i / 10, n) for i in range(per)] for n in NAMES}


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SEARCH_DIR", tmp_path / "01_search")
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("LIT_SEARCH_SEEDS", str(tmp_path / "seeds.json"))
    monkeypatch.setattr(config, "EMAIL", "tests@example.org")  # other tests may have cleared it
    yield tmp_path
    conftest.use_test_blocks()


# --- the combinations -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("k", [1, 2, 3, 4, 5, 6])
def test_number_of_combinations_is_n_choose_k_and_order_is_priority(work, k):
    conftest.use_test_blocks(six(), min_blocks=k)
    combos = query.threshold_combos()
    assert len(combos) == math.comb(6, k)
    assert all(list(c) == [b for b in NAMES if b in c] for c in combos)  # each keeps the seeds-file order
    assert combos[0] == tuple(NAMES[:k])  # the most important blocks come first


def test_k_equal_n_is_the_strict_and_and_k_1_is_the_plain_or(work):
    conftest.use_test_blocks(six(), min_blocks=6)
    assert query.threshold_combos() == [tuple(NAMES)]
    conftest.use_test_blocks(six(), min_blocks=1)
    assert query.threshold_combos() == [(n,) for n in NAMES]


def test_combination_query_is_exactly_at_least_k_blocks(work):
    """Property: a record qualifies by 'matches >= k blocks' iff it matches ALL blocks of SOME combination."""
    conftest.use_test_blocks(six(), min_blocks=3)
    combos = query.threshold_combos()
    for r in range(0, 7):
        for matched in itertools.combinations(NAMES, r):
            by_count = len(matched) >= 3
            by_union = any(set(c) <= set(matched) for c in combos)
            assert by_count == by_union, matched


def test_required_blocks_are_in_every_combination_and_count_toward_k(work):
    conftest.use_test_blocks(six(), min_blocks=3)
    seeds.save({**seeds.DEFAULT, "required": ["couple"]})
    combos = query.threshold_combos()
    assert len(combos) == math.comb(5, 2) and all("couple" in c and len(c) == 3 for c in combos)
    assert query.satisfies_threshold({"couple", "online", "health"})
    assert not query.satisfies_threshold({"online", "health", "outcome"})  # three blocks, but couple is missing
    assert not query.satisfies_threshold({"couple", "online"})


def test_k_is_clamped_and_auto_falls_back_to_half_the_blocks(work):
    conftest.use_test_blocks(six(), min_blocks=99)
    assert query.min_blocks() == 6
    conftest.use_test_blocks(six(), min_blocks=0)
    assert query.min_blocks() == 1
    query.set_min_blocks(None)
    seeds.save({**seeds.DEFAULT, "min_blocks": "auto"})
    assert query.min_blocks() == 3  # no calibration yet: ceil(6 / 2)
    seeds.save({**seeds.DEFAULT, "min_blocks": 2})
    assert query.min_blocks() == 2


def test_too_many_combinations_is_refused(work, monkeypatch):
    conftest.use_test_blocks({f"b{i}": [Term(f"w{i}")] for i in range(12)}, min_blocks=6)
    with pytest.raises(ValueError, match="block combinations"):
        query.threshold_combos()


# --- seeds file ----------------------------------------------------------------------------------------------------
def test_seeds_validate_threshold_required_and_target():
    d = seeds.validate({"blocks": {"a": ["x"], "b": ["y"]}, "min_blocks": "3", "required": ["A"], "target": [10, 20]})
    assert d["min_blocks"] == 3 and d["required"] == ["a"] and d["target"] == [10, 20]
    assert seeds.validate({"blocks": {"a": ["x"]}})["min_blocks"] == "auto"
    for bad in ({"min_blocks": 0}, {"min_blocks": "many"}, {"target": [5, 1]}, {"target": [1]}):
        with pytest.raises(ValueError):
            seeds.validate({"blocks": {"a": ["x"]}, **bad})
    # a required block that no longer exists (you deleted it) is dropped quietly, not an error
    assert seeds.validate({"blocks": {"a": ["x"]}, "required": ["zzz", "a"]})["required"] == ["a"]


def test_seeds_default_target_is_100k_to_1m_and_threshold_can_be_set(work):
    d = seeds.load()
    assert d["target"] == [100000, 1000000] and d["min_blocks"] == "auto"
    assert seeds.set_threshold("4")["min_blocks"] == 4 and seeds.set_threshold("auto")["min_blocks"] == "auto"


# --- running a source once per combination ----------------------------------------------------------------------------
def rec(i, **kw):
    return {"source_id": f"s:{i}", "doi": "", "title": f"t{i}", **kw}


def test_strict_threshold_runs_the_source_once_unchanged(work):
    conftest.use_test_blocks(six(), min_blocks=6)
    calls = []
    recs, meta = run_combos("x", lambda: (calls.append(list(query.get_blocks())) or [rec(1)], {"hits": 1}))
    assert calls == [NAMES] and recs == [rec(1)] and "combinations" not in meta


def test_each_combination_sees_only_its_blocks_and_results_are_unioned(work):
    conftest.use_test_blocks(six(), min_blocks=2)
    seen = []

    def fn():
        blocks = list(query.get_blocks())
        seen.append(blocks)
        return [rec("shared"), rec("-".join(blocks))], {"hits": 10, "retrieved": 2, "query": "Q " + "+".join(blocks), "operators": 4}

    recs, meta = run_combos("pubmed", fn)
    assert len(seen) == 15 and all(len(b) == 2 for b in seen)
    assert len(recs) == 1 + 15  # 'shared' once, plus one record per combination
    assert meta["hits"] == 150 and meta["retrieved"] == 16 and meta["min_blocks"] == 2
    assert meta["batches"] == 15 and len(meta["details"]) == 15 and meta["details"][0]["batch"] == "online+couple"
    assert "more than once" in meta["hits_note"]
    assert list(query.get_blocks()) == NAMES  # the narrowing ended with the context


def test_a_failing_combination_does_not_lose_the_others_and_a_skip_skips_the_source(work):
    conftest.use_test_blocks(six(), min_blocks=5)  # 6 combinations
    n = {"i": 0}

    def flaky():
        n["i"] += 1
        if n["i"] == 3:
            raise RuntimeError("boom")
        return [rec(n["i"])], {"hits": 1}

    recs, meta = run_combos("x", flaky)
    assert len(recs) == 5 and "1 of 6 batches failed" in meta["incomplete"] and "boom" in meta["failed_batches"][0]

    def skip():
        raise Skip("no key")

    with pytest.raises(Skip):
        run_combos("x", skip)
    with pytest.raises(RuntimeError, match="identical failures|every batch failed"):
        run_combos("y", lambda: (_ for _ in ()).throw(RuntimeError("down")))


def test_narrowing_is_per_thread_so_parallel_sources_do_not_interfere(work):
    conftest.use_test_blocks(six(), min_blocks=6)
    full = query.all_blocks()
    results, barrier = {}, threading.Barrier(2)

    def worker(name, subset):
        with query.use_blocks({b: full[b] for b in subset}):
            barrier.wait()  # both threads are inside their own narrowing at the same moment
            results[name] = list(query.get_blocks())

    ts = [threading.Thread(target=worker, args=("a", ["online"])), threading.Thread(target=worker, args=("b", ["health", "outcome"]))]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert results == {"a": ["online"], "b": ["health", "outcome"]}
    assert list(query.get_blocks()) == NAMES


def test_registered_adapter_searches_one_query_per_combination(work):
    conftest.use_test_blocks(None, min_blocks=2)  # three test blocks -> 3 combinations of 2
    sent = []

    def fake(self, method, url, ok=(200,), **kw):
        sent.append(kw["params"]["query"])
        r = mock.Mock()
        r.json.return_value = {"hitCount": 1, "resultList": {"result": [
            {"source": "MED", "id": f"id{len(sent)}", "pmid": str(len(sent)), "title": "online couple intervention", "abstractText": "x"}]}}
        return r

    with mock.patch.object(Client, "request", fake):
        recs, meta = ADAPTERS["epmc"]()
    assert len(sent) == 3 and len(recs) == 3 and meta["retrieved"] == 3
    assert all(q.count(" AND ") == 1 for q in sent)  # two blocks per query, not three
    assert sent[0].startswith("(TITLE_ABS:online*") and "TITLE_ABS:couple*" in sent[0]


def test_osf_applies_the_threshold_itself_in_one_pass(work):
    from lit_search.sources import NATIVE_THRESHOLD

    assert "osf" in NATIVE_THRESHOLD and ADAPTERS["osf"].__name__ == "search_osf"
    conftest.use_test_blocks(None, min_blocks=2)
    assert query.satisfies_threshold({"online", "couple"}) and not query.satisfies_threshold({"online"})


# --- per-combination query files ------------------------------------------------------------------------------------------
def test_query_files_list_every_combination_and_ovid_uses_history_lines(work):
    conftest.use_test_blocks(six(), min_blocks=3)
    files = {f: t for f, _l, t in query.manual_queries()}
    assert files["wos.txt"].count("# combination") == 20 and files["wos.txt"].startswith("# combination 1/20: online+couple+intervention")
    lines = files["ovid.txt"].splitlines()
    assert len(lines) == 6 + 20 + 1 and lines[6].endswith("1 and 2 and 3") and " or " in lines[-1]
    api = {f: t for f, _l, t in query.api_queries()}
    assert api["pubmed.txt"].count("# combination") == 20
    assert query.threshold_info()["combinations"] == 20 and query.terms_snapshot()["threshold"]["min_blocks"] == 3
    conftest.use_test_blocks(six(), min_blocks=6)
    assert "# combination" not in dict((f, t) for f, _l, t in query.manual_queries())["wos.txt"]


# --- calibration --------------------------------------------------------------------------------------------------------------------
def test_choose_k():
    assert calibrate.choose_k({6: 3000, 5: 40000, 4: 300000, 3: 4_000_000}, 100_000, 1_000_000)[0] == 4
    assert calibrate.choose_k({6: 150_000, 5: 400_000, 4: 900_000, 3: 4_000_000}, 100_000, 1_000_000)[0] == 6  # strictest inside
    k, why = calibrate.choose_k({6: 30, 5: 400, 4: 3000}, 100_000, 1_000_000)
    assert k == 4 and "BELOW" in why
    k, why = calibrate.choose_k({6: 2_000_000, 5: 5_000_000}, 100_000, 1_000_000)
    assert k == 6 and "ABOVE" in why
    assert calibrate.choose_k({6: 50_000, 5: 90_000, 4: 2_000_000}, 100_000, 1_000_000)[0] == 5  # 90k is nearer on a log scale than 2M
    assert calibrate.choose_k({6: 50_000, 5: 120_000 * 0 + 99_000, 4: 1_100_000}, 100_000, 1_000_000)[0] == 5


class FakePubMed:
    """esearch with history: every search gets the next query key; '#a OR #b' is a union query."""

    def __init__(self, count_of=lambda q: 1000, union=777, fail_union=False):
        self.calls, self.n, self.count_of, self.union, self.fail_union = [], 0, count_of, union, fail_union

    def request(self, method, url, **kw):
        d = kw["data"]
        self.calls.append(dict(d))
        r = mock.Mock()
        if d["term"].startswith("#"):
            if self.fail_union:
                raise RuntimeError("pubmed: HTTP 400")
            count = self.union
        else:
            count = self.count_of(d["term"])
        self.n += 1
        r.content = f"<eSearchResult><Count>{count}</Count><WebEnv>WEB1</WebEnv><QueryKey>{self.n}</QueryKey></eSearchResult>".encode()
        return r


def test_pubmed_counts_use_history_and_union_each_k(work):
    conftest.use_test_blocks(six(), min_blocks=3)
    fake = FakePubMed()
    out = calibrate.pubmed_counts([6, 5], client=fake)
    assert out[6] == (1000, "exact") and out[5] == (777, "exact (history union)")
    union_call = [c for c in fake.calls if c["term"].startswith("#")][0]
    assert union_call["term"] == " OR ".join(f"#{i}" for i in range(2, 8)) and union_call["WebEnv"] == "WEB1"
    assert all(c["usehistory"] == "y" and c["retmax"] == 0 for c in fake.calls)
    assert "WebEnv" not in fake.calls[0] and fake.calls[1]["WebEnv"] == "WEB1"


def test_pubmed_counts_stop_once_a_count_exceeds_the_target_and_estimate_if_union_fails(work):
    conftest.use_test_blocks(six(), min_blocks=3)
    out = calibrate.pubmed_counts([6, 5, 4, 3], stop_above=500, client=FakePubMed())
    assert list(out) == [6]  # 1000 > 500 already: smaller k can only be larger
    out = calibrate.pubmed_counts([5], client=FakePubMed(fail_union=True))
    n, method = out[5]
    assert method.startswith("estimate") and 1000 <= n <= 6000  # between the largest combination and the sum


def test_calibrate_run_caches_and_ensure_k_never_measures_twice(work):
    conftest.use_test_blocks(six(), min_blocks=3)
    seeds.save({**seeds.DEFAULT, "min_blocks": "auto", "target": [100, 100000]})
    fake = FakePubMed(count_of=lambda q: 30000, union=60000)
    res = calibrate.run(client=fake)
    assert res["chosen"] == 6 and res["counts"]["6"]["estimated_total"] == int(30000 * config.CALIBRATION_FACTOR)
    query.set_min_blocks(None)  # read the setting (auto) instead of the test override
    assert calibrate.cached_k() == 6 and query.min_blocks() == 6  # auto now reads the cache
    calls = len(fake.calls)
    assert calibrate.ensure_k(print_fn=lambda *a: None) == 6 and len(fake.calls) == calls
    seeds.save({**seeds.DEFAULT, "min_blocks": "auto", "target": [100, 200000]})  # a new target invalidates it
    assert calibrate.cached_k() is None


def test_fixed_threshold_needs_no_measurement_and_failures_fall_back(work, monkeypatch):
    conftest.use_test_blocks(six(), min_blocks=99)
    seeds.save({**seeds.DEFAULT, "min_blocks": 2})
    query.set_min_blocks(None)
    assert calibrate.ensure_k(print_fn=lambda *a: None) == 2
    seeds.save({**seeds.DEFAULT, "min_blocks": "auto"})
    monkeypatch.setattr(config, "EMAIL", None)  # PubMed cannot be asked: say so and carry on with half of the blocks
    assert calibrate.ensure_k(print_fn=lambda *a: None) == 3


def test_report_marks_the_chosen_k(capsys, work):
    conftest.use_test_blocks(six(), min_blocks=3)
    res = {"target": [100, 1000], "factor": 2.0, "chosen": 4, "why": "strictest k inside the target",
           "counts": {"5": {"pubmed": 10, "method": "exact", "estimated_total": 20}, "4": {"pubmed": 300, "method": "exact (history union)", "estimated_total": 600}}}
    calibrate.report(res)
    out = capsys.readouterr().out
    assert "<== chosen" in out and "at least 4 of 6" in out and "min_blocks = 4" in out


# --- portal: one replay per combination ----------------------------------------------------------------------------------------------------
def test_portal_prepares_one_search_per_combination_and_limits_with_combos(work, monkeypatch):
    from lit_search.commands import portal as portal_cmd
    GOOD = conftest.GOOD_RECORDING
    conftest.use_test_blocks(six(), min_blocks=3)
    p = portal_cmd.recording_path("wos")
    p.parent.mkdir(parents=True)
    p.write_text(GOOD)
    plans = portal_cmd._prepare("wos")
    assert len(plans) == 20 and plans[0][0] == "online+couple+intervention" and plans[0][1].startswith("TS=(")
    assert len(portal_cmd._prepare("wos", max_combos=2)) == 2
    monkeypatch.setenv("WOS_START_URL", "https://x")
    portal_cmd.run("wos", dry_run=True, max_combos=2)
    conftest.use_test_blocks(six(), min_blocks=6)
    assert len(portal_cmd._prepare("wos")) == 1


def test_calibrate_tells_how_to_set_min_blocks_and_apply_saves_it(work, capsys):
    from lit_search import cli

    conftest.use_test_blocks(six(), min_blocks=3)
    res = {"target": [100, 1000], "factor": 2.0, "chosen": 4, "why": "strictest k inside the target",
           "counts": {"4": {"pubmed": 300, "method": "exact", "estimated_total": 600}}}
    calibrate.report(res)
    assert "python run.py seeds threshold 4" in capsys.readouterr().out
    seeds.save({**seeds.DEFAULT, "min_blocks": "auto"})
    with mock.patch.object(calibrate, "run", lambda *a, **k: res):
        cli.main(["calibrate", "--apply"])
    assert seeds.load()["min_blocks"] == 4 and "Saved: min_blocks = 4" in capsys.readouterr().out
    cli.main(["seeds", "threshold", "5"])  # the direct way: any number you prefer
    assert seeds.load()["min_blocks"] == 5
