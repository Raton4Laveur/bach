"""Automatic synonym gathering (plan v3, item 4), calibrated in v3.2 with a second run and a round-trip check.

Nothing here is hand-written vocabulary. For every seed word the code asks Datamuse
(https://www.datamuse.com/api, free, no key):

  FIRST RUN    forms  sp=<seed>*      words that start with the seed (couple -> couples, coupled)
               syn    rel_syn=<seed>  WordNet synonyms (many words have none: "online" has none)
               ml     ml=<seed>       "means like", steered by the `topics` hint of search_seeds.json
  SECOND RUN   ml=<c> for the best first-run candidates c: this is how "online" -> "electronic" -> "digital"
  COMPARE      every candidate x is looked up in ITS OWN means-like list (ml=<x>): the score of the ORIGINAL
               SEED in that list is its "back" score. A word that does not point back to the seed ("span" for
               "couple") scores 0 and is rejected.

  combined = sqrt(forward * back)        forward: how strongly the seed leads to x (hop 2: the path product)
                                         back:    how strongly x leads back to the seed
  A candidate is ACCEPTED if  combined >= min_score  and its corpus frequency is inside
  [EXPAND_MIN_FREQ, EXPAND_MAX_FREQ] per million words (forms: >= EXPAND_MIN_FORM_FREQ). Datamuse scores of
  word FORMS are not meaningful ("couples" scores 0.001, "couplet" 0.365), so forms are judged by frequency
  and by the round trip only.

EVERY candidate, accepted or not, with its scores and the reason, is kept in 01_search/terms/expanded.json and
expanded.csv. The cut-off is applied when the terms are READ, so `expand --min-score 0.2` re-filters in a second
without calling Datamuse again. The defaults are starting values chosen without access to live Datamuse data:
look at expanded.csv and tune. search_blocklist.txt (one term per line) vetoes a term for good.
"""

import csv
import json
import math
import re
from datetime import datetime, timedelta, timezone

from lit_search import config, seeds
from lit_search.http import Client, log
from lit_search.queryplan import Term

VERSION = 3  # bump when the algorithm changes: older caches are then ignored
STOP = {"the", "and", "for", "with", "that", "this", "from", "into", "over", "very", "make", "get", "set", "bit"}


def terms_dir():
    return config.SEARCH_DIR / "terms"


def cache_path():
    return terms_dir() / "expanded.json"


def blocklist():
    p = config.PROJECT_ROOT / "search_blocklist.txt"
    if not p.is_file():
        return set()
    return {ln.strip().lower() for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip() and not ln.startswith("#")}


def _clean(word):
    w = (word or "").strip().lower()
    return w if re.fullmatch(r"[a-z][a-z \-]{2,38}[a-z]", w) and w not in STOP else ""


def _freq(tags):
    for t in tags or []:
        if t.startswith("f:"):
            try:
                return float(t[2:])
            except ValueError:
                return None
    return None


class Lookup:
    """Datamuse calls for ONE seed, remembered so no list is fetched twice."""

    def __init__(self, client, topics):
        self.client, self.topics, self.ml_cache = client, ",".join(topics), {}

    def _get(self, params):
        return self.client.request("GET", config.DATAMUSE_BASE, params=params).json()

    def ml(self, word, n=100):
        """{word: (normalised score 0..1, frequency)} of the means-like list of `word` (top = 1.0)."""
        if word not in self.ml_cache:
            p = {"ml": word, "md": "f", "max": n}
            if self.topics:
                p["topics"] = self.topics
            got = self._get(p)
            top = max((g.get("score") or 0 for g in got), default=0) or 1
            self.ml_cache[word] = {_clean(g["word"]) or g["word"].lower(): ((g.get("score") or 0) / top, _freq(g.get("tags"))) for g in got}
        return self.ml_cache[word]

    def syn(self, word, n=40):
        p = {"rel_syn": word, "md": "f", "max": n}
        if self.topics:
            p["topics"] = self.topics
        got = self._get(p)
        top = max((g.get("score") or 0 for g in got), default=0) or 1
        return {g["word"].lower(): ((g.get("score") or 0) / top, _freq(g.get("tags"))) for g in got}

    def forms(self, seed, n=30):
        got = self._get({"sp": seed + "*", "md": "f", "max": n})
        return {g["word"].lower(): (1.0, _freq(g.get("tags"))) for g in got}


