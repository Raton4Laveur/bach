"""Deduplicate records from all sources into one row per paper.

v1 problems (verified with small checks, see docs/DECISIONS.md): bare `doi.org/...` DOIs, int vs
text PMIDs and `pmc123` vs `PMC123` never matched; title matching was exact, so a changed
subtitle or `randomised`/`randomized` created a duplicate; nothing stopped one wrong PMID from
chaining two different papers into one row; a protocol and its results paper with the same title
were merged; correction notices stayed in the table.

How it works now
  1. Normalise DOI / PMID / PMCID (records.clean_*).
  2. Strong keys (DOI, PMID, PMCID) join records. If the other strong IDs of the two groups
     disagree (two different DOIs, say) the join is refused unless the titles are near-identical.
  3. Titles join records that share no strong ID: equal normalised title, or very similar
     (difflib ratio >= TITLE_SIM). Never across a strong-ID conflict, never with years more than
     one apart (two for preprints), never protocol vs results.
  4. One merged row per group: fields come from the highest-priority source that has them and the
     longest abstract wins. `language` is carried along as data and never used to filter.
"""

import re
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher

from lit_search.config import PRIORITY
from lit_search.records import FIELDS, add_flag, clean_doi, clean_pmcid, clean_pmid, clean_trial_id

STRONG = ("doi", "pmid", "pmcid", "trial_id")
TITLE_SIM = 0.93
MIN_TITLE_CHARS = 25  # shorter normalised titles are too generic to match on
PREFIX = 24

_NOTICE_TITLE = re.compile(
    r"^\W*(?:(?:publisher|author|authors)\s+)?(?:correction|corrections|erratum|errata|corrigendum|"
    r"corrigenda|addendum)\s*(?:[:\-\u2013\u2014]|to\b|$)"
    r"|^\W*(?:retraction(?:\s+(?:note|notice|statement|of))?|notice\s+of\s+retraction|"
    r"expression\s+of\s+concern|withdrawal\s+notice)\b",
    re.I,
)
_NOTICE_TYPE = re.compile(r"\b(published erratum|erratum|retraction of publication|corrigendum)\b", re.I)
_RETRACTED = re.compile(r"^\W*(?:retracted\s*[:\]\)]|\[retracted\]|\(retracted\))", re.I)
_PROTOCOL = re.compile(r"\b(protocol|rationale and design|design and rationale)\b", re.I)


def norm_title(t):
    """Lower case, accents and punctuation removed, leading article dropped, no spaces."""
    t = unicodedata.normalize("NFKD", str(t or "")).lower()
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"^\W*(?:the|a|an)\s+", "", t)
    return re.sub(r"[^a-z0-9]+", "", t)


def is_notice(rec):
    """Correction / erratum / retraction notice etc.: not a study, moved out of the table."""
    return bool(
        _NOTICE_TITLE.search(rec.get("title") or "") or _NOTICE_TYPE.search(rec.get("pub_types") or "")
    )


def is_preprint(rec):
    srcs = (rec.get("sources") or rec.get("source") or "").lower()
    return "preprint" in str(rec.get("pub_types") or "").lower() or "osf" in srcs.split("; ") or srcs == "osf"


def year_of(rec):
    m = re.match(r"\s*(\d{4})", str(rec.get("year") or ""))
    return int(m.group(1)) if m else None


def title_sim(a, b):
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    if len(short) >= 30 and long_.startswith(short):
        return 0.95  # one source dropped the subtitle
    sm = SequenceMatcher(None, a, b, autojunk=False)
    if sm.real_quick_ratio() < TITLE_SIM or sm.quick_ratio() < TITLE_SIM:
        return sm.real_quick_ratio() if sm.real_quick_ratio() < TITLE_SIM else sm.quick_ratio()
    return sm.ratio()


