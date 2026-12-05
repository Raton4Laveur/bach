"""Every database's query, rendered from ONE set of ranked terms (plan v3).

There is no vocabulary in this file. The terms come from  seeds.py (the few words you edit) ->
expand.py (Datamuse: word forms, synonyms, ranked, cached)  and are fitted to each source by
queryplan.py. This module only knows each database's SYNTAX:

  wildcard sources   seed words get a trailing * (online*, couple*) and Datamuse word forms are not
                     needed: PubMed, Europe PMC, Scopus, Web of Science, Ovid, EBSCO, Embase, CENTRAL
  no-wildcard        seed words, their word forms and synonyms are spelled out as quoted phrases:
                     OpenAlex, OpenAIRE, DOAJ (wildcards forbidden by DOAJ), ClinicalTrials.gov, ICTRP
"""

import contextlib
import itertools
import math
import re
import threading

from lit_search import config, expand, seeds
from lit_search.queryplan import Plan, build_plan, count_ops, learned_limit

_BLOCKS = None
_STATUS = ""
_LOCAL = threading.local()  # blocks of the combination THIS thread is searching (sources run in parallel)
_K_OVERRIDE = None

WILDCARD = {
    "pubmed": True, "epmc": True, "scopus": True, "wos": True, "ovid": True, "ebsco": True,
    "embase": True, "central": True,
    "openalex": False, "openaire": False, "doaj": False, "ctgov": False, "ictrp": False,
}


def all_blocks():
    """{block: [Term]} for ALL blocks of the current seeds; fetched/cached on first use."""
    global _BLOCKS, _STATUS
    if _BLOCKS is None:
        ex = expand.ensure()
        _BLOCKS, _STATUS = expand.to_terms(ex["blocks"]), ex["status"]
    return _BLOCKS


def get_blocks():
    """The blocks the CURRENT search uses: a combination's subset inside use_blocks(), else all."""
    local = getattr(_LOCAL, "blocks", None)
    return local if local is not None else all_blocks()


@contextlib.contextmanager
def use_blocks(blocks):
    """Make get_blocks() return `blocks` for this thread only (so parallel sources do not interfere)."""
    prev = getattr(_LOCAL, "blocks", None)
    _LOCAL.blocks = blocks
    try:
        yield
    finally:
        _LOCAL.blocks = prev


def set_min_blocks(k):
    """Override min_blocks (tests, experiments). None = read it from search_seeds.json again."""
    global _K_OVERRIDE
    _K_OVERRIDE = k


def min_blocks():
    """How many blocks a paper must match: override, else search_seeds.json, else (auto) the
    calibrated value, else half of the blocks. Always between 1 and the number of blocks."""
    n = len(all_blocks())
    k = _K_OVERRIDE if _K_OVERRIDE is not None else seeds.load()["min_blocks"]
    if k == "auto":
        from lit_search import calibrate

        k = calibrate.cached_k() or math.ceil(n / 2)
    return max(1, min(int(k), n))


def threshold_combos(k=None):
    """All block combinations of size k; a paper that matches ANY of them qualifies, which is exactly
    "matches at least k blocks". Blocks listed as `required` are in every combination. Each combination
    keeps the priority order of the seeds file. k = number of blocks gives one combination (strict AND)."""
    names = list(all_blocks())
    req = [r for r in seeds.load()["required"] if r in names]
    k = max(len(req), min(k if k is not None else min_blocks(), len(names)))
    rest = [b for b in names if b not in req]
    keep = set(req)
    combos = [tuple(b for b in names if b in keep | set(c)) for c in itertools.combinations(rest, k - len(req))]
    if len(combos) > config.MAX_COMBOS:
        raise ValueError(f"{len(combos)} block combinations (limit {config.MAX_COMBOS}): raise min_blocks or add required blocks")
    return combos


def satisfies_threshold(matched):
    """matched = names of the blocks a record matches (local check): at least k, and every required one."""
    req = [r for r in seeds.load()["required"] if r in all_blocks()]
    k = max(len(req), min_blocks())
    return len(set(matched)) >= k and all(r in matched for r in req)


def threshold_info():
    k = min_blocks()
    combos = threshold_combos(k)
    return {"min_blocks": k, "of_blocks": len(all_blocks()), "required": seeds.load()["required"],
            "combinations": len(combos), "combos": ["+".join(c) for c in combos]}


def set_blocks(blocks, status="set by caller"):
    """Use these blocks instead of seeds + Datamuse (tests, experiments)."""
    global _BLOCKS, _STATUS
    _BLOCKS, _STATUS = blocks, status


def reload_terms():
    """Forget the loaded terms: the next call re-reads seeds and the cache."""
    global _BLOCKS, _STATUS
    _BLOCKS, _STATUS = None, ""


