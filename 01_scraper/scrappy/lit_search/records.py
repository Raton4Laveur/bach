import re
from urllib.parse import unquote

# New columns are only ever APPENDED, so CSVs written by v1 stay readable.
FIELDS = [
    "source",
    "sources",
    "source_id",
    "pmid",
    "pmcid",
    "doi",
    "title",
    "abstract",
    "journal",
    "year",
    "authors",
    "pub_types",
    "mesh",
    "oa_pdf_url",
    "language",  # passed through as the source gave it; v3 never filters on it
    "flags",  # semicolon-separated review flags, e.g. "year_suspect; preprint_linked"
    "trial_id",  # registry number (NCT..., ISRCTN..., DRKS...): only for trial-register records
]

_DOI_START = re.compile(r"10\.\d+/", re.I)


def clean_doi(x):
    """Canonical DOI: lower case, no URL/'doi:' prefix, no whitespace, no trailing punctuation."""
    x = str(x or "").strip()
    if not x:
        return ""
    if "%" in x:
        x = unquote(x)
    x = re.sub(r"\s+", "", x).lower()
    m = _DOI_START.search(x)
    if not m:
        return ""  # not a DOI at all (e.g. a bare word): never use it as a matching key
    x = x[m.start():]
    x = x.rstrip(".,;:\"'>")
    while x.endswith(")") and x.count(")") > x.count("("):
        x = x[:-1].rstrip(".,;:")
    return x


def clean_pmid(x):
    """PubMed ID as digits only ('PMID: 123 ' -> '123'); '' if there is none."""
    m = re.search(r"\d+", str(x or ""))
    return str(int(m.group(0))) if m else ""


def clean_pmcid(x):
    """'pmc123 ' / '123' / 'PMC123' -> 'PMC123'; '' if there is none."""
    m = re.search(r"(\d+)", str(x or ""))
    return f"PMC{m.group(1)}" if m else ""


def clean_trial_id(x):
    """Registry number, upper case, no spaces: 'nct 01234567' -> 'NCT01234567'. '' if none.

    A register record is NOT a paper: its linked publications are never put in `pmid`, because one
    trial can list several papers and the dedupe would chain them into one row.
    """
    x = re.sub(r"\s+", "", str(x or "")).upper()
    m = re.search(r"NCT\d{8}", x)
    return m.group(0) if m else x.strip(".,;:")


def blank(**kw):
    d = {f: "" for f in FIELDS}
    d.update({k: ("" if v is None else v) for k, v in kw.items()})
    # identifiers are the dedupe keys: normalise them once, here, for every source
    d["doi"] = clean_doi(d["doi"])
    d["pmid"] = clean_pmid(d["pmid"])
    d["pmcid"] = clean_pmcid(d["pmcid"])
    d["trial_id"] = clean_trial_id(d["trial_id"])
    return d


def strip_tags(s):
    return re.sub(r"<[^>]+>", "", s or "").strip()


def text_of(el):
    return "".join(el.itertext()).strip() if el is not None else ""


def add_flag(rec, flag):
    """Append one review flag to a record (no duplicates)."""
    cur = [f.strip() for f in (rec.get("flags") or "").split(";") if f.strip()]
    if flag not in cur:
        cur.append(flag)
    rec["flags"] = "; ".join(cur)


def has_flag(rec, flag):
    return flag in [f.strip() for f in (rec.get("flags") or "").split(";")]


def drop_flag(rec, flag):
    cur = [f.strip() for f in (rec.get("flags") or "").split(";") if f.strip() and f.strip() != flag]
    rec["flags"] = "; ".join(cur)
