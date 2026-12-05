"""Trial registers: ClinicalTrials.gov (API) and WHO ICTRP (export import). Added 2026-11-10."""

import json
from unittest import mock

import pytest

from lit_search import config, importers, query
from lit_search.http import Client
from lit_search.merge import merge
from lit_search.records import blank, clean_trial_id
from lit_search.sources.ctgov import parse_ctgov, search_ctgov


def study(nct="NCT01234567", **over):
    s = {
        "protocolSection": {
            "identificationModule": {"nctId": nct, "briefTitle": "Online couples program for hypertension", "officialTitle": "A randomized trial of an online program for couples with hypertension"},
            "statusModule": {"overallStatus": "COMPLETED", "startDateStruct": {"date": "2019-03"}, "studyFirstPostDateStruct": {"date": "2019-01-05"}},
            "descriptionModule": {"briefSummary": "We test a web-based program for <b>couples</b>."},
            "conditionsModule": {"conditions": ["Hypertension"], "keywords": ["couples", "web-based"]},
            "designModule": {"studyType": "INTERVENTIONAL"},
            "sponsorCollaboratorsModule": {"leadSponsor": {"name": "University X"}},
            "armsInterventionsModule": {"interventions": [{"name": "Online couple program", "type": "BEHAVIORAL"}]},
            "referencesModule": {"references": [{"pmid": "111", "type": "RESULT"}, {"pmid": "222", "type": "BACKGROUND"}, {"citation": "no pmid"}]},
        }
    }
    s["protocolSection"].update(over)
    return s


def test_clean_trial_id():
    assert clean_trial_id("nct 01234567") == "NCT01234567"
    assert clean_trial_id("  isrctn12345678 ") == "ISRCTN12345678"
    assert clean_trial_id("DRKS00012345.") == "DRKS00012345" and clean_trial_id(None) == ""


def test_parse_ctgov_record_shape():
    r = parse_ctgov(study())
    assert r["source"] == "ctgov" and r["source_id"] == "ctgov:NCT01234567" and r["trial_id"] == "NCT01234567"
    assert r["title"] == "Online couples program for hypertension" and r["year"] == "2019"
    assert "Official title: A randomized trial" in r["abstract"] and "web-based program for couples" in r["abstract"]
    assert "Interventions: Online couple program (BEHAVIORAL)" in r["abstract"]
    assert "Clinical trial registration" in r["pub_types"] and r["authors"] == "University X"
    assert r["mesh"] == "Hypertension; couples; web-based" and r["language"] == ""  # v3: no language assumptions
    assert "registry_record" in r["flags"] and "linked_pmids=111,222" in r["flags"]
    assert r["pmid"] == "" and r["doi"] == ""  # linked papers must never become this record's pmid


def test_search_ctgov_pages_with_token_and_keeps_other_params():
    pages = [
        {"totalCount": 3, "studies": [study("NCT00000001"), study("NCT00000002")], "nextPageToken": "TOK2"},
        {"studies": [study("NCT00000003")]},
    ]
    calls = []

    def fake(self, method, url, ok=(200,), **kw):
        calls.append(dict(kw["params"]))
        r = mock.Mock()
        r.json.return_value = pages[len(calls) - 1]
        return r

    with mock.patch.object(Client, "request", fake):
        recs, meta = search_ctgov()
    assert [r["trial_id"] for r in recs] == ["NCT00000001", "NCT00000002", "NCT00000003"]
    assert meta["hits"] == 3 == meta["retrieved"] and meta["requests"] == 2
    assert calls[0]["countTotal"] == "true" and "pageToken" not in calls[0]
    assert calls[1]["pageToken"] == "TOK2" and "countTotal" not in calls[1]
    assert calls[1]["query.term"] == calls[0]["query.term"] and calls[1]["pageSize"] == calls[0]["pageSize"]
    assert '"couple"' in calls[0]["query.term"] and "*" not in calls[0]["query.term"]


def test_search_ctgov_error_midway_returns_partial_and_says_so():
    state = {"n": 0}

    def fake(self, method, url, ok=(200,), **kw):
        state["n"] += 1
        if state["n"] == 2:
            raise RuntimeError("ctgov: HTTP 500")
        r = mock.Mock()
        r.json.return_value = {"totalCount": 9, "studies": [study()], "nextPageToken": "T"}
        return r

    with mock.patch.object(Client, "request", fake):
        recs, meta = search_ctgov()
    assert len(recs) == 1 and "HTTP 500" in meta["incomplete"] and meta["hits"] == 9


# --- dedupe with registry records ---------------------------------------------------------------------------
def test_same_trial_from_ctgov_and_ictrp_merges_on_trial_id_even_with_different_titles():
    a = [parse_ctgov(study())]
    b = [blank(source="ictrp", source_id="ictrp:NCT01234567", trial_id="nct01234567", title="Totally different public title", year="2019")]
    out = merge({"ctgov": a, "ictrp": b})
    assert len(out) == 1 and out[0]["sources"] == "ctgov; ictrp"