def block_names():
    return list(all_blocks())


def plan_for(source, budget="auto", which=None):
    """The Plan sent to `source`. budget='auto': learned limit, else config.QUERY_BUDGET, else all."""
    blocks = all_blocks() if which else get_blocks()
    if which:
        blocks = {b: blocks[b] for b in which}
    if budget == "auto":
        budget = learned_limit(source)
        if budget is None:
            budget = config.QUERY_BUDGET.get(source)
    return build_plan(blocks, budget, WILDCARD.get(source, False))


# --- term formatting -----------------------------------------------------------------------------------
def _fmt(term, wildcard, q='"'):
    t = term.text
    if wildcard and term.origin == "seed" and not re.search(r"[\s\-]", t) and len(t) >= config.MIN_WILDCARD_STEM:
        return t + "*"
    return f"{q}{t}{q}"


def _blocks(plan, source, each, block_wrap="({})", joiner=" OR "):
    w = WILDCARD.get(source, False)
    return [block_wrap.format(joiner.join(each(_fmt(t, w)) for t in ts)) for ts in plan.blocks.values()]


def _plan(source, plan):
    return plan or plan_for(source, budget=None)


# --- API sources -------------------------------------------------------------------------------------------
def q_pubmed(plan=None):
    p = _plan("pubmed", plan)
    return " AND ".join(_blocks(p, "pubmed", lambda x: f"{x}[tiab]"))


def q_epmc(plan=None):
    p = _plan("epmc", plan)
    return " AND ".join(_blocks(p, "epmc", lambda x: f"TITLE_ABS:{x}"))


def q_scopus(plan=None):
    p = _plan("scopus", plan)
    return "TITLE-ABS-KEY(" + " AND ".join(_blocks(p, "scopus", lambda x: x)) + ")"


def q_openalex(plan=None):
    p = _plan("openalex", plan)
    return " AND ".join(_blocks(p, "openalex", lambda x: x))


def q_ctgov(plan=None):
    """ClinicalTrials.gov `query.term` (Essie syntax): quoted phrases, upper-case AND / OR."""
    p = _plan("ctgov", plan)
    return " AND ".join(_blocks(p, "ctgov", lambda x: x))


def q_doaj(plan=None):
    """DOAJ forbids wildcards, fuzzy and proximity. Unfielded (DOAJ searches all fields), quoted words;
    the title/abstract check is repeated locally."""
    p = _plan("doaj", plan)
    return " AND ".join(_blocks(p, "doaj", lambda x: x))


def q_openaire(plan=None):
    """OpenAIRE `search=`: AND / OR / NOT, parentheses and quotes are documented."""
    p = _plan("openaire", plan)
    return " AND ".join(_blocks(p, "openaire", lambda x: x))


# --- databases searched by hand / by the portal driver ----------------------------------------------------------
def q_wos(plan=None):
    return "TS=(" + " AND ".join(_blocks(_plan("wos", plan), "wos", lambda x: x)) + ")"


def q_ovid(plan=None):
    """Ovid history lines: one line per block, one line per combination, a final OR of the combinations."""
    p = _plan("ovid", plan)
    lines = [f"{i}. ({' or '.join(_fmt(t, True) for t in ts)}).ti,ab." for i, ts in enumerate(p.blocks.values(), 1)]
    n = len(lines)
    pos = {b: i for i, b in enumerate(p.blocks, 1)}
    combos = [c for c in threshold_combos() if all(b in pos for b in c)] or [tuple(p.blocks)]
    out = list(lines)
    first = n + 1
    for c in combos:
        out.append(f"{len(out) + 1}. " + " and ".join(str(pos[b]) for b in c))
    if len(combos) > 1:
        out.append(f"{len(out) + 1}. " + " or ".join(str(i) for i in range(first, first + len(combos))))
    return "\n".join(out)


def q_ebsco(plan=None):
    p = _plan("ebsco", plan)
    out = []
    for ts in p.blocks.values():
        inner = " OR ".join(_fmt(t, True) for t in ts)
        out.append(f"(TI ({inner}) OR AB ({inner}))")
    return " AND ".join(out)


def q_embase_com(plan=None):
    p = _plan("embase", plan)
    return " AND ".join(
        "(" + " OR ".join((f"{_fmt(t, True, chr(39))}:ti,ab") for t in ts) + ")" for ts in p.blocks.values()
    )


def q_central(plan=None):
    """Cochrane Library advanced search: (a OR b):ti,ab,kw.  UNVERIFIED syntax, check the hit count."""
    p = _plan("central", plan)
    return " AND ".join(f"({' OR '.join(_fmt(t, True) for t in ts)}):ti,ab,kw" for ts in p.blocks.values())