def gather(seed, topics, client):
    """All candidates for one seed with their metrics. Nothing is filtered here except obvious non-words."""
    lk = Lookup(client, topics)
    cands = {}

    def add(text, origin, hop, via, fwd, freq):
        t = _clean(text)
        if not t or t == seed:
            return
        cur = cands.get(t)
        if cur is None or fwd > cur["forward"]:
            cands[t] = {"text": t, "origin": origin, "hop": hop, "via": via, "forward": round(fwd, 4), "freq": freq, "source": seed}

    multi = " " in seed or "-" in seed
    if not multi:
        for w, (_s, f) in lk.forms(seed).items():
            if w.startswith(seed) and len(w) <= len(seed) + 3 and " " not in w:
                add(w, "form", 1, seed, 1.0, f)  # morphological link: forward = 1, judged by frequency + round trip
        for w, (s, f) in lk.syn(seed).items():
            add(w, "syn", 1, seed, s, f)
    for w, (s, f) in lk.ml(seed).items():
        if w != seed:
            add(w, "ml", 1, seed, s, f)

    # SECOND RUN: expand from the best first-run candidates (not forms)
    firsts = sorted((c for c in cands.values() if c["origin"] in ("syn", "ml")), key=lambda c: -c["forward"])[: config.EXPAND_SECOND_RUN]
    for src in firsts:
        for w, (s, f) in lk.ml(src["text"]).items():
            if w not in (seed, src["text"]):
                add(w, "ml2", 2, src["text"], src["forward"] * s, f)

    # COMPARE with the original seed: the seed's score in the candidate's own means-like list
    ranked = sorted(cands.values(), key=lambda c: -c["forward"])
    for i, c in enumerate(ranked):
        if i >= config.EXPAND_VALIDATE:
            c["back"], c["note"] = None, "not validated (below the best %d candidates)" % config.EXPAND_VALIDATE
            continue
        back_list = lk.ml(c["text"])
        c["back"] = round(back_list.get(seed, (0.0, None))[0], 4)
    return list(cands.values())


def seed_entry(word, topics, client):
    """Everything Datamuse says about ONE seed word (the unit of the cache)."""
    return {"fetched": datetime.now(timezone.utc).isoformat(timespec="seconds"), "candidates": gather(word, topics, client)}


def assemble(data, entries):
    """{block: [seed dicts + the candidates of every seed word of the block]} from per-seed entries."""
    blocks = {}
    for block, words in data["blocks"].items():
        out = [{"text": w, "origin": "seed", "hop": 0, "via": "", "forward": 1.0, "back": 1.0, "freq": None, "source": w} for w in words]
        for w in words:
            out += entries[w]["candidates"]
        blocks[block] = out
    return blocks


def fetch(data, client=None):
    """Expand every seed. Returns {block: [candidate dicts]} with ALL candidates and their metrics."""
    client = client or Client("datamuse", config.DATAMUSE_RATE)
    words = list(dict.fromkeys(w for ws in data["blocks"].values() for w in ws))
    entries = {w: seed_entry(w, data["topics"], client) for w in words}
    blocks = assemble(data, entries)
    for block, out in blocks.items():
        log("expand", f"{block}: {len(data['blocks'][block])} seed(s), {len(out) - len(data['blocks'][block])} candidates found")
    return blocks


def judge(cand, min_score, veto=frozenset(), all_seeds=frozenset(), own_seeds=frozenset()):
    """(accepted, combined score, reason) for one candidate under the current thresholds."""
    if cand["origin"] == "seed":
        return True, 1.0, "seed"
    t, f = cand["text"], cand.get("freq")
    if t in veto:
        return False, 0.0, "blocklist"
    if t in all_seeds and t not in own_seeds:
        return False, 0.0, "seed of another block"
    back = cand.get("back")
    if back is None:
        return False, 0.0, cand.get("note", "not validated")
    combined = math.sqrt(max(cand["forward"], 0.0) * max(back, 0.0))
    if f is not None:
        floor = config.EXPAND_MIN_FORM_FREQ if cand["origin"] == "form" else config.EXPAND_MIN_FREQ
        if f < floor:
            return False, combined, f"too rare ({f:g} per million)"
        if cand["origin"] != "form" and f > config.EXPAND_MAX_FREQ:
            return False, combined, f"too common ({f:g} per million)"
    if back <= 0:
        return False, combined, "does not point back to the seed"
    if combined < min_score:
        return False, combined, f"score {combined:.2f} below the cut-off {min_score:.2f}"
    return True, combined, "accepted"


def select(blocks, data, min_score=None):
    """Apply the thresholds to the cached candidates. Returns ({block: [accepted dicts, best first]}, {block: [all judged]})."""
    min_score = min_score if min_score is not None else (data.get("min_score") or config.EXPAND_MIN_SCORE)
    veto = blocklist()
    all_seeds = {w for ws in data["blocks"].values() for w in ws}
    accepted, judged = {}, {}
    for block, cands in blocks.items():
        own = set(data["blocks"].get(block, []))
        rows, seen = [], set()
        for c in cands:
            ok, score, why = judge(c, min_score, veto, all_seeds, own)
            row = {**c, "combined": round(score, 4), "accepted": ok, "reason": why}
            if ok and c["text"] in seen:
                row["accepted"], row["reason"] = False, "duplicate"
            if row["accepted"]:
                seen.add(c["text"])
            rows.append(row)
        judged[block] = rows
        seeds_ = [r for r in rows if r["origin"] == "seed" and r["accepted"]]
        forms = sorted((r for r in rows if r["accepted"] and r["origin"] == "form"), key=lambda r: -r["combined"])[: config.EXPAND_MAX_FORMS * max(1, len(own))]
        words = sorted((r for r in rows if r["accepted"] and r["origin"] not in ("seed", "form")), key=lambda r: -r["combined"])[: config.EXPAND_PER_SEED * max(1, len(own))]
        accepted[block] = (seeds_ + forms + words)[: config.MAX_TERMS_PER_BLOCK + len(own)]
    return accepted, judged