def test_one_trial_with_two_linked_papers_does_not_chain_them():
    papers = [
        blank(source="pubmed", pmid="111", title="Results paper of the online couples program in hypertension, 12 month follow-up", year="2021"),
        blank(source="pubmed", pmid="222", title="Background paper: rationale for couple-based hypertension management online", year="2018"),
    ]
    out = merge({"pubmed": papers, "ctgov": [parse_ctgov(study())]})
    assert len(out) == 3  # trial + two separate papers


def test_different_trials_with_identical_titles_stay_apart_and_trial_can_join_its_paper_by_title():
    t = "Online couples program for hypertension in adults: a randomized controlled trial"
    a = blank(source="ctgov", trial_id="NCT00000001", title=t, year="2019")
    b = blank(source="ictrp", trial_id="DRKS00000002", title=t, year="2019")
    assert len(merge({"ctgov": [a], "ictrp": [b]})) == 2
    paper = blank(source="pubmed", pmid="5", title=t, year="2020")
    out = merge({"pubmed": [paper], "ctgov": [a]})
    assert len(out) == 1 and out[0]["trial_id"] == "NCT00000001" and out[0]["pmid"] == "5"


# --- ICTRP import ---------------------------------------------------------------------------------------------
NESTED = """<?xml version='1.0' encoding='UTF-8' ?><Trials_downloaded_from_ICTRP>
<Trial><main><trial_id>NCT01234567</trial_id><public_title>Online couples program</public_title>
<scientific_title>Online couples program for hypertension</scientific_title><date_registration3>20/03/2019</date_registration3>
<primary_sponsor>Uni X</primary_sponsor><web_address>https://x.example/1</web_address></main>
<intervention>Web-based couple skills</intervention><health_condition>Hypertension</health_condition></Trial>
<Trial><main><trial_id>DRKS00012345</trial_id><public_title>Paartprogramm online</public_title></main></Trial>
</Trials_downloaded_from_ICTRP>"""
FLAT = "<Trials><Trial><TrialID>ISRCTN12345678</TrialID><Public_title>Flat layout trial</Public_title><Date_registration>2018-05-01</Date_registration></Trial></Trials>"
CSV = "TrialID,Last Refreshed on,Public title,Scientific title,Primary sponsor,Date registration,Source Register,web address\nNCT07654321,2024-01-01,Csv trial,Csv scientific,Sponsor Y,2022-02-02,ClinicalTrials.gov,https://c.example\n"


def _write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return str(p)


def test_ictrp_nested_flat_and_csv_layouts(tmp_path):
    nested = importers.parse_export(_write(tmp_path, "n.xml", NESTED), "ictrp")
    assert [r["trial_id"] for r in nested] == ["NCT01234567", "DRKS00012345"]
    r = nested[0]
    assert r["title"] == "Online couples program" and r["year"] == "2019" and r["oa_pdf_url"] == "https://x.example/1"
    assert "Scientific title: Online couples program for hypertension" in r["abstract"] and "Intervention: Web-based couple skills" in r["abstract"]
    assert "registry_record" in r["flags"] and "Clinical trial registration" in r["pub_types"]
    flat = importers.parse_export(_write(tmp_path, "f.xml", FLAT), "ictrp")
    assert flat[0]["trial_id"] == "ISRCTN12345678" and flat[0]["year"] == "2018"
    csv_rows = importers.parse_export(_write(tmp_path, "c.csv", CSV), "ictrp")
    assert csv_rows[0]["trial_id"] == "NCT07654321" and csv_rows[0]["journal"] == "ClinicalTrials.gov" and csv_rows[0]["year"] == "2022"


def test_ictrp_unrecognised_file_is_an_error_not_silence(tmp_path):
    with pytest.raises(ValueError, match="no trial records"):
        importers.parse_export(_write(tmp_path, "x.xml", "<root><other>nothing</other></root>"), "ictrp")


# --- wiring ----------------------------------------------------------------------------------------------------------
def test_register_sources_wired_everywhere():
    assert "ctgov" in config.DEFAULT_SOURCES and config.DEFAULT_SOURCES[-1] == "openalex"
    assert "ctgov" in config.ALL_SOURCES and "ictrp" in config.MANUAL_SOURCES
    from lit_search.sources import ADAPTERS

    assert set(ADAPTERS) == set(config.ALL_SOURCES)
    assert config.PRIORITY.index("ctgov") > config.PRIORITY.index("openalex") - 1 and "ictrp" in config.PRIORITY
    assert "ctgov" in query.operator_report()
