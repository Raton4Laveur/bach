"""Pick `min_blocks` so the first-step collection lands inside the wanted size (seeds `target`).

"A paper must match at least k of the n blocks" gives a dial between AND (k = n: too few results) and
OR (k = 1: far too many). Which k hits 100,000 to 1,000,000 citations depends on the terms, so it is
MEASURED instead of guessed:

  1. every combination of k blocks is counted in PubMed (one esearch each, kept in PubMed's history),
  2. the union over the combinations of one k is counted exactly with a history query ("#1 OR #2 ...").
     UNVERIFIED against the live service; if it fails the count is estimated from the bounds
     (largest single combination .. sum of all) and labelled "estimate",
  3. the total after merging ALL sources is estimated as  PubMed count x config.CALIBRATION_FACTOR
     (a judgement call: OpenAlex, OpenAIRE and Scopus add non-MEDLINE works),
  4. choose_k() takes the STRICTEST k whose estimate is inside the target.

The result is cached for the current terms (01_search/terms/threshold.json).
"""

import hashlib
import json
import math
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

from lit_search import config, query, seeds
from lit_search.http import Client, log


def cache_path():
    return config.SEARCH_DIR / "terms" / "threshold.json"


def fingerprint():
    blocks = {b: [t.text for t in ts] for b, ts in query.all_blocks().items()}
    s = seeds.load()
    raw = json.dumps([blocks, s["required"], s["target"], config.CALIBRATION_FACTOR], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def cached_k():
    """The calibrated k for the CURRENT terms, or None (never calls the network)."""
    try:
        c = json.loads(cache_path().read_text(encoding="utf-8"))
        return int(c["chosen"]) if c.get("fingerprint") == fingerprint() else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def choose_k(estimates, lo, hi):
    """estimates {k: expected total}. The strictest (largest) k inside [lo, hi]; if none is inside,
    the neighbour closer to the target on a log scale. Returns (k, explanation)."""
    inside = [k for k, v in estimates.items() if lo <= v <= hi]
    if inside:
        return max(inside), "strictest k inside the target"
    below = {k: v for k, v in estimates.items() if v < lo}
    above = {k: v for k, v in estimates.items() if v > hi}
    if not above:
        return min(estimates), "even the widest k computed stays BELOW the target: add seed words or lower the target"
    if not below:
        return max(estimates), "even the strictest k is ABOVE the target: use required blocks or a higher target"
    kb, ka = min(below), max(above)  # neighbours: kb is just under the target, ka just over it
    d_below = math.log(lo / max(estimates[kb], 1))
    d_above = math.log(estimates[ka] / hi)
    if d_below <= d_above:
        return kb, f"no k is inside the target; k={kb} is closer (just under {lo:,})"
    return ka, f"no k is inside the target; k={ka} is closer (just over {hi:,})"


def pubmed_counts(ks, stop_above=None, client=None):
    """{k: (pubmed_count, method)} for k in `ks` (largest first); stops once a count exceeds stop_above."""
    config.require_email()
    c = client or Client("pubmed", 9.0 if config.NCBI_KEY else 2.8)
    state = {"web": None}

    def esearch(term):
        d = dict(db="pubmed", term=term, retmax=0, usehistory="y", tool=config.TOOL, email=config.EMAIL)
        if config.NCBI_KEY:
            d["api_key"] = config.NCBI_KEY
        if state["web"]:
            d["WebEnv"] = state["web"]
        root = ET.fromstring(c.request("POST", config.PM_BASE + "esearch.fcgi", data=d).content)
        if root.findtext("ERROR"):
            raise RuntimeError(root.findtext("ERROR"))
        state["web"] = root.findtext("WebEnv") or state["web"]
        return int(root.findtext("Count")), int(root.findtext("QueryKey") or 0)

    keys, out = {}, {}
    for k in sorted(ks, reverse=True):
        combos = query.threshold_combos(k)
        for combo in combos:
            if combo not in keys:
                n, qk = esearch(query.q_pubmed(query.plan_for("pubmed", None, list(combo))))
                keys[combo] = (qk, n)
        if len(combos) == 1:
            out[k] = (keys[combos[0]][1], "exact")
        else:
            try:
                n, _ = esearch(" OR ".join(f"#{keys[cb][0]}" for cb in combos))
                out[k] = (n, "exact (history union)")
            except Exception as e:
                low = max(keys[cb][1] for cb in combos)
                up = sum(keys[cb][1] for cb in combos)
                log("calibrate", f"history union failed for k={k} ({str(e)[:80]}): estimating from bounds")
                out[k] = (int(math.sqrt(max(low, 1) * max(up, 1))), f"estimate (between {low:,} and {up:,})")
        if stop_above is not None and out[k][0] > stop_above:
            break  # counts only grow as k falls: no need to look at smaller k
    return out


def run(client=None):
    """Measure, choose and cache. Returns the result dict."""
    s = seeds.load()
    lo, hi = s["target"]
    n = len(query.all_blocks())
    ks = range(max(1, len(s["required"])), n + 1)
    raw = pubmed_counts(ks, stop_above=hi / config.CALIBRATION_FACTOR, client=client)
    est = {k: int(v * config.CALIBRATION_FACTOR) for k, (v, _m) in raw.items()}
    k, why = choose_k(est, lo, hi)
    result = {
        "fingerprint": fingerprint(),
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "target": [lo, hi],
        "factor": config.CALIBRATION_FACTOR,
        "counts": {str(kk): {"pubmed": v, "method": m, "estimated_total": est[kk]} for kk, (v, m) in sorted(raw.items(), reverse=True)},
        "chosen": k,
        "why": why,
    }
    cache_path().parent.mkdir(parents=True, exist_ok=True)
    cache_path().write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def report(res, print_fn=print):
    lo, hi = res["target"]
    print_fn(f"Target {lo:,} to {hi:,} citations after merging all sources (estimate = PubMed x {res['factor']}).")
    print_fn(f"{'k (blocks a paper must match)':<32}{'PubMed':>12}{'estimated total':>18}")
    for k, v in res["counts"].items():
        mark = "  <== chosen" if int(k) == res["chosen"] else ""
        print_fn(f"{'at least ' + k + ' of ' + str(len(query.all_blocks())):<32}{v['pubmed']:>12,}{v['estimated_total']:>18,}  ({v['method']}){mark}")
    print_fn(f"min_blocks = {res['chosen']}: {res['why']}.")
    print_fn(f"\nTo use a value for every search (set it to the one you prefer):\n"
             f"    python run.py seeds threshold {res['chosen']}        (or:  python run.py calibrate --apply  to take the chosen one)\n"
             f"or edit \"min_blocks\" in {seeds.path().name}. With \"min_blocks\": \"auto\" each search uses the calibrated value.")


def ensure_k(print_fn=print):
    """The k to use now: the number in search_seeds.json, or (auto) the calibrated one, measuring if needed.
    If PubMed cannot be reached the search still runs, with half of the blocks, and says so."""
    s = seeds.load()
    if s["min_blocks"] != "auto":
        return query.min_blocks()
    k = cached_k()
    if k is None:
        try:
            print_fn("min_blocks = auto: measuring PubMed to size the collection ...")
            res = run()
            report(res, print_fn)
            return res["chosen"]
        except (Exception, SystemExit) as e:  # SystemExit: no CONTACT_EMAIL configured
            log("calibrate", f"WARNING: could not measure ({str(e)[:100]}); using half of the blocks")
            return query.min_blocks()
    return k
