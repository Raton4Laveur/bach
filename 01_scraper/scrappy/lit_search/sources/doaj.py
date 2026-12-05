"""DOAJ (Directory of Open Access Journals): article search. Free, no key.

Quirks this adapter handles:
  * The Lucene query goes in the URL PATH, not in the query string. Spaces must be %20 ('+' is
    a literal plus there and silently matches nothing), so the query is percent-encoded here.
  * pageSize is capped at 100 and Elasticsearch will not page past ~10,000 results for one query.
    If a query has more hits than that, it is re-run in publication-year slices.
  * A long path can be refused (HTTP 400/403/414). The adapter then retries with fewer blocks
    (queryplan.negotiate) and records what was sent in the run log.
"""

import datetime
from urllib.parse import quote

from lit_search import config
from lit_search.http import Client, log
from lit_search.query import get_blocks, q_doaj
from lit_search.queryplan import local_filter, negotiate, plan_meta
from lit_search.records import blank, clean_doi, strip_tags

PAGE = 100
WINDOW = 9900  # stay safely below the 10,000-result paging limit


def parse_doaj(item):
    b = item.get("bibjson") or {}
    ids = {i.get("type"): i.get("id") for i in b.get("identifier") or [] if i.get("type")}
    link = next(
        (
            l.get("url")
            for l in b.get("link") or []
            if "fulltext" in (l.get("type") or "") and l.get("url")
        ),
        "",
    )
    return blank(
        source="doaj",
        source_id=f"doaj:{item.get('id', '')}",
        doi=clean_doi(ids.get("doi")),
        title=strip_tags(b.get("title")),
        abstract=strip_tags(b.get("abstract")),
        journal=(b.get("journal") or {}).get("title", ""),
        year=b.get("year"),
        authors="; ".join(a["name"] for a in b.get("author") or [] if a.get("name")),
        pub_types="journal article",
        oa_pdf_url=link,
        language=_language(b),
    )


def _language(b):
    """DOAJ only knows the JOURNAL's languages (bibjson.journal.language, e.g. ["EN"]). A journal
    with exactly one language gives that language; several languages stay unknown, because the
    article could be in any of them. UNVERIFIED against current DOAJ docs."""
    langs = (b.get("journal") or {}).get("language") or []
    if isinstance(langs, str):
        langs = [langs]
    langs = [x for x in langs if x]
    return langs[0] if len(langs) == 1 else ""


# DOAJ answers with FEWER records per page than requested (author's log: pageSize=100 returned 50) and v3.3
# stopped after page 1 whenever a page was shorter than asked: every batch lost everything beyond its first 50
# hits. The size the server really uses is learned from the first answer and used consistently from then on.
_EFF = {"size": PAGE}


def _get(c, query, page, size=None):
    # Path segment: encode everything except ':' (Lucene field separator). Spaces become %20.
    url = config.DOAJ_BASE + quote(query, safe=":")
    return c.request("GET", url, params={"page": page, "pageSize": size or _EFF["size"]}).json()


def _collect(c, query, into, first=None):
    """Page through one query (at most WINDOW results) and add the records to `into`.

    Returns the total hit count the API reported for this query.
    """
    page, j, total, fetched = 1, first, 0, 0
    size = _EFF["size"]
    while True:
        if j is None:
            j = _get(c, query, page, size)
        total = j.get("total") or total
        results = j.get("results") or []
        if page == 1 and 0 < len(results) < size and total > len(results):
            # a capped page size: remember it and page again from 1 with it, so the offsets stay consistent
            _EFF["size"] = size = len(results)
            page, j = 1, None
            continue
        for it in results:
            r = parse_doaj(it)
            into[r["source_id"]] = r
        fetched += len(results)
        if not results or fetched >= total or fetched >= WINDOW + size:
            return total
        page, j = page + 1, None
        if page % 10 == 0:
            log("doaj", f"{len(into)} records so far")


def search_doaj():
    c = Client("doaj", config.DOAJ_RATE)

    # The accepted query size is discovered, not assumed (queryplan.negotiate): on a "too complex"
    # answer the operator budget shrinks and the dropped blocks are re-applied locally below.
    blocks = get_blocks()
    neg = negotiate("doaj", blocks, q_doaj, lambda q: _get(c, q, 1), wildcard=False, budget0=config.QUERY_BUDGET.get("doaj"))
    query, first = neg.query, neg.first

    total = first.get("total") or 0
    records, incomplete, sliced = {}, "", False
    try:
        if total <= WINDOW:
            _collect(c, query, records, first)
        else:
            sliced = True
            log("doaj", f"{total} hits exceed the paging window, fetching per publication year")
            this_year = datetime.date.today().year
            for y in range(config.DOAJ_YEAR_FROM, this_year + 2):
                n = _collect(c, f"({query}) AND bibjson.year:{y}", records)
                if n > WINDOW:
                    log("doaj", f"WARNING: {n} hits in {y} exceed the paging window; capped")
    except Exception as e:
        incomplete = str(e)[:200]
        log("doaj", f"WARNING: stopped early, results incomplete: {incomplete}")

    if total == 0:
        log("doaj", "0 hits: check the query syntax (DOAJ returns 200 even for odd queries)")
    log("doaj", f"{len(records)}/{total}")
    # DOAJ searches ALL fields (journal title, subjects, ...): every block is re-checked on title + abstract
    kept, removed = local_filter(list(records.values()), blocks, list(blocks), "doaj")
    meta = {
        **plan_meta(neg, removed),
        "hits": total,
        "retrieved": len(records),
        "sliced_by_year": sliced,
    }
    records = {r["source_id"]: r for r in kept}
    if incomplete:
        meta["incomplete"] = incomplete
    return list(records.values()), meta
