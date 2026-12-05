"""v3.3.4: editing the seeds is easy and cheap; limits are discovered; saved state survives a hard kill."""

import json
from unittest import mock

import pytest

import conftest
from lit_search import config, expand, ledger, query, seeds
from lit_search.commands import seeds_cmd
from lit_search.http import log, quiet
from lit_search.queryplan import Term, learned_limit, negotiate
from lit_search.sources.combos import effective_limit, run_combos


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SEARCH_DIR", tmp_path / "01_search")
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("LIT_SEARCH_SEEDS", str(tmp_path / "seeds.json"))
    monkeypatch.setattr(config, "EMAIL", "tests@example.org")
    saved = dict(config.QUERY_BUDGET)
    yield tmp_path
    config.QUERY_BUDGET.clear()
    config.QUERY_BUDGET.update(saved)
    conftest.use_test_blocks()


def names():
    return list(seeds.load()["blocks"])


# --- adding / removing whole blocks and single words ------------------------------------------------------------------------
def test_add_a_block_add_words_remove_words_remove_a_block(work, capsys):
    seeds_cmd.run_seeds("add", "wellbeing", ["mood", "stress"])
    assert names()[-1] == "wellbeing" and seeds.load()["blocks"]["wellbeing"] == ["mood", "stress"]  # new blocks go last
    seeds_cmd.run_seeds("add", "wellbeing", ["sleep", "mood"])
    assert seeds.load()["blocks"]["wellbeing"] == ["mood", "stress", "sleep"]  # no duplicates
    seeds_cmd.run_seeds("remove", "wellbeing", ["stress"])
    assert seeds.load()["blocks"]["wellbeing"] == ["mood", "sleep"]
    seeds_cmd.run_seeds("remove", "wellbeing", ["mood", "sleep"])
    assert "wellbeing" not in names()  # the last word of a block takes the block with it
    seeds_cmd.run_seeds("remove", "satisfaction")
    assert "satisfaction" not in names() and len(names()) == 5
    seeds_cmd.run_seeds("set", "outcome", ["result"])
    assert seeds.load()["blocks"]["outcome"] == ["result"]
    assert "outcome" in capsys.readouterr().out


def test_the_file_explains_itself_and_survives_a_round_trip(work):
    seeds.load()
    raw = json.loads((work / "seeds.json").read_text())
    assert "_help" in raw and any("order" in line.lower() for line in raw["_help"])
    seeds_cmd.run_seeds("add", "x", ["one"])
    assert "_help" in json.loads((work / "seeds.json").read_text())  # still there after a save
    assert seeds.load()["blocks"]["x"] == ["one"]


def test_order_sets_the_priority_and_unlisted_blocks_follow(work):
    seeds_cmd.run_seeds("order", None, ["couple", "satisfaction"])
    assert names()[:2] == ["couple", "satisfaction"] and names()[2:] == ["online", "intervention", "health", "outcome"]
    with pytest.raises(SystemExit, match="unknown block"):
        seeds_cmd.run_seeds("order", None, ["nonsense"])
    query.reload_terms()
    conftest.use_test_blocks(min_blocks=99)


def test_required_blocks_follow_deleted_blocks(work):
    seeds_cmd.run_seeds("required", None, ["couple"])
    assert seeds.load()["required"] == ["couple"]
    seeds_cmd.run_seeds("remove", "couple")  # deleting the block also drops it from `required`
    assert seeds.load()["required"] == []
    seeds_cmd.run_seeds("required", None, ["online", "health"])
    seeds_cmd.run_seeds("required", None, ["none"])
    assert seeds.load()["required"] == []


def test_friendly_errors_not_tracebacks(work):
    for action, block, words, msg in (("add", None, [], "needs --block"), ("order", None, [], "needs the block names"),
                                       ("remove", None, [], "needs --block"), ("threshold", None, [], "whole number or auto")):
        with pytest.raises(SystemExit, match=msg):
            seeds_cmd.run_seeds(action, block, words)
    for n in list(names())[:-1]:
        seeds_cmd.run_seeds("remove", n)
    with pytest.raises(SystemExit, match="at least one block"):
        seeds_cmd.run_seeds("remove", names()[0])


