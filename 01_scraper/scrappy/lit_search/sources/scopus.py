"""Scopus Search API (Elsevier). Plan T10.

Credentials come from the environment only: SCOPUS_API_KEY (required), SCOPUS_INSTTOKEN
(optional institutional token, needed when the call does not come from a campus address).
Without a key the adapter raises Skip before any request.

Everything marked UNVERIFIED below comes from memory of the Elsevier developer documentation
(dev.elsevier.com) and has NOT been run against the live API. Check it on the first LIVE run
(`python run.py search --sources scopus`, which must end with hits == retrieved).

  endpoint   GET https://api.elsevier.com/content/search/scopus
  headers    X-ELS-APIKey, X-ELS-Insttoken, Accept: application/json
  params     query, view=COMPLETE (abstract + authors), count (<= 25 in COMPLETE view), cursor
  paging     cursor paging: first cursor "*", then search-results.cursor["@next"]   # UNVERIFIED
             (the alternative is start/count paging, which stops at 5,000 records)
  language   the search response carries no language field, so the query itself filters with
             LANGUAGE(english) and records are marked "en"                          # UNVERIFIED
"""

import os
import re

from lit_search import config
from lit_search.http import Client, Skip, log
from lit_search.query import get_blocks, q_scopus
from lit_search.queryplan import local_filter, negotiate, plan_meta
from lit_search.records import blank, clean_doi


def _first_author_list(e):
    authors = e.get("author")
    if isinstance(authors, list):
        names = [a.get("authname") or "" for a in authors if isinstance(a, dict)]
        return "; ".join(n for n in names if n)
    return e.get("dc:creator") or ""


def parse_scopus(e):
    """One `search-results.entry` object -> record."""
    eid = e.get("eid") or (e.get("dc:identifier") or "").replace("SCOPUS_ID:", "")
    year = re.match(r"\d{4}", e.get("prism:coverDate") or "")
    return blank(
        source="scopus",
        source_id=f"scopus:{eid}",
        pmid=e.get("pubmed-id"),
        doi=clean_doi(e.get("prism:doi")),
        title=e.get("dc:title"),
        abstract=e.get("dc:description"),
        journal=e.get("prism:publicationName"),
        year=year.group(0) if year else "",
        authors=_first_author_list(e),
        pub_types=e.get("subtypeDescription") or e.get("subtype"),
        mesh=e.get("authkeywords") or "",
    )


_VIEW = {"v": "COMPLETE"}  # remembered for the rest of the run once COMPLETE has been refused


def _auth_refused(err):
    m = str(err)
    return "401" in m and ("AUTHORIZATION" in m.upper() or "not auth" in m.lower())


def search_scopus():
    key = (os.environ.get("SCOPUS_API_KEY") or "").strip()
    if not key:
        raise Skip(
            "no SCOPUS_API_KEY (request one at dev.elsevier.com: 'I want an API key', sign in with "
            "your institutional login). Alternative: export from the Scopus web interface and use "
            "`import --source scopus`."
        )
    headers = {"X-ELS-APIKey": key, "Accept": "application/json"}
    inst = (os.environ.get("SCOPUS_INSTTOKEN") or "").strip()
    if inst:
        headers["X-ELS-Insttoken"] = inst
    c = Client("scopus", config.SCOPUS_RATE, headers=headers)

    def base():
        # STANDARD has NO abstracts / author lists. count stays at 25 in both views: v3.3 sent 200 for STANDARD,
        # which Scopus answered with HTTP 400 INVALID_INPUT at every query size (author's log, Nov 2026)
        return {"view": _VIEW["v"], "count": config.SCOPUS_PAGE, "cursor": "*"}

    def probe(q):
        for _ in (1, 2):
            try:
                return c.request("GET", config.SCOPUS_BASE, params={**base(), "query": q}, attempts=2).json()
            except RuntimeError as e:
                if not _auth_refused(e):
                    raise
                if _VIEW["v"] == "COMPLETE":  # COMPLETE needs an entitlement: fall back once, for the whole run
                    log("scopus", "COMPLETE view refused (not authorised); using the STANDARD view: titles and metadata but NO abstracts")
                    _VIEW["v"] = "STANDARD"
                    continue
                # refused in every view: do not try the other batches, they would all fail the same way
                raise Skip(
                    "Scopus refused this key (AUTHORIZATION_ERROR) in every view. The Search API only answers requests from "
                    "the institution's network (connect to the university VPN) or with an institutional token "
                    "(SCOPUS_INSTTOKEN in .env, request it from Elsevier through your library). "
                    "Alternative: export from the Scopus web interface and use `import --source scopus`."
                )

    blocks = get_blocks()
    neg = negotiate("scopus", blocks, q_scopus, probe, wildcard=True, budget0=config.QUERY_BUDGET.get("scopus"))
    query = neg.query
    params = {**base(), "query": query}
    records, hits, pages, first = {}, 0, 0, neg.first
    incomplete = ""
    try:
        while True:
            body = first if first is not None else c.request("GET", config.SCOPUS_BASE, params=params).json()
            first = None
            j = body.get("search-results", {})
            hits = int(j.get("opensearch:totalResults") or 0)
            entries = [e for e in j.get("entry") or [] if "error" not in e]  # "Result set was empty"
            for e in entries:
                r = parse_scopus(e)
                records[r["source_id"]] = r
            pages += 1
            if pages % 20 == 0:
                log("scopus", f"{len(records)}/{hits}")
            nxt = (j.get("cursor") or {}).get("@next")
            if not entries or not nxt or nxt == params["cursor"] or len(records) >= hits:
                break
            params["cursor"] = nxt
    except Exception as e:
        incomplete = str(e)[:200]
        log("scopus", f"WARNING: stopped early, results incomplete: {incomplete}")
    log("scopus", f"{len(records)}/{hits}")
    kept, removed = local_filter(list(records.values()), blocks, neg.plan.dropped, "scopus")
    records = {r["source_id"]: r for r in kept}
    meta = {
        **plan_meta(neg, removed),
        "paging": "cursor (UNVERIFIED)",
        "view": _VIEW["v"],
        "hits": hits,
        "retrieved": len(records) + removed,
        "requests": pages,
        "auth": "api key + institutional token" if inst else "api key",
    }
    if incomplete:
        meta["incomplete"] = incomplete
    return list(records.values()), meta
