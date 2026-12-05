import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from lit_search import config
from lit_search.http import Client, log
from lit_search.query import get_blocks, q_pubmed
from lit_search.queryplan import local_filter, negotiate, plan_meta
from lit_search.records import blank, clean_doi, text_of


def parse_pm_article(pa):
    mc = pa.find("MedlineCitation")
    art = mc.find("Article")
    abstract = []
    for at in art.findall("Abstract/AbstractText"):
        label = at.get("Label")
        abstract.append(f"{label}: {text_of(at)}" if label else text_of(at))
    ids = {
        a.get("IdType"): (a.text or "").strip()
        for a in pa.findall("PubmedData/ArticleIdList/ArticleId")
    }
    pd = art.find("Journal/JournalIssue/PubDate")
    year = ""
    if pd is not None:
        year = pd.findtext("Year") or (pd.findtext("MedlineDate") or "")[:4]
    authors = []
    for a in art.findall("AuthorList/Author"):
        last, ini = a.findtext("LastName"), a.findtext("Initials")
        if last:
            authors.append(f"{last} {ini or ''}".strip())
    pmid = mc.findtext("PMID")
    return blank(
        source="pubmed",
        source_id=f"pubmed:{pmid}",
        pmid=pmid,
        pmcid=ids.get("pmc", ""),
        doi=clean_doi(ids.get("doi", "")),
        title=text_of(art.find("ArticleTitle")),
        abstract=" ".join(abstract),
        journal=art.findtext("Journal/Title") or "",
        year=year,
        authors="; ".join(authors),
        pub_types="; ".join(
            t.text or "" for t in art.findall("PublicationTypeList/PublicationType")
        ),
        mesh="; ".join(
            text_of(m) for m in mc.findall("MeshHeadingList/MeshHeading/DescriptorName")
        ),
        # one <Language> per language the article is published in ("eng", "fre", ...)
        language="; ".join((x.text or "").strip() for x in art.findall("Language") if x.text),
    )


def parse_pm_book(pb):
    bd = pb.find("BookDocument")
    doi = next(
        (a.text or "" for a in bd.findall("ArticleIdList/ArticleId") if a.get("IdType") == "doi"),
        "",
    )
    pmid = bd.findtext("PMID")
    return blank(
        source="pubmed",
        source_id=f"pubmed:{pmid}",
        pmid=pmid,
        doi=clean_doi(doi),
        title=text_of(bd.find("ArticleTitle")),
        abstract=" ".join(text_of(a) for a in bd.findall("Abstract/AbstractText")),
        journal=text_of(bd.find("Book/BookTitle")),
        year=bd.findtext("Book/PubDate/Year") or "",
        pub_types="book/document",
        language="; ".join((x.text or "").strip() for x in bd.findall("Language") if x.text),
    )


def search_pubmed():
    warnings = []
    rate, workers = (9.0, 8) if config.NCBI_KEY else (2.8, 3)
    c = Client("pubmed", rate)

    def eutils(endpoint, **params):
        params.update(tool=config.TOOL, email=config.EMAIL)
        if config.NCBI_KEY:
            params["api_key"] = config.NCBI_KEY
        return c.request("POST", config.PM_BASE + endpoint, data=params)

    def esearch(q, retmax=0, history=True):
        p = dict(db="pubmed", term=q, retmax=retmax)
        if history:
            p["usehistory"] = "y"
        for attempt in range(5):
            r = eutils("esearch.fcgi", **p)
            try:
                root = ET.fromstring(r.content)
            except ET.ParseError:
                root = None
            if root is not None and root.findtext("Count") is not None:
                break
            time.sleep(2**attempt)
        else:
            raise RuntimeError("ESearch failed repeatedly. Last response: " + r.text[:300])
        ids = [i.text for i in root.findall("IdList/Id") if i.text]
        # NCBI reports capped wildcards ("used only the first 600 variants") and ignored phrases
        # here. They silently lose matches, so they are logged and stored in search_log.json.
        for tag in ("WarningList", "ErrorList"):
            for el in root.findall(tag + "/*"):
                msg = f"{el.tag}: {(el.text or '').strip()}"
                if msg not in warnings:
                    warnings.append(msg)
        return (
            int(root.findtext("Count")),
            root.findtext("WebEnv"),
            root.findtext("QueryKey"),
            root.findtext("QueryTranslation") or "",
            ids,
        )

    def fetch_batch(start, web, key):
        for attempt in range(5):
            r = eutils(
                "efetch.fcgi",
                db="pubmed",
                query_key=key,
                WebEnv=web,
                retstart=start,
                retmax=config.PM_BATCH,
                rettype="abstract",
                retmode="xml",
            )
            try:
                root = ET.fromstring(r.content)
            except ET.ParseError:
                root = None
            if root is not None and root.tag == "PubmedArticleSet" and root.find("ERROR") is None:
                break
            time.sleep(2**attempt)
        else:
            raise RuntimeError(f"EFetch batch {start} failed repeatedly: " + r.text[:300])
        recs = [parse_pm_article(pa) for pa in root.findall("PubmedArticle")]
        return start, recs + [parse_pm_book(pb) for pb in root.findall("PubmedBookArticle")]

    def fetch_all(count, web, key):
        res = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [
                pool.submit(fetch_batch, s, web, key) for s in range(0, count, config.PM_BATCH)
            ]
            for i, f in enumerate(as_completed(futs), 1):
                s, recs = f.result()
                res[s] = recs
                if i % 10 == 0 or i == len(futs):
                    log("pubmed", f"batch {i}/{len(futs)}")
        return [r for s in sorted(res) for r in res[s]]

    blocks = get_blocks()
    neg = negotiate("pubmed", blocks, q_pubmed, esearch, wildcard=True, budget0=config.QUERY_BUDGET.get("pubmed"))
    query = neg.query
    total, _, _, translation, _ = neg.first
    log("pubmed", f"{total} hits")
    for w in warnings:
        log("pubmed", f"WARNING from NCBI: {w}")
    results, expected = {}, set()

    def slice_years(y0, y1):
        q = f'({query}) AND ("{y0}/01/01"[pdat] : "{y1}/12/31"[pdat])'
        count, web, key, _, _ = esearch(q)
        if count == 0:
            return
        if count >= 9500 and y0 < y1:
            mid = (y0 + y1) // 2
            slice_years(y0, mid)
            slice_years(mid + 1, y1)
            return
        log("pubmed", f"{y0}-{y1}: {count} hits")
        expected.update(esearch(q, retmax=count, history=False)[4])
        for rec in fetch_all(count, web, key):
            results[rec["pmid"]] = rec

    slice_years(1900, datetime.now().year + 1)
    missing = sorted(expected - results.keys())
    kept, removed = local_filter(list(results.values()), blocks, neg.plan.dropped, "pubmed")
    results = {r["pmid"]: r for r in kept}
    meta = {
        **plan_meta(neg, removed),
        "query_translation": translation,
        "warnings": warnings,
        "hits": total,
        "retrieved": len(results) + removed,
        "missing_pmids": missing,
        "hits_not_reached_by_date_slices": total - len(expected),
    }
    return list(results.values()), meta