def test_hand_editing_the_json_is_forgiving(work, capsys):
    (work / "seeds.json").write_text(json.dumps({
        "blocks": {"Online": "online, digital", "couple": ["couple"], "outcome": ["effect", "outcome"]},
        "min_blocks": 6, "required": ["satisfaction"]}))  # a deleted block is still listed as required, min_blocks too high
    d = seeds.load()
    assert list(d["blocks"]) == ["online", "couple", "outcome"] and d["blocks"]["online"] == ["online", "digital"]
    assert d["required"] == []
    seeds.show()
    assert "only 3 blocks exist" in capsys.readouterr().out
    conftest.use_test_blocks(None, min_blocks=None)
    query.set_min_blocks(None)
    expand_blocks = {b: [Term(w, "seed", 1, w) for w in ws] for b, ws in d["blocks"].items()}
    query.set_blocks(expand_blocks)
    assert query.min_blocks() == 3 and query.threshold_combos() == [("online", "couple", "outcome")]  # clamped, one combination


# --- the synonym cache is per seed word ----------------------------------------------------------------------------------------
class Counting:
    """Datamuse that records which words were asked about."""

    def __init__(self):
        self.asked = []

    def request(self, method, url, **kw):
        p = kw["params"]
        self.asked.append(p.get("ml") or p.get("rel_syn") or p["sp"].rstrip("*"))
        r = mock.Mock()
        r.json.return_value = []
        return r


def asked_words(c):
    return {w for w in c.asked}


def test_adding_a_block_asks_datamuse_only_about_the_new_words(work):
    seeds.save({**seeds.DEFAULT, "blocks": {"online": ["online"], "couple": ["couple"]}})
    first = Counting()
    expand.ensure(client=first)
    assert asked_words(first) == {"online", "couple"} and expand.cache_path().is_file()
    second = Counting()
    ex = expand.ensure(client=second)
    assert second.asked == [] and ex["status"].startswith("cached")
    seeds_cmd.run_seeds("add", "wellbeing", ["mood"])
    seeds.save({**seeds.load(), "blocks": {k: v for k, v in seeds.load()["blocks"].items() if k in ("online", "couple", "wellbeing")}})
    third = Counting()
    ex = expand.ensure(client=third)
    assert asked_words(third) == {"mood"} and ex["status"].startswith("fetched now (1 new seed word(s), 2 cached)")
    seeds_cmd.run_seeds("remove", "online")  # removing needs no request at all
    fourth = Counting()
    expand.ensure(client=fourth)
    assert fourth.asked == []
    seeds_cmd.run_seeds("add", "couple", ["dyad"])  # a new word in an old block: only that word
    fifth = Counting()
    expand.ensure(client=fifth)
    assert asked_words(fifth) == {"dyad"}


def test_changed_topics_or_refresh_ask_again_and_a_failure_keeps_what_arrived(work):
    seeds.save({**seeds.DEFAULT, "blocks": {"online": ["online"], "couple": ["couple"]}})
    expand.ensure(client=Counting())
    seeds.save({**seeds.load(), "topics": ["sociology"]})  # the topic hint changes every candidate list
    c = Counting()
    expand.ensure(client=c)
    assert asked_words(c) == {"online", "couple"}
    c2 = Counting()
    expand.ensure(refresh=True, client=c2)
    assert asked_words(c2) == {"online", "couple"}

    class Flaky:
        def __init__(self):
            self.n = 0

        def request(self, method, url, **kw):
            self.n += 1
            if kw["params"].get("ml") == "mood" or kw["params"].get("sp") == "mood*":
                raise RuntimeError("down")
            r = mock.Mock()
            r.json.return_value = []
            return r

    seeds.save({**seeds.load(), "blocks": {"online": ["online"], "couple": ["couple"], "w": ["stress", "mood"]}})
    ex = expand.ensure(client=Flaky())
    assert ex["status"].startswith("seeds only")  # the search still runs
    again = Counting()
    expand.ensure(client=again)
    assert "stress" not in asked_words(again) and "mood" in asked_words(again)  # 'stress' arrived before the failure and was kept


