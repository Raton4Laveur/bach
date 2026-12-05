"""Parsers for export files from databases without an API (PsycINFO, Embase, Scopus, WoS, CENTRAL)."""

import csv
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from lit_search.records import blank, clean_doi

DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"<>]+", re.I)


def _year(x):
    m = re.search(r"(?:19|20)\d{2}", x or "")
    return m.group(0) if m else ""


def parse_ris(path, source):
    """Generic RIS: Ovid/EBSCO/ProQuest PsycINFO, Embase, WoS, Scopus, CENTRAL."""
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    entries, cur, last = [], None, None
    for line in text.splitlines():
        m = re.match(r"^([A-Z][A-Z0-9])  - ?(.*)$", line)
        if m:
            tag, val = m.group(1), m.group(2).strip()
            if tag == "TY":
                if cur:
                    entries.append(cur)
                cur = {}
            if tag == "ER":
                if cur:
                    entries.append(cur)
                cur, last = None, None
                continue
            if cur is None:
                continue
            cur.setdefault(tag, []).append(val)
            last = tag
        elif cur is not None and last and line.strip():  # continuation line
            cur[last][-1] += " " + line.strip()
    if cur:
        entries.append(cur)

    def first(d, *tags):
        for t in tags:
            if d.get(t):
                return d[t][0]
        return ""

    recs = []
    for i, d in enumerate(entries):
        doi = clean_doi(first(d, "DO", "DI"))
        if not doi:  # DOI hiding in a URL or note field
            for vals in d.values():
                hit = next((DOI_RE.search(v) for v in vals if DOI_RE.search(v)), None)
                if hit:
                    doi = clean_doi(hit.group(0).rstrip(".,;"))
                    break
        recs.append(
            blank(
                source=source,
                source_id=f"{source}:{first(d, 'AN', 'ID', 'UT') or i}",
                doi=doi,
                title=first(d, "TI", "T1"),
                abstract=first(d, "AB", "N2"),
                journal=first(d, "JO", "JF", "T2", "JA"),
                year=_year(first(d, "PY", "Y1", "DA", "Y2")),
                authors="; ".join(d.get("AU", []) + d.get("A1", [])),
                pub_types=first(d, "TY"),
                mesh="; ".join(d.get("KW", [])),
                language=first(d, "LA"),  # RIS language tag
            )
        )
    return recs


def parse_scopus_csv(path, source):
    recs = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for i, row in enumerate(csv.DictReader(f)):
            ab = (row.get("Abstract") or "").strip()
            if ab.lower().startswith("[no abstract"):
                ab = ""
            kw = "; ".join(x for x in (row.get("Author Keywords"), row.get("Index Keywords")) if x)
            recs.append(
                blank(
                    source=source,
                    source_id=f"{source}:{row.get('EID') or i}",
                    pmid=row.get("PubMed ID"),
                    doi=clean_doi(row.get("DOI")),
                    title=row.get("Title"),
                    abstract=ab,
                    journal=row.get("Source title"),
                    year=row.get("Year"),
                    authors=(row.get("Authors") or "").strip(),
                    pub_types=row.get("Document Type"),
                    mesh=kw,
                    language=row.get("Language of Original Document"),
                )
            )
    return recs


def parse_wos_tab(path, source):
    """Web of Science 'Tab delimited file' export (header row of two-letter tags)."""
    recs = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        for i, row in enumerate(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE)):
            recs.append(
                blank(
                    source=source,
                    source_id=f"{source}:{row.get('UT') or i}",
                    pmid=row.get("PM"),
                    doi=clean_doi(row.get("DI")),
                    title=row.get("TI"),
                    abstract=row.get("AB"),
                    journal=row.get("SO"),
                    year=row.get("PY"),
                    authors=row.get("AU"),
                    pub_types=row.get("DT"),
                    mesh="; ".join(x for x in (row.get("DE"), row.get("ID")) if x),
                    language=row.get("LA"),
                )
            )
    return recs


