"""Small pure helpers: identifier normalisation, file naming, URL helpers."""
from __future__ import annotations

import hashlib
import html
import re
from typing import Optional
from urllib.parse import quote, unquote, urljoin, urlparse

DOI_RE = re.compile(r"^10\.\d{4,9}/\S+$")
PMCID_RE = re.compile(r"^(?:PMC)?(\d{1,10})$", re.I)
_DOI_PREFIX_RE = re.compile(r"^(?:https?://)?(?:dx\.)?doi\.org/|^doi:\s*", re.I)

_META_PDF_RES = (
    re.compile(r"""<meta[^>]+name\s*=\s*["']citation_pdf_url["'][^>]*content\s*=\s*["']([^"']+)["']""", re.I),
    re.compile(r"""<meta[^>]+content\s*=\s*["']([^"']+)["'][^>]*name\s*=\s*["']citation_pdf_url["']""", re.I),
    re.compile(r"""<link[^>]+type\s*=\s*["']application/pdf["'][^>]*href\s*=\s*["']([^"']+)["']""", re.I),
    re.compile(r"""<link[^>]+href\s*=\s*["']([^"']+)["'][^>]*type\s*=\s*["']application/pdf["']""", re.I),
)


def normalize_doi(raw: object) -> str:
    """Return a canonical lowercase DOI ('10.x/y') or '' if it is not valid."""
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s or s.lower() == "nan":
        return ""
    s = _DOI_PREFIX_RE.sub("", s).strip()
    if "%" in s:
        s = unquote(s)
    s = s.strip().rstrip(".,;").lower()
    return s if DOI_RE.match(s) else ""


def normalize_pmcid(raw: object) -> str:
    """Return 'PMC123' for 'PMC123' / '123' / 'pmc123', else ''."""
    if raw is None:
        return ""
    m = PMCID_RE.match(str(raw).strip())
    return f"PMC{m.group(1)}" if m else ""


def make_key(doi: str, pmcid: str) -> str:
    """Primary key of a paper: its DOI, or 'pmcid:PMCxxx' when it has no DOI."""
    if doi:
        return doi
    if pmcid:
        return f"pmcid:{pmcid}"
    return ""


def relpath_for(key: str) -> str:
    """Collision-free, filesystem-safe, sharded relative path for a paper key."""
    h = hashlib.sha1(key.encode("utf-8")).hexdigest()
    safe = quote(key, safe="")[:100]
    return f"{h[:2]}/{h[2:4]}/{safe}_{h[:8]}.pdf"


def host_of(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def is_http_url(url: str) -> bool:
    try:
        return urlparse(url).scheme in ("http", "https") and bool(urlparse(url).netloc)
    except ValueError:
        return False


def looks_like_html(head: bytes, content_type: str = "") -> bool:
    if "html" in content_type.lower():
        return True
    h = head[:512].lstrip().lower()
    return h.startswith((b"<!doctype html", b"<html", b"<head", b"<?xml")) or b"<html" in h


def extract_pdf_link(page: bytes, base_url: str) -> Optional[str]:
    """Find a PDF link in a publisher landing page (citation_pdf_url meta tag)."""
    text = page[:2_000_000].decode("utf-8", errors="ignore")
    for rx in _META_PDF_RES:
        m = rx.search(text)
        if m:
            link = urljoin(base_url, html.unescape(m.group(1).strip()))
            if is_http_url(link):
                return link
    return None


def sha256_file(path: str, bufsize: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(bufsize)
            if not b:
                break
            h.update(b)
    return h.hexdigest()