# --- limits are discovered, not guessed ---------------------------------------------------------------------------------------
def test_unknown_limits_are_discovered_and_remembered_after_two_refusals(work):
    blocks = {n: [Term(f"{n}{i}", "seed" if i == 0 else "syn", 1 - i / 20, n) for i in range(8)] for n in ("a", "b", "c")}
    sent = []

    def probe(q):
        sent.append(int(q))
        if int(q) > 12:  # an EPMC-like server: HTTP 500 pages for a long query
            raise RuntimeError("epmc: failed after retries (500)")
        return {"ok": 1}

    neg = negotiate("epmc", blocks, lambda p: str(p.ops), probe, budget0=None)
    assert sent[0] == 23 and neg.plan.ops <= 12 and len(neg.attempts) >= 2  # starts unlimited, then shrinks
    assert learned_limit("epmc") == max(neg.plan.ops, 3)
    assert effective_limit("epmc") == learned_limit("epmc")  # the NEXT batches (and runs) use it

    n = {"i": 0}

    def outage_once(q):
        n["i"] += 1
        if n["i"] == 1:
            raise RuntimeError("doaj: failed after retries (503)")
        return {"ok": 1}

    negotiate("doaj", blocks, lambda p: str(p.ops), outage_once, budget0=None)
    assert learned_limit("doaj") is None  # one blip is not a limit


# --- a hard kill must not destroy saved work ----------------------------------------------------------------------------------
def test_ledger_survives_a_cut_off_line_and_a_leftover_temp_file(work):
    led = ledger.Ledger("openaire", "fp1")
    led.add("k1", [{"source_id": "a", "title": "A"}])
    led.add("k2", [{"source_id": "b", "title": "B"}])
    d = ledger.state_dir("openaire")
    with open(d / "records.jsonl", "a", encoding="utf-8") as fh:
        fh.write('{"source_id": "c", "title": "cut of')  # the process was killed in the middle of this line
    (d / "done.json.tmp").write_text("{broken")  # ... or in the middle of saving the key list
    again = ledger.Ledger("openaire", "fp1")
    assert again.done("k1") and again.done("k2") and again.resumed == 2
    assert sorted(r["source_id"] for r in again.records()) == ["a", "b"]  # the damaged line is skipped, not a crash
    again.add("k3", [{"source_id": "c", "title": "C"}])
    assert sorted(r["source_id"] for r in ledger.Ledger("openaire", "fp1").records()) == ["a", "b", "c"]


# --- the DOAJ notice no longer shouts -------------------------------------------------------------------------------------------
def test_empty_doaj_batches_are_silent_in_long_runs(work, capsys):
    from lit_search.sources import doaj

    conftest.use_test_blocks(None, min_blocks=99)

    def fake(self, method, url, ok=(200,), **kw):
        r = mock.Mock()
        r.json.return_value = {"total": 0, "results": []}
        return r

    with mock.patch.object(Client, "request", fake):
        with quiet():
            doaj.search_doaj()
    assert "0 hits" not in capsys.readouterr().out
    with mock.patch.object(Client, "request", fake):
        doaj.search_doaj()  # a single search still says it, for a person who runs one query
    assert "0 hits" in capsys.readouterr().out


# --- a minimal run: all blocks required (6/6), one combination, nothing split that need not be ---------------------------------
def test_six_of_six_is_one_combination_and_unlimited_sources_get_a_single_request(work):
    six = {n: [Term(n, "seed", 1, n)] + [Term(f"{n}_s{i}", "syn", 0.5, n) for i in range(5)]
           for n in ("online", "couple", "intervention", "health", "outcome", "satisfaction")}
    conftest.use_test_blocks(six, min_blocks=6)
    assert len(query.threshold_combos()) == 1
    seen = []

    def fn():
        seen.append(len(query.get_blocks()))
        return [{"source_id": "s:1", "title": "t"}], {"hits": 1}

    recs, meta = run_combos("pubmed", fn)  # no limit known: ONE request with all six blocks
    assert seen == [6] and len(recs) == 1
    seen.clear()
    config.QUERY_BUDGET["openaire"] = 3  # a told limit: batches, with anchors because six ANDs need 5 operators
    run_combos("openaire", fn)
    assert len(seen) > 1 and set(seen) == {3}


from lit_search.http import Client  # noqa: E402  (used by the DOAJ test above)
