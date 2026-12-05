import xml.etree.ElementTree as ET

from lit_search import config, query
from lit_search.http import Client

EPMC_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


def _counters():
    config.require_email()
    pm = Client("pubmed", 9.0 if config.NCBI_KEY else 2.8)
    ep = Client("epmc", 4.0)

    def pm_count(q):
        d = dict(db="pubmed", term=q, retmax=0, tool=config.TOOL, email=config.EMAIL)
        if config.NCBI_KEY:
            d["api_key"] = config.NCBI_KEY
        # count only (no WebEnv): safe to cache
        return int(ET.fromstring(pm.request("POST", config.PM_BASE + "esearch.fcgi", data=d, cache=True).content).findtext("Count"))

    def ep_count(q):
        p = {"query": q, "format": "json", "pageSize": 1, "resultType": "lite"}
        return ep.request("GET", EPMC_URL, params=p).json().get("hitCount", 0)

    def safe(fn, q):
        try:
            return fn(q)
        except Exception as e:
            print(f"Warning: query failed ({str(e)[:80]})")
            return None

    return pm_count, ep_count, safe


def block_combos(names):
    """Single blocks, then cumulative (1, 1+2, ...), then leave-one-out: shows which block costs recall."""
    combos = [(n,) for n in names]
    combos += [tuple(names[: i + 1]) for i in range(1, len(names))]
    if len(names) > 2:
        combos += [tuple(n for n in names if n != skip) for skip in names]
    seen, out = set(), []
    for c in combos:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def run_blocks():
    """Hit counts per concept block combination (PubMed and Europe PMC, full term lists, no budget)."""
    pm_count, ep_count, safe = _counters()
    names = query.block_names()
    print(f"terms: {query.terms_snapshot()['status']}")
    print(f"{'blocks':<52}{'pubmed':>10}{'epmc':>10}")
    for which in block_combos(names):
        a = safe(pm_count, query.q_pubmed(query.plan_for("pubmed", None, list(which))))
        b = safe(ep_count, query.q_epmc(query.plan_for("epmc", None, list(which))))
        label = "+".join(which)
        label = label if len(label) < 50 else label[:47] + "..."
        print(f"{label:<52}{a if a is not None else '-':>10}{b if b is not None else '-':>10}")
    print("\nEurope PMC contains PubMed, so its count should be >= PubMed's (roughly). The leave-one-out rows show\nhow many hits each block removes: a block that removes almost nothing adds little, one that removes most is strict.\nFor the middle path between AND and OR (a paper must match at least k blocks) run:  python run.py calibrate")


def run_terms():
    """Per-term hit counts (PubMed [tiab] vs Europe PMC TITLE_ABS) for every term in use."""
    pm_count, ep_count, safe = _counters()
    print(f"{'block':<14}{'term':<26}{'origin':<7}{'pubmed':>9}{'epmc':>10}")
    for b, ts in query.get_blocks().items():
        for t in ts:
            wild = query.WILDCARD["pubmed"] and t.origin == "seed" and len(t.text) >= config.MIN_WILDCARD_STEM and " " not in t.text
            pm_q = f"{t.text}*[tiab]" if wild else f'"{t.text}"[tiab]'
            ep_q = f"TITLE_ABS:{t.text}*" if wild else f'TITLE_ABS:"{t.text}"'
            print(f"{b:<14}{t.text:<26}{t.origin:<7}{str(safe(pm_count, pm_q)):>9}{str(safe(ep_count, ep_q)):>10}")
