"""Stage 1: find candidate PDF URLs.

Chain (each step only sees papers the previous steps could not resolve):
  1. OpenAlex   - 50 DOIs per request (all OA locations of each work)
  2. Europe PMC - 25 DOIs per request (DOI -> PMCID -> Europe PMC PDF render)
  3. Unpaywall  - 1 DOI per request (daily budget guarded)
  4. Semantic Scholar, arXiv / bioRxiv / medRxiv, OpenAIRE, CORE
  5. LibKey and GetFTR when those keys are set
  6. doi.org (and an optional EZproxy prefix) while the campus VPN is up
Papers with a PMCID / oa_pdf_url in the CSV are already seeded at ingest time and only
come here if every seeded URL failed to download (fallback mode).
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from .config import Config, BLOCKED_HOST_PARTS
from .db import Database, RESOLVED, NO_OA, FAILED_PERM, FAILED_TEMP, dumps
from .http import ApiClient, ApiError, BudgetExhausted
from .ratelimit import TokenBucket
from .util import normalize_doi, normalize_pmcid, is_http_url, host_of

log = logging.getLogger("harvester.resolve")

Cands = List[dict]
RETRY_LATER_SECONDS = 300.0


def _ok_url(url: Optional[str]) -> bool:
    if not url or not is_http_url(url):
        return False
    h = host_of(url)
    return not any(b in h for b in BLOCKED_HOST_PARTS)


def merge_candidates(*lists: Cands) -> Cands:
    """Ordered de-duplication by URL; earlier lists win (and keep their 'tried' flag)."""
    seen, out = set(), []
    for lst in lists:
        for c in lst:
            u = c["url"]
            if u not in seen:
                seen.add(u)
                out.append(c)
    return out


def _locations_to_candidates(locs: List[dict], source: str, pdf_key: str) -> Tuple[Cands, Cands]:
    pdfs, landings = [], []
    for loc in locs:
        if not loc or not loc.get("is_oa", True):
            continue
        if _ok_url(loc.get(pdf_key)):
            pdfs.append({"url": loc[pdf_key], "source": source})
        lp = loc.get("landing_page_url") or loc.get("url")
        if _ok_url(lp) and lp != loc.get(pdf_key):
            landings.append({"url": lp, "source": source + "_landing"})
    return pdfs, landings


def parse_openalex_work(work: dict) -> Cands:
    locs = []
    if work.get("best_oa_location"):
        locs.append(work["best_oa_location"])
    locs.extend(work.get("locations") or [])
    pdfs, landings = _locations_to_candidates(locs, "openalex", "pdf_url")
    oa_url = (work.get("open_access") or {}).get("oa_url")
    if _ok_url(oa_url) and str(oa_url).lower().split("?")[0].endswith(".pdf"):
        pdfs.append({"url": oa_url, "source": "openalex"})
    return merge_candidates(pdfs, landings[:2])


def parse_unpaywall(data: dict) -> Cands:
    locs = []
    if data.get("best_oa_location"):
        locs.append(data["best_oa_location"])
    locs.extend(data.get("oa_locations") or [])
    pdfs, landings = _locations_to_candidates(locs, "unpaywall", "url_for_pdf")
    return merge_candidates(pdfs, landings[:2])


_ARXIV_DOI = re.compile(r"^10\.48550/arxiv\.(.+)$")
_PDFISH = re.compile(r"\.pdf(?:$|[?#])|/pdf(?:/|$)", re.I)


def _pdfish(url: str) -> bool:
    path = url.split("#", 1)[0]
    return bool(_PDFISH.search(path))


def arxiv_candidates(doi: str) -> Cands:
    """PDF URL for a DataCite arXiv DOI. No API call."""
    m = _ARXIV_DOI.match(doi)
    if not m:
        return []
    return [{"url": f"https://arxiv.org/pdf/{m.group(1)}.pdf", "source": "arxiv"}]


def parse_s2(paper: Optional[dict]) -> Cands:
    if not isinstance(paper, dict):
        return []
    out: Cands = []
    pdf = (paper.get("openAccessPdf") or {}).get("url")
    if _ok_url(pdf):
        out.append({"url": pdf, "source": "semanticscholar"})
    arxiv = str((paper.get("externalIds") or {}).get("ArXiv") or "").strip()
    if arxiv:
        out.append({"url": f"https://arxiv.org/pdf/{arxiv}.pdf", "source": "arxiv"})
    return merge_candidates(out)


def parse_openaire(data: Optional[dict]) -> Dict[str, Cands]:
    """Direct file URLs only. doi.org links are not PDFs and are left to the VPN step."""
    out: Dict[str, Cands] = {}
    for item in (data or {}).get("results") or []:
        doi = ""
        for pid in item.get("pids") or []:
            if isinstance(pid, dict) and str(pid.get("scheme") or "").lower() == "doi":
                doi = normalize_doi(pid.get("value"))
                if doi:
                    break
        cands: Cands = []
        for inst in item.get("instances") or []:
            label = str((inst.get("accessRight") or {}).get("label") or "").upper()
            if label and "OPEN" not in label:
                continue
            for raw in inst.get("urls") or []:
                url = raw.get("url") if isinstance(raw, dict) else raw
                if not _ok_url(url) or not _pdfish(url):
                    continue
                if host_of(url) in ("doi.org", "dx.doi.org"):
                    continue
                cands.append({"url": url, "source": "openaire"})
        if doi and cands:
            out[doi] = merge_candidates(out.get(doi, []), cands)
    return out


def parse_core(data: Optional[dict], doi: str) -> Cands:
    """Repository copy from CORE. core.ac.uk/download itself is behind a browser check, so skip it."""
    out: Cands = []
    for work in (data or {}).get("results") or []:
        got = normalize_doi(work.get("doi"))
        if got and got != doi:
            continue
        url = work.get("downloadUrl")
        if _ok_url(url) and "core.ac.uk" not in host_of(url):
            out.append({"url": url, "source": "core"})
        for link in work.get("links") or []:
            u = link.get("url") if isinstance(link, dict) else link
            if _ok_url(u) and _pdfish(u) and "core.ac.uk" not in host_of(u):
                out.append({"url": u, "source": "core"})
    return merge_candidates(out)


def parse_rxiv(data: Optional[dict], server: str, doi: str) -> Cands:
    versions = []
    for row in (data or {}).get("collection") or []:
        got = normalize_doi(row.get("doi"))
        if got and got != doi:
            continue
        try:
            versions.append(int(row.get("version") or 0))
        except (TypeError, ValueError):
            continue
    versions = [v for v in versions if v > 0]
    if not versions:
        return []
    host = "www.medrxiv.org" if server == "medrxiv" else "www.biorxiv.org"
    return [{"url": f"https://{host}/content/{doi}v{max(versions)}.full.pdf", "source": server}]


def parse_libkey(data: Optional[dict]) -> Cands:
    article = (data or {}).get("data") or {}
    if not isinstance(article, dict):
        return []
    out: Cands = []
    if _ok_url(article.get("fullTextFile")):
        out.append({"url": article["fullTextFile"], "source": "libkey"})
    link = article.get("bestIntegratorLink")
    url = link.get("url") if isinstance(link, dict) else None
    if _ok_url(url):
        out.append({"url": url, "source": "libkey"})
    return merge_candidates(out)


def parse_getftr(data: Optional[dict]) -> Dict[str, Cands]:
    out: Dict[str, Cands] = {}
    for ent in (data or {}).get("entitlements") or []:
        doi = normalize_doi(ent.get("doi"))
        if not doi or ent.get("statusCode") not in (200, "200"):
            continue
        entitled = str(ent.get("entitled") or "").lower()
        access = str(ent.get("accessType") or "").lower()
        if entitled == "no" and access not in ("open", "free", "permfree"):
            continue
        if entitled not in ("yes", "maybe") and access not in ("open", "free", "permfree"):
            continue
        cands: Cands = []
        for bucket in ("vor", "av"):
            for doc in ent.get(bucket) or []:
                if not isinstance(doc, dict) or "pdf" not in str(doc.get("contentType") or "").lower():
                    continue
                if _ok_url(doc.get("url")):
                    cands.append({"url": doc["url"], "source": "getftr"})
        if doi and cands:
            out[doi] = merge_candidates(out.get(doi, []), cands)
    return out


def institutional_candidates(cfg: Config, doi: str) -> Cands:
    """Publisher URL as seen from the campus network, plus an EZproxy hop when configured."""
    doi_url = "https://doi.org/" + doi
    out: Cands = []
    prefix = (cfg.ezproxy_prefix or "").strip()
    if prefix:
        wrapped = prefix + doi_url if "url=" in prefix else prefix.rstrip("/") + "/login?url=" + doi_url
        if _ok_url(wrapped):
            out.append({"url": wrapped, "source": "ezproxy"})
    if cfg.institutional_access:
        out.append({"url": doi_url, "source": "institution"})
    return out


class Resolver:
    def __init__(self, cfg: Config, db: Database, pool, stop: threading.Event):
        self.cfg, self.db, self.stop = cfg, db, stop
        self.api = ApiClient(pool, db, stop)
        self.b_oa = TokenBucket(cfg.openalex_rps)
        self.b_epmc = TokenBucket(cfg.epmc_rps)
        self.b_upw = TokenBucket(cfg.unpaywall_rps)
        self.b_s2 = TokenBucket(cfg.s2_rps)
        self.b_openaire = TokenBucket(cfg.openaire_rps)
        self.b_core = TokenBucket(cfg.core_rps)
        self.b_rxiv = TokenBucket(cfg.preprint_rps)
        self.b_libkey = TokenBucket(cfg.libkey_rps)
        self.b_getftr = TokenBucket(cfg.getftr_rps)
        self.found: Dict[str, int] = {
            "openalex": 0, "europepmc": 0, "unpaywall": 0, "semanticscholar": 0,
            "arxiv": 0, "biorxiv": 0, "medrxiv": 0, "openaire": 0, "core": 0,
            "libkey": 0, "getftr": 0, "institution": 0,
        }
        self.api_calls = 0
        self._budget_warned = set()
        self._lock = threading.Lock()

    def _warn_once(self, source: str, e: Exception) -> None:
        k = f"{source}:{e}"
        with self._lock:
            if k in self._budget_warned:
                return
            self._budget_warned.add(k)
        log.warning("%s API problem: %s (check key/email/network; papers fall through to the next source)", source, e)

    # -------------------------------------------------------------- sources
    def _openalex_batch(self, dois: List[str]) -> Tuple[Dict[str, Cands], Optional[str]]:
        params = {"filter": "doi:" + "|".join("https://doi.org/" + d for d in dois),
                  "per-page": str(len(dois)),
                  "select": "doi,best_oa_location,locations,open_access"}
        if self.cfg.contact_email:
            params["mailto"] = self.cfg.contact_email
        if self.cfg.openalex_api_key:
            params["api_key"] = self.cfg.openalex_api_key
        try:
            data = self.api.get_json(self.cfg.openalex_url, params, self.b_oa,
                                     "openalex", self.cfg.openalex_daily_limit)
        except ApiError as e:
            if not e.temporary and len(dois) > 1:        # one odd DOI must not sink the whole batch: bisect
                mid = len(dois) // 2
                a, ea = self._openalex_batch(dois[:mid])
                b, eb = self._openalex_batch(dois[mid:])
                return {**a, **b}, ea or eb
            self._warn_once("openalex", e)
            return {}, (str(e) if e.temporary else None)
        out: Dict[str, Cands] = {}
        for w in (data or {}).get("results", []):
            d = normalize_doi(w.get("doi"))
            if d:
                out[d] = parse_openalex_work(w)
        with self._lock:
            self.api_calls += 1
        return out, None

    def _epmc_batch(self, dois: List[str]) -> Tuple[Dict[str, Cands], Optional[str]]:
        q = " OR ".join(f'DOI:"{d}"' for d in dois)
        params = {"query": q, "format": "json", "resultType": "lite", "pageSize": str(max(100, len(dois) * 2))}
        try:
            data = self.api.get_json(self.cfg.epmc_search_url, params, self.b_epmc)
        except ApiError as e:
            if not e.temporary and len(dois) > 1:
                mid = len(dois) // 2
                a, ea = self._epmc_batch(dois[:mid])
                b, eb = self._epmc_batch(dois[mid:])
                return {**a, **b}, ea or eb
            self._warn_once("europepmc", e)
            return {}, (str(e) if e.temporary else None)
        out: Dict[str, Cands] = {}
        for r in ((data or {}).get("resultList") or {}).get("result", []):
            d, pmc = normalize_doi(r.get("doi")), normalize_pmcid(r.get("pmcid"))
            if d and pmc and "Y" in (r.get("isOpenAccess"), r.get("inEPMC"), r.get("inPMC")):
                c = []
                if self.cfg.pmc_s3_url:
                    c.append({"url": self.cfg.pmc_s3_url.format(pmcid=pmc), "source": "pmc_s3"})
                c.append({"url": self.cfg.epmc_render_url.format(pmcid=pmc), "source": "europepmc"})
                out[d] = c
        with self._lock:
            self.api_calls += 1
        return out, None

    def _unpaywall_one(self, doi: str) -> Tuple[Cands, Optional[str]]:
        url = self.cfg.unpaywall_url.rstrip("/") + "/" + quote(doi, safe="/:;()")
        try:
            data = self.api.get_json(url, {"email": self.cfg.contact_email}, self.b_upw,
                                     "unpaywall", self.cfg.unpaywall_daily_limit)
        except ApiError as e:
            self._warn_once("unpaywall", e)
            return [], (str(e) if e.temporary else None)
        with self._lock:
            self.api_calls += 1
        return (parse_unpaywall(data) if data else []), None

    def _s2_batch(self, dois: List[str]) -> Tuple[Dict[str, Cands], Optional[str]]:
        headers = {"x-api-key": self.cfg.s2_api_key} if self.cfg.s2_api_key else None
        try:
            data = self.api.post_json(self.cfg.s2_url, {"ids": ["DOI:" + d for d in dois]}, self.b_s2,
                                      headers=headers, budget="semanticscholar",
                                      budget_limit=self.cfg.s2_daily_limit)
        except ApiError as e:
            if not e.temporary and len(dois) > 1:
                mid = len(dois) // 2
                a, ea = self._s2_batch(dois[:mid])
                b, eb = self._s2_batch(dois[mid:])
                return {**a, **b}, ea or eb
            self._warn_once("semanticscholar", e)
            return {}, (str(e) if e.temporary else None)
        out: Dict[str, Cands] = {}
        rows = data if isinstance(data, list) else []
        for d, paper in zip(dois, rows):
            c = parse_s2(paper if isinstance(paper, dict) else None)
            if c:
                out[d] = c
        with self._lock:
            self.api_calls += 1
        return out, None

    def _openaire_batch(self, dois: List[str]) -> Tuple[Dict[str, Cands], Optional[str]]:
        pid = dois[0] if len(dois) == 1 else "(" + " OR ".join(f'"{d}"' for d in dois) + ")"
        try:
            data = self.api.get_json(self.cfg.openaire_url,
                                     {"pid": pid, "pageSize": str(min(100, max(10, len(dois) * 3)))},
                                     self.b_openaire, "openaire", self.cfg.openaire_daily_limit)
        except ApiError as e:
            if not e.temporary and len(dois) > 1:
                mid = len(dois) // 2
                a, ea = self._openaire_batch(dois[:mid])
                b, eb = self._openaire_batch(dois[mid:])
                return {**a, **b}, ea or eb
            self._warn_once("openaire", e)
            return {}, (str(e) if e.temporary else None)
        found = parse_openaire(data)
        with self._lock:
            self.api_calls += 1
        return {d: found[d] for d in dois if d in found}, None

    def _core_one(self, doi: str) -> Tuple[Cands, Optional[str]]:
        try:
            data = self.api.get_json(self.cfg.core_url, {"q": f'doi:"{doi}"', "limit": "5", "exclude": "fullText"},
                                     self.b_core, "core", self.cfg.core_daily_limit,
                                     headers={"Authorization": "Bearer " + self.cfg.core_api_key})
        except ApiError as e:
            self._warn_once("core", e)
            return [], (str(e) if e.temporary else None)
        with self._lock:
            self.api_calls += 1
        return parse_core(data, doi), None

    def _rxiv_one(self, doi: str) -> Tuple[Cands, Optional[str]]:
        failure = None
        for server in ("biorxiv", "medrxiv"):
            url = f"{self.cfg.biorxiv_url.rstrip('/')}/{server}/{doi}/na/json"
            try:
                data = self.api.get_json(url, None, self.b_rxiv)
            except ApiError as e:
                self._warn_once(server, e)
                if failure is None and e.temporary:
                    failure = str(e)
                continue
            with self._lock:
                self.api_calls += 1
            c = parse_rxiv(data, server, doi)
            if c:
                return c, None
        return [], failure

    def _libkey_one(self, doi: str) -> Tuple[Cands, Optional[str]]:
        url = (self.cfg.libkey_url.rstrip("/")
               + f"/libraries/{quote(self.cfg.libkey_library_id, safe='')}/articles/doi/{doi}")
        try:
            data = self.api.get_json(url, {"access_token": self.cfg.libkey_api_key}, self.b_libkey)
        except ApiError as e:
            self._warn_once("libkey", e)
            return [], (str(e) if e.temporary else None)
        with self._lock:
            self.api_calls += 1
        return parse_libkey(data), None

    def _getftr_batch(self, dois: List[str]) -> Tuple[Dict[str, Cands], Optional[str]]:
        org = {}
        if self.cfg.getftr_entity_id:
            org["entityID"] = self.cfg.getftr_entity_id
        if self.cfg.getftr_ipv4:
            org["ipv4"] = self.cfg.getftr_ipv4
        body = {"dois": dois}
        if org:
            body["org"] = org
        headers = {"x-api-key": self.cfg.getftr_api_key, "x-request-id": str(uuid.uuid4())}
        try:
            data = self.api.post_json(self.cfg.getftr_url, body, self.b_getftr, headers=headers,
                                      budget="getftr", budget_limit=self.cfg.getftr_daily_limit)
        except ApiError as e:
            if not e.temporary and len(dois) > 1:
                mid = len(dois) // 2
                a, ea = self._getftr_batch(dois[:mid])
                b, eb = self._getftr_batch(dois[mid:])
                return {**a, **b}, ea or eb
            self._warn_once("getftr", e)
            return {}, (str(e) if e.temporary else None)
        found = parse_getftr(data)
        with self._lock:
            self.api_calls += 1
        return {d: found[d] for d in dois if d in found}, None

    # -------------------------------------------------------------- chain
    def resolve_rows(self, rows: List[dict]) -> None:
        cfg = self.cfg
        cand: Dict[str, Cands] = {r["key"]: [] for r in rows}
        errors: Dict[str, str] = {}               # key -> temporary error from some source
        by_doi = {r["doi"]: r for r in rows if r["doi"]}

        # 1) OpenAlex (batchable DOIs only: ',' and '|' would break its filter syntax)
        batchable = [d for d in by_doi if "," not in d and "|" not in d]
        groups = [batchable[i:i + cfg.openalex_batch] for i in range(0, len(batchable), cfg.openalex_batch)]
        with ThreadPoolExecutor(max_workers=cfg.api_concurrency) as ex:
            for grp, (res, err) in zip(groups, ex.map(self._openalex_batch, groups)):
                for d in grp:
                    if err:
                        errors[by_doi[d]["key"]] = f"openalex:{err}"
                    elif res.get(d):
                        cand[by_doi[d]["key"]] = res[d]
                        self.found["openalex"] += 1

        def todo():
            return [r for r in rows if not self._untried(cand[r["key"]], r)]

        # 2) Europe PMC for the rest
        rest = [r["doi"] for r in todo() if r["doi"] and "," not in r["doi"] and '"' not in r["doi"]]
        groups = [rest[i:i + cfg.epmc_batch] for i in range(0, len(rest), cfg.epmc_batch)]
        with ThreadPoolExecutor(max_workers=cfg.api_concurrency) as ex:
            for grp, (res, err) in zip(groups, ex.map(self._epmc_batch, groups)):
                for d in grp:
                    if err:
                        errors.setdefault(by_doi[d]["key"], f"europepmc:{err}")
                    elif d in res:
                        cand[by_doi[d]["key"]] = res[d]
                        self.found["europepmc"] += 1

        # 3) Unpaywall for what is still unresolved
        rest_rows = [r for r in todo() if r["doi"]]
        with ThreadPoolExecutor(max_workers=cfg.api_concurrency) as ex:
            for r, (c, err) in zip(rest_rows, ex.map(lambda r: self._unpaywall_one(r["doi"]), rest_rows)):
                if err:
                    errors.setdefault(r["key"], f"unpaywall:{err}")
                    if "daily budget" in err and "unpaywall" not in self._budget_warned:
                        self._budget_warned.add("unpaywall")
                        log.warning("Unpaywall daily budget reached; skipping it for the rest of the day")
                elif c:
                    cand[r["key"]] = c
                    self.found["unpaywall"] += 1

        if cfg.use_extra_sources:
            self._fill_arxiv(todo(), cand)
            self._fill_batched(todo(), cand, errors, by_doi, "semanticscholar", cfg.s2_batch, self._s2_batch)
            self._fill_rxiv(todo(), cand, errors)
            self._fill_batched(todo(), cand, errors, by_doi, "openaire", cfg.openaire_batch, self._openaire_batch)
            if cfg.core_api_key:
                self._fill_core(todo(), cand, errors)
        if cfg.libkey_api_key and cfg.libkey_library_id:
            self._fill_libkey(todo(), cand, errors)
        if cfg.getftr_api_key:
            self._fill_batched(todo(), cand, errors, by_doi, "getftr", cfg.getftr_batch, self._getftr_batch)
        if cfg.institutional_access or cfg.ezproxy_prefix:
            for r in todo():
                if not r["doi"]:
                    continue
                extra = institutional_candidates(cfg, r["doi"])
                if extra:
                    cand[r["key"]] = extra
                    self.found["institution"] += 1

        self._save(rows, cand, errors)

    def _fill_batched(self, rows, cand, errors, by_doi, source, size, fetch) -> None:
        dois = [r["doi"] for r in rows if r["doi"]]
        groups = [dois[i:i + size] for i in range(0, len(dois), size)]
        if not groups:
            return
        with ThreadPoolExecutor(max_workers=self.cfg.api_concurrency) as ex:
            for grp, (res, err) in zip(groups, ex.map(fetch, groups)):
                for d in grp:
                    row = by_doi[d]
                    if err:
                        errors.setdefault(row["key"], f"{source}:{err}")
                    elif res.get(d):
                        cand[row["key"]] = res[d]
                        self.found[source] += 1

    def _fill_arxiv(self, rows, cand) -> None:
        for r in rows:
            c = arxiv_candidates(r["doi"] or "")
            if c:
                cand[r["key"]] = c
                self.found["arxiv"] += 1

    def _fill_rxiv(self, rows, cand, errors) -> None:
        pending = [r for r in rows if (r["doi"] or "").startswith("10.1101/")]
        if not pending:
            return
        with ThreadPoolExecutor(max_workers=self.cfg.api_concurrency) as ex:
            for r, (c, err) in zip(pending, ex.map(lambda r: self._rxiv_one(r["doi"]), pending)):
                if err:
                    errors.setdefault(r["key"], f"biorxiv:{err}")
                elif c:
                    cand[r["key"]] = c
                    self.found[c[0]["source"]] += 1

    def _fill_core(self, rows, cand, errors) -> None:
        pending = [r for r in rows if r["doi"]]
        with ThreadPoolExecutor(max_workers=self.cfg.api_concurrency) as ex:
            for r, (c, err) in zip(pending, ex.map(lambda r: self._core_one(r["doi"]), pending)):
                if err:
                    errors.setdefault(r["key"], f"core:{err}")
                elif c:
                    cand[r["key"]] = c
                    self.found["core"] += 1

    def _fill_libkey(self, rows, cand, errors) -> None:
        pending = [r for r in rows if r["doi"]]
        with ThreadPoolExecutor(max_workers=self.cfg.api_concurrency) as ex:
            for r, (c, err) in zip(pending, ex.map(lambda r: self._libkey_one(r["doi"]), pending)):
                if err:
                    errors.setdefault(r["key"], f"libkey:{err}")
                elif c:
                    cand[r["key"]] = c
                    self.found["libkey"] += 1

    @staticmethod
    def _untried(new: Cands, row: dict) -> Cands:
        """New candidates that were not already attempted by the downloader."""
        old = {c["url"] for c in json.loads(row["candidates_json"] or "[]")}
        return [c for c in new if c["url"] not in old]

    def _save(self, rows: List[dict], cand: Dict[str, Cands], errors: Dict[str, str]) -> None:
        items, defer = [], []
        for r in rows:
            old = json.loads(r["candidates_json"] or "[]")
            fresh = self._untried(cand[r["key"]], r)
            if fresh:
                items.append({"key": r["key"], "status": RESOLVED,
                              "candidates_json": dumps(merge_candidates(old, fresh))})
            elif r["key"] in errors:
                defer.append(r["key"])                       # an API failed: try again later, not "no OA"
            elif old:
                att = r.get("attempts") or 0
                if any(not c.get("tried") for c in old) and att + 1 < self.cfg.max_attempts:
                    delay = min(self.cfg.backoff_base * 4 ** att, self.cfg.backoff_max)   # only temporary failures so far
                    items.append({"key": r["key"], "status": FAILED_TEMP, "candidates_json": dumps(old),
                                  "last_error": r.get("last_error"), "attempts": att + 1,
                                  "next_retry_at": time.time() + delay})
                else:
                    items.append({"key": r["key"], "status": FAILED_PERM, "candidates_json": dumps(old),
                                  "attempts": att + 1,
                                  "last_error": f"all_candidates_failed;{r.get('last_error') or ''}"})
            else:
                items.append({"key": r["key"], "status": NO_OA, "last_error": "no_open_access_found"})
        if items:
            self.db.save_resolutions(items)
        if defer:
            self.db.defer_pending(defer, RETRY_LATER_SECONDS, "resolver_temporary_error")

    # -------------------------------------------------------------- loop
    def run(self, chunk: int = 200) -> None:
        """Resolve every eligible pending paper; returns when none are left (or stop is set)."""
        while not self.stop.is_set():
            rows = self.db.fetch_pending(chunk)
            if not rows:
                return
            try:
                self.resolve_rows(rows)
            except Exception:
                log.exception("resolver chunk failed; deferring %d papers", len(rows))
                self.db.defer_pending([r["key"] for r in rows], RETRY_LATER_SECONDS, "resolver_internal_error")
