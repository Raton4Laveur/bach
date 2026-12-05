"""Harsh tests — every changed function verified before deployment."""
import pytest
from lit_search.query import q_pubmed, q_epmc, q_openalex, q_scopus, q_wos, q_ovid, manual_queries
from lit_search.sources.openalex import parse_openalex, abstract_from_inverted, search_openalex
from lit_search.records import blank, FIELDS

def test_q_epmc_no_mesh_filter():
    q = q_epmc()
    assert "MESH:" not in q
    assert "PUB_TYPE:" not in q
    assert "TITLE_ABS:online*" in q

def test_q_pubmed_unquoted_wildcards():
    q = q_pubmed()
    assert 'couple*[tiab]' in q
    assert '"web-based"[tiab]' in q  # synonyms are quoted phrases, seeds get the wildcard
    assert 'online*[tiab]' in q

def test_q_openalex_spells_words_out():
    s = q_openalex()
    assert '"online"' in s and '"couples"' in s and "*" not in s

def test_parse_openalex_shape():
    w = {"ids":{"pmid":"123","pmcid":"PMC456"},"title":"T","publication_year":2020,"authorString":"A","abstract":"AB","doi":"10.1/x","journalInfo":{"journal":{"title":"J"}},"pubTypeList":{"pubType":["a"]},"meshHeadingList":{"meshHeading":[{"descriptorName":"X"}]}}
    r = parse_openalex(w)
    assert r["source"] == "openalex"
    assert r["year"] == 2020

def test_abstract_inverted():
    inv = {"hello":[0],"world":[1]}
    assert abstract_from_inverted(inv) == "hello world"

def test_manual_queries_balanced():
    for fname, label, text in manual_queries():
        assert text.count("(") == text.count(")"), fname
        # ICTRP uses explicit words (portal wildcard support unclear), all others use wildcards
        assert ('"couples"' in text) if fname == "ictrp.txt" else ("couple*" in text)
        assert "english" not in text.lower()  # v3: no language limit anywhere