def write_csv(judged):
    terms_dir().mkdir(parents=True, exist_ok=True)
    with open(terms_dir() / "expanded.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["block", "term", "origin", "hop", "via", "forward", "back", "combined", "frequency_per_million", "accepted", "reason", "from_seed"])
        for b, rows in judged.items():
            for r in sorted(rows, key=lambda r: (not r["accepted"], -r["combined"])):
                w.writerow([b, r["text"], r["origin"], r["hop"], r["via"], r["forward"], "" if r.get("back") is None else r["back"],
                            r["combined"], "" if r.get("freq") is None else r["freq"], "yes" if r["accepted"] else "no", r["reason"], r.get("source", "")])


def _load_cache(topics):
    """{word: entry} of the still valid per-seed entries (same topics, same algorithm, not expired)."""
    try:
        c = json.loads(cache_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if c.get("version") != VERSION or c.get("topics") != topics:
        return {}
    keep = {}
    for w, e in (c.get("seeds") or {}).items():
        try:
            if datetime.now(timezone.utc) - datetime.fromisoformat(e["fetched"]) < timedelta(days=config.EXPAND_TTL_DAYS):
                keep[w] = e
        except (KeyError, ValueError):
            pass
    return keep


def _save_cache(topics, entries):
    terms_dir().mkdir(parents=True, exist_ok=True)
    tmp = cache_path().with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": VERSION, "topics": topics, "seeds": entries}, indent=1), encoding="utf-8")
    tmp.replace(cache_path())


def ensure(refresh=False, client=None, min_score=None):
    """The accepted terms for the CURRENT seeds.

    The cache is kept PER SEED WORD: adding a block or a seed word asks Datamuse only about the new words;
    removing one needs no request; other blocks are untouched. `refresh` asks again for all of them.
    If Datamuse cannot be reached the search still runs with the seed words only (and says so); words that
    were fetched before the failure stay cached.
    Returns {"blocks": {block: [term dicts]}, "status": str, "min_score": float, "judged": ...}.
    """
    data = seeds.load()
    topics = ",".join(data["topics"])
    words = list(dict.fromkeys(w for ws in data["blocks"].values() for w in ws))
    cached = {} if refresh else _load_cache(topics)
    entries = {w: cached[w] for w in words if w in cached}
    todo = [w for w in words if w not in entries]
    if todo:
        client = client or Client("datamuse", config.DATAMUSE_RATE)
        try:
            for w in todo:
                entries[w] = seed_entry(w, data["topics"], client)
                log("expand", f"{w}: {len(entries[w]['candidates'])} candidates found")
        except Exception as e:
            _save_cache(topics, {**cached, **entries})  # keep what arrived
            log("expand", f"WARNING: Datamuse unavailable ({str(e)[:100]}); using the seed words only")
            return {"blocks": {b: [{"text": w, "origin": "seed", "score": 1.0, "source": w} for w in ws] for b, ws in data["blocks"].items()},
                    "status": "seeds only (Datamuse unavailable)", "min_score": None, "judged": {}}
        _save_cache(topics, {**cached, **entries})
        status = f"fetched now ({len(todo)} new seed word(s), {len(words) - len(todo)} cached)"
    else:
        newest = max((e["fetched"] for e in entries.values()), default="")[:10]
        status = f"cached {newest}"
    raw = assemble(data, entries)
    ms = min_score if min_score is not None else (data.get("min_score") or config.EXPAND_MIN_SCORE)
    accepted, judged = select(raw, data, ms)
    write_csv(judged)
    out = {b: [{"text": r["text"], "origin": r["origin"] if r["origin"] in ("seed", "form") else "syn", "score": r["combined"], "source": r.get("source", ""),
                "forward": r["forward"], "back": r.get("back"), "hop": r["hop"], "via": r.get("via", "")} for r in rows] for b, rows in accepted.items()}
    return {"blocks": out, "status": f"{status}, min_score {ms:g}", "min_score": ms, "judged": judged}


def to_terms(blocks):
    """cache structure -> {block: [Term, ...]} ready for queryplan."""
    return {b: [Term(t["text"], t["origin"], float(t.get("score") or 0), t.get("source", "")) for t in ts] for b, ts in blocks.items()}
