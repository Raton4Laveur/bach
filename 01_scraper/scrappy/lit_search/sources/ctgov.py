"""ClinicalTrials.gov, API v2 (public, no key).  Plan: trial registers, added 2026-11-10.

A registration is NOT a paper. Records are kept as separate rows (pub_types "Clinical trial
registration", flag `registry_record`) so screeners can decide whether a trial is eligible and
then look for its publication. Linked publications are listed in the flag `linked_pmids=...` and
are deliberately NOT put in `pmid` (one trial can link several papers; see records.clean_trial_id).

What was checked against the API documentation (Nov 2026): endpoint, `query.term` with Essie
syntax, `pageSize` (max 1,000), cursor paging with `nextPageToken` / `pageToken`, `countTotal`,
no key. Marked UNVERIFIED = JSON field paths below, written from memory of the v2 schema, NOT yet
run live: the first live run must end with hits == retrieved and plausible titles.
"""

import re

from lit_search import config
from lit_search.http import Client, log
from lit_search.query import get_blocks, q_ctgov
from lit_search.queryplan import local_filter, negotiate, plan_meta
from lit_search.records import add_flag, blank, strip_tags


def _year(*dates):
    for d in dates:
        m = re.match(r"\s*(\d{4})", d or "")
        if m:
            return m.group(1)
    return ""


def parse_ctgov(study):
    """One element of `studies` -> record. Field paths are UNVERIFIED (see module docstring)."""
    ps = study.get("protocolSection") or {}
    ident = ps.get("identificationModule") or {}
    status = ps.get("statusModule") or {}
    desc = ps.get("descriptionModule") or {}
    cond = ps.get("conditionsModule") or {}
    design = ps.get("designModule") or {}
    sponsor = (ps.get("sponsorCollaboratorsModule") or {}).get("leadSponsor") or {}
    arms = ps.get("armsInterventionsModule") or {}
    refs = (ps.get("referencesModule") or {}).get("references") or []

    nct = ident.get("nctId") or ""
    brief, official = ident.get("briefTitle") or "", ident.get("officialTitle") or ""
    parts = []
    if official and official != brief:
        parts.append(f"Official title: {official}")
    summary = desc.get("briefSummary") or desc.get("detailedDescription") or ""
    if summary:
        parts.append(strip_tags(summary))
    ints = [f"{i.get('name', '')} ({i.get('type', '')})".replace(" ()", "") for i in arms.get("interventions") or [] if i.get("name")]
    if ints:
        parts.append("Interventions: " + "; ".join(ints))
    pmids = [str(r["pmid"]) for r in refs if r.get("pmid")]

    rec = blank(
        source="ctgov",
        source_id=f"ctgov:{nct}",
        trial_id=nct,
        title=strip_tags(brief or official),
        abstract="\n".join(parts),
        journal="ClinicalTrials.gov",
        year=_year((status.get("startDateStruct") or {}).get("date"), (status.get("studyFirstPostDateStruct") or {}).get("date")),
        authors=sponsor.get("name") or "",
        pub_types="; ".join(x for x in ("Clinical trial registration", design.get("studyType")) if x),
        mesh="; ".join((cond.get("conditions") or []) + (cond.get("keywords") or [])),
        oa_pdf_url=f"https://clinicaltrials.gov/study/{nct}" if nct else "",
    )
    add_flag(rec, "registry_record")
    if pmids:
        add_flag(rec, "linked_pmids=" + ",".join(pmids))
    return rec


def search_ctgov():
    c = Client("ctgov", config.CTGOV_RATE, headers={"Accept": "application/json"})
    base = {"pageSize": config.CTGOV_PAGE, "countTotal": "true", "format": "json"}

    def probe(q):
        return c.request("GET", config.CTGOV_BASE, params={**base, "query.term": q}, attempts=2).json()

    blocks = get_blocks()
    neg = negotiate("ctgov", blocks, q_ctgov, probe, wildcard=False, budget0=config.QUERY_BUDGET.get("ctgov"))
    query = neg.query
    params = {**base, "query.term": query}
    records, hits, pages, incomplete, first = {}, 0, 0, "", neg.first
    try:
        while True:
            j = first if first is not None else c.request("GET", config.CTGOV_BASE, params=params).json()
            first = None
            if pages == 0:
                hits = int(j.get("totalCount") or 0)
                log("ctgov", f"{hits} hits")
            for s in j.get("studies") or []:
                r = parse_ctgov(s)
                if r["trial_id"]:
                    records[r["source_id"]] = r
            pages += 1
            token = j.get("nextPageToken")
            if not token or not j.get("studies"):
                break
            # every other parameter must stay the same; countTotal may be dropped
            params = {k: v for k, v in params.items() if k != "countTotal"}
            params["pageToken"] = token
    except Exception as e:
        incomplete = str(e)[:200]
        log("ctgov", f"WARNING: stopped early, results incomplete: {incomplete}")
    log("ctgov", f"{len(records)}/{hits}")
    # Essie (the registry's search) expands synonyms by itself and matched 93,546 studies for a three-block AND:
    # every block is therefore re-checked on the title and summary we received
    kept, removed = local_filter(list(records.values()), blocks, list(blocks), "ctgov")
    records = {r["source_id"]: r for r in kept}
    meta = {**plan_meta(neg, removed), "hits": hits, "retrieved": len(records) + removed, "requests": pages, "auth": "none (public API)"}
    if incomplete:
        meta["incomplete"] = incomplete
    return list(records.values()), meta
