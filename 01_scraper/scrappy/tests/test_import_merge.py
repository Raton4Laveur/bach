"""Offline tests for the export-import / merge / queries commands (no network)."""

import csv
import json

import pytest

from lit_search import config, runs
from lit_search.commands import importer, queries, search
from lit_search.commands import merge as merge_cmd
from lit_search.importers import parse_export
from lit_search.io import write_csv
from lit_search.records import FIELDS, blank

TITLE = "Effects of an online couple intervention on blood pressure in adults"

RIS = """
TY  - JOUR
AN  - 2023-12345-001
TI  - {title}
AU  - Smith, J.
AU  - Doe, A.
PY  - 2023///
JF  - Journal of Couple Health
DO  - 10.1234/jch.2023.1
AB  - Background: a long abstract that continues
  on a second line.
KW  - Couples Therapy
ER  -

TY  - JOUR
AN  - 2020-55555-002
TI  - A second psychology paper about dyadic coping in cancer patients online
PY  - 2020
JF  - Psycho-Oncology
UR  - https://doi.org/10.5555/PO.2020.7.
AB  - Short abstract.
ER  -
""".format(title=TITLE)

SCOPUS = (
    "Authors,Title,Year,Source title,DOI,Abstract,Author Keywords,Index Keywords,"
    "Document Type,PubMed ID,EID\n"
    f'"Smith J.; Doe A.",{TITLE},2023,Journal of Couple Health,10.1234/JCH.2023.1,'
    '"A long abstract.",couples,bp,Article,111,2-s2.0-1\n'
    "Lee P.,A scopus-only paper on smartphone interventions for partners with diabetes,2022,"
    "Diabetes Care,10.9999/dc.2022.3,[No abstract available],,,Article,,2-s2.0-2\n"
)

WOS = (
    "PT\tAU\tTI\tSO\tDE\tAB\tPY\tDI\tDT\tUT\tPM\n"
    f"J\tSmith, J\t{TITLE}\tJ COUPLE HEALTH\tcouples\tAbstract from wos\t2023\t10.1234/jch.2023.1"
    "\tArticle\tWOS:000111\t111\n"
    "J\tNguyen, T\tA WoS-only paper about telehealth for married couples after stroke\tStroke\t"
    "telehealth\tWoS abstract text\t2021\t10.7777/stroke.2021.9\tArticle\tWOS:000222\t\n"
)


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(config, "SEARCH_DIR", tmp_path / "01_search")
    (tmp_path / "01_search").mkdir()
    (tmp_path / "exports").mkdir()
    (tmp_path / "exports" / "psycinfo.ris").write_text(RIS, encoding="utf-8")
    (tmp_path / "exports" / "scopus.csv").write_text(SCOPUS, encoding="utf-8")
    (tmp_path / "exports" / "wos.txt").write_text(WOS, encoding="utf-8")
    return tmp_path


def _pubmed_row():
    return blank(
        source="pubmed", source_id="pubmed:111", pmid="111", doi="10.1234/jch.2023.1",
        title=TITLE, abstract="PubMed abstract", year="2023",
    )


def _put_raw(source, rows, kind="api"):
    """Register a raw file in the current run (the manifest is what merge reads)."""
    run = runs.get_run(create=True)
    write_csv(run.path / f"raw_{source}.csv", rows, FIELDS)
    run.add_file(source, f"raw_{source}.csv", kind=kind, records=len(rows))


def _run_path():
    return runs.latest_run().path