# --- WHO ICTRP Search Portal export (XML or CSV) ---------------------------------------------------
# UNVERIFIED: written from the documented ICTRP data set field names WITHOUT a real export file at
# hand. The parser therefore matches field names loosely (case, spaces and underscores ignored) and
# reads nested or flat XML alike. Check it once with a real export of a few records
# (`import --source ictrp file.xml` prints how many records have a title / ID / year).
_ICTRP_KEYS = {
    "trial_id": ("trialid", "trialidentifier"),
    "public_title": ("publictitle",),
    "scientific_title": ("scientifictitle",),
    "register": ("sourceregister", "register"),
    "date": ("dateregistration3", "dateregistration", "registrationdate"),
    "url": ("webaddress", "url"),
    "sponsor": ("primarysponsor",),
    "study_type": ("studytype",),
    "condition": ("condition", "healthcondition", "conditions"),
    "intervention": ("intervention", "interventions"),
    "outcome": ("primaryoutcome",),
}


def _norm_key(k):
    return re.sub(r"[^a-z0-9]", "", (k or "").lower())


def _ictrp_record(flat, source):
    pick = lambda name: next((flat[k] for k in _ICTRP_KEYS[name] if flat.get(k)), "")
    tid, pub, sci = pick("trial_id"), pick("public_title"), pick("scientific_title")
    parts = []
    if sci and sci != pub:
        parts.append(f"Scientific title: {sci}")
    for label, name in (("Condition", "condition"), ("Intervention", "intervention"), ("Primary outcome", "outcome")):
        if pick(name):
            parts.append(f"{label}: {pick(name)}")
    rec = blank(
        source=source,
        source_id=f"{source}:{tid}" if tid else "",
        trial_id=tid,
        title=pub or sci,
        abstract="\n".join(parts),
        journal=pick("register") or "WHO ICTRP",
        year=_year(pick("date")),
        authors=pick("sponsor"),
        pub_types="; ".join(x for x in ("Clinical trial registration", pick("study_type")) if x),
        mesh=pick("condition"),
        oa_pdf_url=pick("url"),
    )
    from lit_search.records import add_flag

    add_flag(rec, "registry_record")
    return rec


def parse_ictrp(path, source):
    text = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    recs = []
    if text.lstrip().startswith("<"):
        root = ET.fromstring(text.encode("utf-8"))
        trials = [e for e in root.iter() if _norm_key(e.tag.rsplit("}", 1)[-1]) == "trial"] or list(root)
        for t in trials:
            flat = {}
            for e in t.iter():
                key, val = _norm_key(e.tag.rsplit("}", 1)[-1]), (e.text or "").strip()
                if val and key not in flat:  # first non-empty value wins (flat or nested layout)
                    flat[key] = val
            recs.append(_ictrp_record(flat, source))
    else:
        for row in csv.DictReader(text.splitlines()):
            recs.append(_ictrp_record({_norm_key(k): (v or "").strip() for k, v in row.items() if k}, source))
    recs = [r for r in recs if r["title"] or r["trial_id"]]
    if not recs:
        raise ValueError(f"{path}: no trial records recognised (expected an ICTRP XML or CSV export)")
    return recs


def parse_export(path, source):
    """Detect the format from the first lines and parse."""
    head = Path(path).read_text(encoding="utf-8-sig", errors="replace")[:4000]
    first_line = head.splitlines()[0] if head else ""
    if re.search(r"^TY  - ", head, re.M):
        return parse_ris(path, source)
    if source == "ictrp" or re.search(r"<Trials?[\s>_]|TrialID", head[:1500]):
        return parse_ictrp(path, source)
    if "\t" in first_line and re.search(r"\bTI\b", first_line):
        return parse_wos_tab(path, source)
    if "," in first_line and "Title" in first_line:
        return parse_scopus_csv(path, source)
    raise ValueError(f"{path}: unrecognised format. Use RIS, Scopus CSV or WoS tab-delimited.")
