"""OSF Preprints (PsyArXiv by default): provider harvest + local title/abstract filtering.

Why not a server-side keyword search? The OSF v2 preprints endpoint documents filters for
provider, publication status and dates only; there is no dependable free-text filter. So this
adapter downloads the (published) preprint list of each provider in config.OSF_PROVIDERS and
applies the SAME concept blocks locally (queryplan.block_matcher). That is fully
reproducible: the run log records how many preprints were screened and how many matched.

Limits: unauthenticated OSF access is ~100 requests/hour, authenticated 10,000/day. A whole
provider is hundreds of requests, so a free personal access token is needed for a full run:

  OSF_TOKEN   https://osf.io/settings/tokens  (read scope is enough)

Without a token the adapter SKIPS up front if the harvest would not fit, instead of returning a
silently partial list. Authors are not part of the preprint listing (OSF serves them from a
separate endpoint), so the `authors` column is empty for OSF records.
"""

import math
import os

from lit_search import config
from lit_search.http import Client, Skip, log
from lit_search.query import all_blocks, min_blocks, satisfies_threshold
from lit_search.queryplan import block_matcher
from lit_search.records import blank, clean_doi, strip_tags

PAGE = 100


def parse_osf(item, provider):
    a = item.get("attributes") or {}
    links = item.get("links") or {}
    when = a.get("date_published") or a.get("original_publication_date") or a.get("date_created")
    return blank(
        source="osf",
        source_id=f"osf:{provider}:{item.get('id', '')}",
        # attributes.doi = DOI of the published article (if any): lets the merge step collapse
        # preprint and journal version. Otherwise fall back to the preprint's own DOI.
        doi=clean_doi(a.get("doi")) or clean_doi(links.get("preprint_doi")),
        title=strip_tags(a.get("title")),
        abstract=strip_tags(a.get("description")),
        journal=f"{provider} (preprint)",
        year=(when or "")[:4],
        pub_types="preprint",
    )


def search_osf():
    token = (os.environ.get("OSF_TOKEN") or "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    c = Client("osf", config.OSF_RATE, headers=headers)
    url = f"{config.OSF_BASE}/preprints/"
    blocks = all_blocks()
    matchers = {b: block_matcher(ts) for b, ts in blocks.items()}

    def match(text):  # "at least k of the blocks" (and every required block), one local pass
        return satisfies_threshold({b for b, m in matchers.items() if m(text)})


    # 1) first page of every provider: gives the sizes, so the budget check happens up front
    firsts, planned = {}, 0
    for prov in config.OSF_PROVIDERS:
        j = c.request(
            "GET",
            url,
            params={"filter[provider]": prov, "filter[is_published]": "true", "page[size]": PAGE},
        ).json()
        n = ((j.get("links") or {}).get("meta") or {}).get("total")
        firsts[prov] = (j, n)
        planned += math.ceil(n / PAGE) if n else 1
        log("osf", f"{prov}: {n if n is not None else '?'} published preprints")
    if not token and planned > config.OSF_ANON_BUDGET:
        raise Skip(
            f"harvesting {', '.join(config.OSF_PROVIDERS)} needs ~{planned} requests, but "
            "unauthenticated OSF access allows ~100/hour. Create a free personal access token "
            "(https://osf.io/settings/tokens) and set OSF_TOKEN in .env. Nothing was downloaded."
        )

    # 2) page through each provider, keep only records matching all concept blocks
    records, seen, incomplete = {}, 0, ""
    try:
        for prov, (j, n) in firsts.items():
            page_no = 1
            while True:
                for item in j.get("data") or []:
                    seen += 1
                    r = parse_osf(item, prov)
                    if match(f"{r['title']} {r['abstract']}"):
                        records[r["source_id"]] = r
                nxt = (j.get("links") or {}).get("next")
                if not nxt or not j.get("data"):
                    break
                j = c.request("GET", nxt).json()
                page_no += 1
                if page_no % 25 == 0:
                    log("osf", f"{prov}: {seen} screened, {len(records)} matching")
    except Exception as e:
        incomplete = str(e)[:200]
        log("osf", f"WARNING: stopped early, results incomplete: {incomplete}")

    log("osf", f"{seen} preprints screened, {len(records)} match the search blocks")
    meta = {
        "query": f"local filter on title/abstract: at least {min_blocks()} of the blocks ({', '.join(blocks)})",
        "mode": "provider harvest + local filter",
        "providers": list(config.OSF_PROVIDERS),
        "auth": "token" if token else "anonymous",
        "screened": seen,
        "hits": len(records),
        "retrieved": len(records),
    }
    if incomplete:
        meta["incomplete"] = incomplete
    return list(records.values()), meta
