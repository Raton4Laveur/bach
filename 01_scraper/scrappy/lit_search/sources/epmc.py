from lit_search import config
from lit_search.http import Client, log
from lit_search.query import get_blocks, q_epmc
from lit_search.queryplan import local_filter, negotiate, plan_meta
from lit_search.records import blank, clean_doi, strip_tags

URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


def search_epmc():
    c = Client("epmc", 4.0)
    base = {"format": "json", "resultType": "core", "pageSize": 500}

    def probe(q):
        return c.request("GET", URL, params={**base, "query": q, "cursorMark": "*"}, attempts=2).json()

    blocks = get_blocks()
    neg = negotiate("epmc", blocks, q_epmc, probe, wildcard=True, budget0=config.QUERY_BUDGET.get("epmc"))
    params = {**base, "query": neg.query, "cursorMark": "*"}
    records, hits, j = [], 0, neg.first
    while True:
        if j is None:
            j = c.request("GET", URL, params=params).json()
        hits = j.get("hitCount", 0)
        results = j.get("resultList", {}).get("result", [])
        for r in results:
            mesh = r.get("meshHeadingList", {}).get("meshHeading", [])
            src, rid = r.get("source", ""), r.get("id", "")
            records.append(
                blank(
                    source="epmc",
                    source_id=f"epmc:{src}:{rid}",
                    pmid=r.get("pmid"),
                    pmcid=r.get("pmcid"),
                    doi=clean_doi(r.get("doi")),
                    title=strip_tags(r.get("title")),
                    abstract=strip_tags(r.get("abstractText")),
                    journal=r.get("journalInfo", {}).get("journal", {}).get("title", ""),
                    year=r.get("pubYear"),
                    authors=r.get("authorString", "").rstrip("."),
                    pub_types="; ".join(r.get("pubTypeList", {}).get("pubType", [])),
                    mesh="; ".join(m.get("descriptorName", "") for m in mesh),
                    language=r.get("language"),  # passed through as data, never used to filter
                )
            )
        log("epmc", f"{len(records)}/{hits}")
        nxt = j.get("nextCursorMark")
        if not results or not nxt or nxt == params["cursorMark"]:
            break
        params["cursorMark"] = nxt
        j = None
    if hits == 0:
        log("epmc", "0 hits: Europe PMC returns HTTP 200 even for malformed queries, check syntax")
    records, removed = local_filter(records, blocks, neg.plan.dropped, "epmc")
    return records, {**plan_meta(neg, removed), "hits": hits, "retrieved": len(records) + removed}