class _Groups:
    def __init__(self, recs):
        self.recs = recs
        self.parent = list(range(len(recs)))
        self.ids = [{k: ({r[k]} if r[k] else set()) for k in STRONG} for r in recs]
        self.years = [{y} if (y := year_of(r)) else set() for r in recs]
        self.pre = [is_preprint(r) for r in recs]
        self.nt = [norm_title(r["title"]) for r in recs]
        self.protocol = [bool(_PROTOCOL.search(r["title"] or "")) for r in recs]
        self.via = {"doi": 0, "pmid": 0, "pmcid": 0, "trial_id": 0, "title": 0}
        self.conflicts = []

    def find(self, i):
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def _id_conflict(self, ra, rb, skip):
        for k in STRONG:
            if k == skip:
                continue
            a, b = self.ids[ra][k], self.ids[rb][k]
            if a and b and not (a & b):
                if k == "doi" and (self.pre[ra] or self.pre[rb]):
                    continue  # preprint and journal version legitimately have different DOIs
                return k
        return None

    def _years_ok(self, ra, rb):
        a, b = self.years[ra], self.years[rb]
        if not a or not b:
            return True
        tol = 2 if (self.pre[ra] or self.pre[rb]) else 1
        return min(abs(x - y) for x in a for y in b) <= tol

    def _join(self, ra, rb, via):
        self.parent[max(ra, rb)] = min(ra, rb)
        keep, gone = min(ra, rb), max(ra, rb)
        for k in STRONG:
            self.ids[keep][k] |= self.ids[gone][k]
        self.years[keep] |= self.years[gone]
        self.pre[keep] = self.pre[keep] or self.pre[gone]
        self.protocol[keep] = self.protocol[keep] and self.protocol[gone]
        self.via[via] += 1

    def try_strong(self, a, b, kind):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        bad = self._id_conflict(ra, rb, kind)
        if bad and title_sim(self.nt[a], self.nt[b]) < 0.85:
            self.conflicts.append(
                {
                    "joined_on": kind,
                    "conflicting": bad,
                    "a": self.recs[a].get("source_id") or self.recs[a].get("source"),
                    "b": self.recs[b].get("source_id") or self.recs[b].get("source"),
                }
            )
            return
        self._join(ra, rb, kind)

    def try_title(self, a, b, sim):
        ra, rb = self.find(a), self.find(b)
        if ra == rb or sim < TITLE_SIM:
            return
        if self._id_conflict(ra, rb, None) or not self._years_ok(ra, rb):
            return
        if self.protocol[a] != self.protocol[b]:
            return
        self._join(ra, rb, "title")


def _prep(r):
    r = dict(r)
    for k in FIELDS:
        if r.get(k) is None:
            r[k] = ""
    r["doi"], r["pmid"], r["pmcid"] = clean_doi(r["doi"]), clean_pmid(r["pmid"]), clean_pmcid(r["pmcid"])
    r["trial_id"] = clean_trial_id(r["trial_id"])
    for k in FIELDS:
        if k not in ("year",) and not isinstance(r[k], str):
            r[k] = str(r[k])
    return r


def merge(by_source, stats=None):
    """by_source: {source: [record, ...]} -> list of merged records (one per paper).

    If `stats` is a dict it is filled with how the groups were formed and which joins were
    refused because of conflicting identifiers.
    """
    order = [s for s in PRIORITY if s in by_source] + [s for s in by_source if s not in PRIORITY]
    recs = [_prep(r) for s in order for r in by_source[s]]
    g = _Groups(recs)

    # 1) strong identifiers
    seen = {}
    for i, r in enumerate(recs):
        for k in STRONG:
            if not r[k]:
                continue
            key = (k, r[k])
            if key in seen:
                g.try_strong(seen[key], i, k)
            else:
                seen[key] = i

    # 2) titles: identical first, then near-identical inside a short prefix block
    by_full, by_prefix = {}, {}
    for i, nt in enumerate(g.nt):
        if len(nt) >= MIN_TITLE_CHARS:
            by_full.setdefault(nt, []).append(i)
            by_prefix.setdefault(nt[:PREFIX], []).append(i)
    for idxs in by_full.values():
        for j in idxs[1:]:
            for i in idxs[: idxs.index(j)]:
                if g.find(i) != g.find(j):
                    g.try_title(i, j, 1.0)
    for idxs in by_prefix.values():
        if len(idxs) < 2 or len(idxs) > 300:  # huge generic prefixes: exact matches only
            continue
        for x in range(len(idxs)):
            for y in range(x + 1, len(idxs)):
                a, b = idxs[x], idxs[y]
                if g.find(a) != g.find(b):
                    g.try_title(a, b, title_sim(g.nt[a], g.nt[b]))

    groups = {}
    for i in range(len(recs)):
        groups.setdefault(g.find(i), []).append(i)

    this_year = datetime.now().year
    merged = []
    for idxs in groups.values():
        grp = [recs[i] for i in sorted(idxs)]
        m = dict(grp[0])
        for o in grp[1:]:
            for f in FIELDS:
                if not m[f] and o[f]:
                    m[f] = o[f]
        m["abstract"] = max((o["abstract"] for o in grp), key=len)
        m["sources"] = "; ".join(dict.fromkeys(o["source"] for o in grp))
        m["source_id"] = "; ".join(o["source_id"] for o in grp if o["source_id"])
        m["source"] = ""

        # `language` is passed through untouched (first non-empty value): v3 has no language filter
        flags = []
        for o in grp:
            flags += [f.strip() for f in o["flags"].split(";") if f.strip()]
        m["flags"] = "; ".join(dict.fromkeys(flags))
        y = year_of(m)
        if y is None:
            add_flag(m, "no_year")
        elif not 1900 <= y <= this_year + 1:
            add_flag(m, "year_suspect")
        pre = [is_preprint(o) for o in grp]
        if any(pre) and not all(pre):
            add_flag(m, "preprint_linked")
        if _RETRACTED.search(m["title"] or "") or "retracted publication" in m["pub_types"].lower():
            add_flag(m, "retracted")
        merged.append(m)

    if stats is not None:
        stats.update(joined_by=dict(g.via), refused_joins=len(g.conflicts), refused_examples=g.conflicts[:20])
    return merged