def q_ictrp(plan=None):
    """WHO ICTRP: explicit words (the portal expands synonyms itself and is sensitive to punctuation)."""
    return " AND ".join(_blocks(_plan("ictrp", plan), "ictrp", lambda x: x))


# file -> (planning key, renderer): the databases a person (or `portal`) searches, one query per combination
_MANUAL = {
    "scopus.txt": ("scopus", q_scopus), "wos.txt": ("wos", q_wos), "ebsco_psycinfo.txt": ("ebsco", q_ebsco),
    "ebsco_cinahl.txt": ("ebsco", q_ebsco), "embase_com.txt": ("embase", q_embase_com),
    "central.txt": ("central", q_central), "ictrp.txt": ("ictrp", q_ictrp),
}
_LABELS = {
    "scopus.txt": "Scopus (Advanced search; the API adapter sends the same terms)",
    "wos.txt": "Web of Science Core Collection (Advanced search)",
    "ovid.txt": "PsycINFO or Embase via Ovid (run line by line)",
    "ebsco_psycinfo.txt": "PsycINFO via EBSCO",
    "ebsco_cinahl.txt": "CINAHL via EBSCO (add the CINAHL headings yourself)",
    "embase_com.txt": "Embase.com",
    "central.txt": "Cochrane Library / CENTRAL (advanced search)",
    "ictrp.txt": "WHO ICTRP Search Portal (advanced search; export results as XML or CSV)",
}


def _variants(source, render, budget=None):
    return [("+".join(c), render(plan_for(source, budget, list(c)))) for c in threshold_combos()]


def _joined(variants):
    if len(variants) == 1:
        return variants[0][1]
    return "\n\n".join(f"# combination {i}/{len(variants)}: {label}\n{q}" for i, (label, q) in enumerate(variants, 1))


def manual_variants(fname):
    """[(combination label, query text)] for one manual database: `portal` runs them one after the other."""
    if fname == "ovid.txt":
        return [("all combinations (history lines)", q_ovid())]
    key, fn = _MANUAL[fname]
    return _variants(key, fn)


def manual_queries():
    """(file, label, text) for databases searched by hand or by `portal`."""
    out = []
    for fname in ("scopus.txt", "wos.txt", "ovid.txt", "ebsco_psycinfo.txt", "ebsco_cinahl.txt", "embase_com.txt", "central.txt", "ictrp.txt"):
        out.append((fname, _LABELS[fname], _joined(manual_variants(fname))))
    return out


def api_queries():
    """(file, label, text): the FIRST query each API source is sent for every combination of blocks
    (the accepted size is learned while searching)."""
    spec = [("pubmed.txt", "PubMed", "pubmed", q_pubmed), ("epmc.txt", "Europe PMC", "epmc", q_epmc),
            ("doaj.txt", "DOAJ", "doaj", q_doaj), ("openaire.txt", "OpenAIRE", "openaire", q_openaire),
            ("openalex.txt", "OpenAlex", "openalex", q_openalex), ("ctgov.txt", "ClinicalTrials.gov (query.term, Essie syntax)", "ctgov", q_ctgov)]
    return [(f, label, _api_text(src, fn)) for f, label, src, fn in spec]


def _api_text(source, render, show=8):
    """What a source is sent: one query per combination, or (operator limit) the BATCHES it is split into."""
    from lit_search.queryplan import build_units

    limit = learned_limit(source)
    limit = limit if limit is not None else config.QUERY_BUDGET.get(source)
    if limit is None:
        return _joined(_variants(source, render, "auto"))
    combos = threshold_combos()
    units, info = build_units(combos, all_blocks(), limit, WILDCARD.get(source, False))
    head = (f"# operator limit {limit}: {len(combos)} combination(s) are sent as {len(units)} batches"
            f"{' (lowest-ranked synonyms trimmed to ' + str(info['terms_per_block']) + ' per block)' if info['trimmed'] else ''};\n"
            f"# the union of the batches is the full query. First {min(show, len(units))}:")
    body = [f"# batch {i}: {u.label}\n{render(build_plan(u.blocks, None, WILDCARD.get(source, False)))}" for i, u in enumerate(units[:show], 1)]
    return "\n\n".join([head] + body + ([f"# ... {len(units) - show} more batches"] if len(units) > show else []))


def operator_report():
    """Boolean operators of the FIRST query each API source is sent (first combination of blocks)."""
    first = list(threshold_combos()[0])
    return {s: plan_for(s, "auto", first).ops for s in ("pubmed", "epmc", "scopus", "openalex", "ctgov", "doaj", "openaire")}


def terms_snapshot():
    """The terms in force, for search_log.json / PRISMA-S."""
    all_blocks()
    return {
        "status": _STATUS,
        "seeds": seeds.load(),
        "blocks": {b: [t.text for t in ts] for b, ts in all_blocks().items()},
        "threshold": threshold_info(),
    }
