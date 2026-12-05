"""Dedupe, notices, run manifests, PRISMA counts. (v3: there is no language filter any more.)"""

import csv
import json

import pytest

from lit_search import config, runs
from lit_search.commands import merge as merge_cmd
from lit_search.commands import screen_export
from lit_search.io import write_csv
from lit_search.merge import is_notice, merge
from lit_search.records import FIELDS, blank, clean_doi, clean_pmcid, clean_pmid

T = "Effects of an online couple intervention on blood pressure in adults"


def R(**k):
    return blank(**k)


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "SEARCH_DIR", tmp_path / "01_search")
    monkeypatch.setattr(config, "SCREEN_DIR", tmp_path / "02_screen")
    (tmp_path / "01_search").mkdir()
    return tmp_path


def put_raw(source, rows, kind="api", run=None):
    run = run or runs.get_run(create=True)
    write_csv(run.path / f"raw_{source}.csv", rows, FIELDS)
    run.add_file(source, f"raw_{source}.csv", kind=kind, records=len(rows))
    return run


# --- identifier normalisation -----------------------------------------------------------------
@pytest.mark.parametrize(
    "raw,want",
    [
        ("10.1/ABC", "10.1/abc"),
        ("https://doi.org/10.1/abc.", "10.1/abc"),
        ("doi.org/10.1/abc", "10.1/abc"),
        ("DOI: 10.1/abc ", "10.1/abc"),
        ("http://dx.doi.org/10.1002/(SICI)1097-4679(199805)54:3<345::AID>2.0.CO;2-Y", "10.1002/(sici)1097-4679(199805)54:3<345::aid>2.0.co;2-y"),
        ("not a doi", ""),
        (None, ""),
    ],
)
def test_clean_doi(raw, want):
    assert clean_doi(raw) == want


def test_clean_pmid_pmcid():
    assert clean_pmid(" PMID: 0123 ") == "123" and clean_pmid(None) == ""
    assert clean_pmcid("pmc123 ") == "PMC123" and clean_pmcid("123") == "PMC123"


# --- dedupe: every case that failed in v1 ------------------------------------------------------
def test_dedupe_bare_doi_pmid_types_pmcid_case():
    a = [R(source="pubmed", pmid=123, doi="10.1/ABC", pmcid="PMC9", title="x" * 40, year=2020)]
    b = [R(source="scopus", pmid="123", doi="doi.org/10.1/abc", pmcid="pmc9 ", title="y", year="2020")]
    assert len(merge({"pubmed": a, "scopus": b})) == 1
    c = [R(source="epmc", pmcid="pmc9", title="z")]
    assert len(merge({"pubmed": a, "epmc": c})) == 1


def test_dedupe_title_variants_join_but_year_and_protocol_guard():
    a = [R(source="pubmed", year="2020", title="Online couple intervention: a randomized controlled trial of blood pressure")]
    b = [R(source="psycinfo", year="2020", title="Online Couple Intervention - A Randomised Controlled Trial of Blood Pressure.")]
    assert len(merge({"pubmed": a, "psycinfo": b})) == 1
    far = [R(source="psycinfo", year="2024", title=b[0]["title"])]
    assert len(merge({"pubmed": a, "psycinfo": far})) == 2  # same title, years too far apart
    res = [R(source="pubmed", year="2022", title="Online couple therapy for depression: a randomised trial")]
    prot = [R(source="psycinfo", year="2022", title="Online couple therapy for depression: a randomised trial protocol")]
    assert len(merge({"pubmed": res, "psycinfo": prot})) == 2  # protocol != results


def test_dedupe_conflicting_ids_do_not_chain_two_papers():
    a = [R(source="pubmed", pmid="1", doi="10.1/a", title="Smartphone app for diabetic couples: glucose outcomes after 12 months")]
    b = [R(source="epmc", pmid="1", doi="10.1/b", title="Mindfulness training in nurses and burnout: a cluster randomised trial")]
    stats = {}
    assert len(merge({"pubmed": a, "epmc": b}, stats)) == 2
    assert stats["refused_joins"] == 1


def test_dedupe_preprint_and_journal_with_different_dois_link():
    pre = [R(source="osf", doi="10.31234/osf.io/abc", year="2021", title=T)]
    pub = [R(source="pubmed", pmid="5", doi="10.1/journal", year="2022", title=T)]
    out = merge({"pubmed": pub, "osf": pre})
    assert len(out) == 1 and "preprint_linked" in out[0]["flags"]


def test_merged_flags_year_and_retracted():
    out = merge({"pubmed": [R(source="pubmed", pmid="1", year="1850", title="RETRACTED: " + T), R(source="pubmed", pmid="2", title="other " * 6)]})
    by = {r["pmid"]: r for r in out}
    assert "year_suspect" in by["1"]["flags"] and "retracted" in by["1"]["flags"]
    assert "no_year" in by["2"]["flags"]


@pytest.mark.parametrize(
    "title,pt,notice",
    [
        ("Correction to: Online couples therapy trial", "", True),
        ("Erratum: something", "", True),
        ("Publisher Correction: a thing", "", True),
        ("Retraction Note: a thing", "", True),
        ("Online couples therapy trial", "Published Erratum", True),
        ("Corrections officers and online training", "", False),
        ("Correctional programs for couples", "", False),
        ("Online couples therapy trial", "Randomized Controlled Trial", False),
    ],
)
def test_is_notice(title, pt, notice):
    assert is_notice({"title": title, "pub_types": pt}) is notice


# --- language -----------------------------------------------------------------------------------