def _merged(workdir):
    with open(_run_path() / "merged_deduped.csv", newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_parsers_extract_the_fields_we_need(workdir):
    ris = parse_export(workdir / "exports" / "psycinfo.ris", "psycinfo")
    assert len(ris) == 2
    assert ris[0]["abstract"].endswith("on a second line.")      # continuation line joined
    assert ris[0]["year"] == "2023" and ris[0]["authors"] == "Smith, J.; Doe, A."
    assert ris[1]["doi"] == "10.5555/po.2020.7"                  # DOI recovered from a URL

    sco = parse_export(workdir / "exports" / "scopus.csv", "scopus")
    assert sco[0]["doi"] == "10.1234/jch.2023.1" and sco[0]["pmid"] == "111"
    assert sco[1]["abstract"] == ""                              # "[No abstract available]"

    wos = parse_export(workdir / "exports" / "wos.txt", "wos")
    assert wos[1]["journal"] == "Stroke" and wos[1]["year"] == "2021"


def test_unrecognised_format_is_rejected(workdir):
    bad = workdir / "exports" / "notes.txt"
    bad.write_text("just some notes\nnothing to parse\n", encoding="utf-8")
    with pytest.raises(ValueError):
        parse_export(bad, "scopus")


def test_import_then_merge_deduplicates_across_databases(workdir):
    _put_raw("pubmed", [_pubmed_row()])
    _put_raw("epmc", [blank(source="epmc", source_id="e:1", title="a bad record that must be excluded entirely")])
    importer.run("psycinfo", ["exports/psycinfo.ris"], "ti,ab: (online or ...)")
    importer.run("scopus", ["exports/scopus.csv"], "TITLE-ABS-KEY(...)")
    importer.run("wos", ["exports/*.txt"], "TS=(...)")        # wildcard, relative to project root
    merge_cmd.run(exclude=["epmc"])

    rows = _merged(workdir)
    assert len(rows) == 4                                       # 7 raw records, 4 unique papers
    shared = next(r for r in rows if r["doi"] == "10.1234/jch.2023.1")
    assert shared["sources"] == "pubmed; psycinfo; scopus; wos"
    assert "second line" in shared["abstract"]                  # the longest abstract wins
    assert not any("bad record" in r["title"] for r in rows)

    log = json.loads((_run_path() / "merge_log.json").read_text(encoding="utf-8"))
    assert log["records_before_dedup"] == 7 and log["duplicates_removed"] == 3
    assert log["excluded"] == ["epmc"]
    manual = json.loads((_run_path() / "manual_searches.json").read_text(encoding="utf-8"))
    assert {e["source"] for e in manual} == {"psycinfo", "scopus", "wos"}
    assert next(e for e in manual if e["source"] == "wos")["query"] == "TS=(...)"


def test_reimporting_a_source_replaces_its_file(workdir):
    importer.run("scopus", ["exports/scopus.csv"], "q1")
    importer.run("scopus", ["exports/scopus.csv"], "q2")
    manual = json.loads((_run_path() / "manual_searches.json").read_text(encoding="utf-8"))
    assert [e["query"] for e in manual] == ["q2"]


def test_api_search_keeps_imported_records_in_the_merged_table(workdir, monkeypatch):
    importer.run("scopus", ["exports/scopus.csv"], "q")

    def fake_pubmed():
        return [_pubmed_row()], {"hits": 1, "retrieved": 1}

    monkeypatch.setattr(search, "ADAPTERS", {"pubmed": fake_pubmed})
    search.run(["pubmed"])

    rows = _merged(workdir)
    assert len(rows) == 2                                       # pubmed paper + scopus-only paper
    assert any(r["sources"] == "pubmed; scopus" for r in rows)
    log = json.loads((_run_path() / "search_log.json").read_text(encoding="utf-8"))
    for key in ("records_before_dedup", "records_after_dedup", "duplicates_removed",
                "found_only_by_source", "sources"):
        assert key in log


def test_sources_outside_priority_are_not_dropped(workdir):
    _put_raw("pubmed", [_pubmed_row()])
    _put_raw("dissertations", [blank(source="dissertations", source_id="d:1", title="x" * 40)])
    merge_cmd.run()
    assert len(_merged(workdir)) == 2


def test_queries_are_balanced_and_saved(workdir):
    queries.run()
    saved = {p.name: p.read_text(encoding="utf-8") for p in (config.SEARCH_DIR / "queries").iterdir()}
    manual = {"scopus.txt", "wos.txt", "ovid.txt", "ebsco_psycinfo.txt", "ebsco_cinahl.txt", "embase_com.txt", "ictrp.txt", "central.txt"}
    api = {"pubmed.txt", "epmc.txt", "doaj.txt", "openaire.txt", "openalex.txt", "ctgov.txt"}
    assert set(saved) == manual | api
    assert saved["scopus.txt"].startswith("TITLE-ABS-KEY(") and saved["wos.txt"].startswith("TS=(")
    for name, text in saved.items():
        assert text.count("(") == text.count(")"), name
    for name in manual:
        assert "web-based" in saved[name]
        assert ('"couples"' in saved[name]) if name == "ictrp.txt" else ("couple*" in saved[name])
    assert "english" not in saved["pubmed.txt"].lower()  # v3: no language limit
    assert saved["ovid.txt"].splitlines()[-1] == "4. 1 and 2 and 3"  # three test blocks

