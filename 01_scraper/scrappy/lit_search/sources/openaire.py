"""OpenAIRE Graph API (v3): European research output incl. repositories and grey literature.

Access limits (OpenAIRE terms): unauthenticated 60 requests/hour, authenticated 7,200/hour.
Authentication is optional and read from the environment / .env (never hard-coded):

  OPENAIRE_TOKEN                          personal access token (valid ~1 hour):
                                          https://develop.openaire.eu/personal-token
  OPENAIRE_CLIENT_ID / OPENAIRE_CLIENT_SECRET
                                          registered service (token is fetched automatically)

Tokens expire: auth.TokenProvider reads the expiry, refreshes before it runs out and again after
an HTTP 401, so a long harvest no longer dies half-way. See auth.py.

Without a token the adapter still runs, but only if the whole result set fits into the
unauthenticated budget (config.OPENAIRE_ANON_BUDGET requests). Otherwise it SKIPS before
downloading anything, so you never end up with a silently truncated result set.
"""

import math

import requests  # noqa: F401  (tests patch requests.post through this module)

from lit_search import config
from lit_search.auth import TokenProvider
from lit_search.http import Client, Skip, log
from lit_search.query import get_blocks, q_openaire
from lit_search.queryplan import local_filter, negotiate, plan_meta
from lit_search.records import blank, clean_doi, strip_tags

PAGE = 100


def _pid(rec, scheme):
    """First persistent identifier of a scheme, from the record or from its instances."""
    pools = [rec.get("pids") or []]
    pools += [inst.get("pids") or [] for inst in rec.get("instances") or []]
    for pool in pools:
        for p in pool:
            if (p.get("scheme") or "").lower() == scheme and p.get("value"):
                return str(p["value"]).strip()
    return ""


def parse_openaire(r):
    pmc = _pid(r, "pmc") or _pid(r, "pmcid")
    if pmc and pmc.isdigit():
        pmc = f"PMC{pmc}"
    descs = [d for d in r.get("descriptions") or [] if isinstance(d, str)]
    insts = r.get("instances") or []
    types = list(dict.fromkeys(i.get("type") for i in insts if i.get("type")))
    open_urls = [
        u
        for i in insts
        if "open" in str((i.get("accessRight") or {}).get("label", "")).lower()
        for u in i.get("urls") or []
    ]
    return blank(
        source="openaire",
        source_id=f"openaire:{r.get('id', '')}",
        pmid=_pid(r, "pmid"),
        pmcid=pmc,
        doi=clean_doi(_pid(r, "doi")),
        title=strip_tags(r.get("mainTitle")),
        abstract=strip_tags(max(descs, key=len)) if descs else "",
        journal=(r.get("container") or {}).get("name", ""),
        year=(r.get("publicationDate") or "")[:4],
        authors="; ".join(a["fullName"] for a in r.get("authors") or [] if a.get("fullName")),
        pub_types="; ".join(types) or r.get("type", ""),
        oa_pdf_url=open_urls[0] if open_urls else "",
        language=_language(r),
    )


def _language(r):
    """Graph v3 `language` is {"code": "eng", "label": "English"} (UNVERIFIED); "und" = unknown."""
    lang = r.get("language")
    if isinstance(lang, dict):
        lang = lang.get("code") or lang.get("label")
    return lang if lang else ""


def search_openaire():
    provider = TokenProvider("openaire")
    provider.header()  # resolve a token now so the budget check below knows whether we have one
    token, auth = provider.token, provider.how
    c = Client("openaire", config.OPENAIRE_RATE, auth=provider)
    url = config.OPENAIRE_PRODUCTS_URL or f"{config.OPENAIRE_BASE}/{config.OPENAIRE_PRODUCTS_PATH}"

    def params_for(query, cursor):
        p = {"search": query, "type": "publication", "pageSize": PAGE, "cursor": cursor}
        if config.OPENAIRE_FOS:
            p["fos"] = f'"{config.OPENAIRE_FOS}"'
        return p

    # Discover the largest query OpenAIRE accepts (no limit is documented): see queryplan.negotiate
    blocks = get_blocks()
    neg = negotiate(
        "openaire", blocks, q_openaire, lambda q: c.request("GET", url, params=params_for(q, "*"), attempts=2).json(),
        wildcard=False, budget0=config.QUERY_BUDGET.get("openaire"),
    )
    query, first, which = neg.query, neg.first, list(neg.plan.blocks)

    total = int((first.get("header") or {}).get("numFound") or 0)
    pages = max(1, math.ceil(total / PAGE))
    log("openaire", f"{total} hits, ~{pages} requests ({auth}), blocks {'+'.join(which)}")
    if total > config.OPENAIRE_MAX_RECORDS:
        raise Skip(
            f"{total} hits exceed OPENAIRE_MAX_RECORDS={config.OPENAIRE_MAX_RECORDS} "
            f"(blocks {'+'.join(which)}). Narrow the query or set config.OPENAIRE_FOS; "
            "no records were downloaded."
        )
    if not token and pages > config.OPENAIRE_ANON_BUDGET:
        raise Skip(
            f"{total} hits need ~{pages} requests, but unauthenticated OpenAIRE access allows "
            f"60 requests/hour. Set OPENAIRE_TOKEN (https://develop.openaire.eu/personal-token) "
            "or OPENAIRE_CLIENT_ID + OPENAIRE_CLIENT_SECRET in .env (7,200/hour). "
            "No records were downloaded."
        )

    records, incomplete, j, n_req, cursor = {}, "", first, 1, "*"
    try:
        while True:
            for item in j.get("results") or []:
                r = parse_openaire(item)
                records[r["source_id"]] = r
            nxt = (j.get("header") or {}).get("nextCursor")
            if not j.get("results") or not nxt or nxt == cursor:
                break
            cursor = nxt
            j = c.request("GET", url, params=params_for(query, nxt)).json()
            n_req += 1
            if n_req % 25 == 0:
                log("openaire", f"{len(records)}/{total}")
    except Exception as e:
        incomplete = str(e)[:200]
        log("openaire", f"WARNING: stopped early, results incomplete: {incomplete}")

    log("openaire", f"{len(records)}/{total}")
    # `search` matches anywhere in the record: every block is re-checked on title + abstract
    kept, removed = local_filter(list(records.values()), blocks, list(blocks), "openaire")
    meta = {
        **plan_meta(neg, removed),
        "auth": auth,
        "hits": total,
        "retrieved": len(records),
        "requests": n_req,
    }
    records = {r["source_id"]: r for r in kept}
    if incomplete:
        meta["incomplete"] = incomplete
    return list(records.values()), meta