# --- runs / manifest ------------------------------------------------------------------------------
def test_merge_reads_only_manifest_files(work):
    run = put_raw("pubmed", [R(source="pubmed", pmid="1", title=T, language="eng")])
    write_csv(run.path / "raw_stale.csv", [R(source="stale", title="old query result " * 3)], FIELDS)  # not in manifest
    merge_cmd.run()
    with open(run.path / "merged_deduped.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert [r["pmid"] for r in rows] == ["1"]


def test_new_run_carries_manual_sources_only(work):
    r1 = put_raw("pubmed", [R(source="pubmed", pmid="1", title=T)])
    put_raw("psycinfo", [R(source="psycinfo", title="manual " * 8)], kind="manual", run=r1)
    r2 = runs.new_run(name="2099-01-01")
    assert set(r2.manifest["files"]) == {"psycinfo"}
    assert r2.files()["psycinfo"] == (r1.path / "raw_psycinfo.csv").resolve()


def test_missing_manifest_file_is_an_error(work):
    run = put_raw("pubmed", [R(source="pubmed", pmid="1", title=T)])
    (run.path / "raw_pubmed.csv").unlink()
    with pytest.raises(SystemExit, match="missing"):
        merge_cmd.run()


def test_archive_legacy_moves_never_deletes(work):
    (config.SEARCH_DIR / "raw_pubmed.csv").write_text("x")
    (config.SEARCH_DIR / "merged_deduped.csv").write_text("y")
    moved = runs.archive_legacy()
    assert sorted(moved) == ["merged_deduped.csv", "raw_pubmed.csv"]
    assert (config.SEARCH_DIR / "archive_2026-10" / "raw_pubmed.csv").read_text() == "x"
    assert not (config.SEARCH_DIR / "raw_pubmed.csv").exists()


# --- merge outputs + PRISMA identity (T14) ----------------------------------------------------------


# --- v3: no language filter; the output table is deduplicated and says so ----------------------------------------
def test_language_is_passed_through_and_never_filters(work):
    rows = [
        R(source="pubmed", source_id="p1", pmid="1", title=T, year="2020", language="eng"),
        R(source="pubmed", source_id="p2", pmid="2", title="Paartherapie über das Internet im Alltag", year="2019", language="ger"),
        R(source="pubmed", source_id="p4", pmid="4", title="A paper without any language field at all", year="2018"),
    ]
    run = put_raw("pubmed", rows)
    stats = merge_cmd.run()
    assert stats["screened"] == 3  # the German record stays: another script filters languages
    with open(run.path / "merged_deduped.csv", newline="", encoding="utf-8") as f:
        out = {r["pmid"]: r for r in csv.DictReader(f)}
    assert out["2"]["language"] == "ger" and out["1"]["language"] == "eng" and out["4"]["language"] == ""
    assert not (run.path / "excluded_language.csv").exists()
    assert "flags" in out["2"] and "lang" not in out["2"]["flags"]


def test_merge_moves_only_notices_out_and_screen_export_adds_up(work):
    rows = [
        R(source="pubmed", source_id="p1", pmid="1", title=T, year="2020"),
        R(source="pubmed", source_id="p3", pmid="3", title="Correction to: " + T, year="2021"),
        R(source="pubmed", source_id="p4", pmid="4", title="A paper without any language field at all", year="2018"),
    ]
    dup = [R(source="epmc", source_id="e1", pmid="1", title=T, year="2020")]
    run = put_raw("pubmed", rows)
    put_raw("epmc", dup, run=run)
    stats = merge_cmd.run()
    assert stats["records_before_dedup"] == 4 and stats["duplicates_removed"] == 1
    assert stats["excluded_notices"] == 1 and stats["screened"] == 2
    p = screen_export.run()
    assert p["identified_total"] - p["duplicates_removed"] - p["excluded_notices"] == p["screened"] == 2
    assert "excluded_language" not in p
    assert (config.SCREEN_DIR / "screening.csv").is_file()
    assert json.loads((config.SCREEN_DIR / "prisma_counts.json").read_text())["screened"] == 2


def test_output_is_deduplicated_checked_and_has_a_stable_latest_copy(work):
    a = [R(source="pubmed", source_id="p1", pmid="1", doi="10.1/ABC", title=T, year="2020"),
         R(source="pubmed", source_id="p2", pmid="2", doi="https://doi.org/10.2/x", title="Another paper entirely, with a long title", year="2019")]
    b = [R(source="scopus", source_id="s1", pmid="", doi="doi.org/10.1/abc", title=T + ".", year="2020"),
         R(source="scopus", source_id="s2", doi="10.2/X", title="Another paper entirely, with a long title", year="2019")]
    run = put_raw("pubmed", a)
    put_raw("scopus", b, run=run)
    stats = merge_cmd.run()
    assert stats["records_after_dedup"] == 2 and stats["residual_duplicate_keys"] == []
    latest = config.SEARCH_DIR / merge_cmd.LATEST
    assert latest.is_file() and latest.read_bytes() == (run.path / "merged_deduped.csv").read_bytes()
    with open(latest, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    dois = [r["doi"] for r in rows]
    assert len(dois) == len(set(dois)) == 2


def test_residual_duplicate_check_catches_a_shared_identifier():
    rows = [{"doi": "10.1/a", "pmid": "", "pmcid": "", "trial_id": ""}, {"doi": "10.1/a", "pmid": "", "pmcid": "", "trial_id": ""}]
    assert merge_cmd.residual_duplicates(rows) == ["doi=10.1/a"]
    assert merge_cmd.residual_duplicates(rows[:1]) == []
