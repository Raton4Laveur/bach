"""Query planning: fit ranked search terms into what each source accepts (plan v3, item 8).

A search is   block1 AND block2 AND ...   where every block is   term OR term OR ...
Operators = (terms - 1) per block + (blocks - 1). Sources reject queries that are "too complex",
and the real limits are not documented (OpenAIRE, DOAJ), so they are DISCOVERED while searching:

  1. build_plan()  keeps as many blocks as fit the operator budget, always the seed terms first,
                   then fills the remaining budget with the best-ranked synonyms (round robin over
                   blocks, so no block starves). Blocks that cannot fit are dropped LAST-FIRST
                   (the order of blocks in search_seeds.json is the priority) ...
  2. local_filter() ... and the dropped blocks are then applied locally to title + abstract, so
                   the result is as precise as the full query, just retrieved more broadly.
  3. negotiate()   sends the first request; on a "too complex" error the budget shrinks (x0.6) and
                   the plan is rebuilt. It never "gives up" while a smaller plan is possible. The
                   limit that worked is saved (01_search/query_limits.json) for the next run.

Why not just split the query into several small ones (union of sub-queries)? Splitting is exact, but
with 6 blocks the number of sub-queries multiplies (3 chunks per block = 729 requests).
"""

import contextlib
import json
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone

from lit_search import config
from lit_search.http import log

ORIGIN_RANK = {"seed": 0, "form": 1, "syn": 2, "ml": 3}


@dataclass(frozen=True)
class Term:
    text: str
    origin: str = "seed"  # seed | form (word form of a seed) | syn (synonym) | ml (means-like)
    score: float = 0.0  # 0..1 within its block, from Datamuse
    source: str = ""  # the seed it came from

    def key(self):
        return (ORIGIN_RANK.get(self.origin, 9), -self.score, self.text)


@dataclass
class Plan:
    blocks: dict  # {block: [Term, ...]} the blocks and terms that are SENT to the source
    dropped: list = field(default_factory=list)  # block names applied locally instead
    budget: int = None  # operator budget this plan was built for (None = unlimited)

    @property
    def ops(self):
        return count_ops({b: len(t) for b, t in self.blocks.items()})


def count_ops(sizes):
    """sizes: {block: number of terms} -> boolean operators of  (a OR b) AND (c)."""
    n = [v for v in sizes.values() if v]
    return sum(v - 1 for v in n) + max(0, len(n) - 1)


def _usable(terms, wildcard):
    """Word forms are redundant where a trailing wildcard on the seed already covers them."""
    out = [t for t in terms if not (wildcard and t.origin == "form")]
    return sorted(out, key=Term.key)


def build_plan(blocks, budget=None, wildcard=False, cap=None):
    cap = cap or config.MAX_TERMS_PER_BLOCK
    usable = {b: _usable(ts, wildcard)[:cap] for b, ts in blocks.items()}
    keep = [b for b in usable if usable[b]]
    dropped = []
    if budget is not None:
        seeds = {b: [t for t in usable[b] if t.origin == "seed"] or usable[b][:1] for b in keep}

        def minimum(names):
            return count_ops({b: len(seeds[b]) for b in names})

        while len(keep) > 1 and minimum(keep) > budget:
            dropped.append(keep.pop())  # last block in the seeds file goes first
        chosen = {b: list(seeds[b]) for b in keep}
        slack = budget - minimum(keep)
        if slack < 0:  # one block whose seeds alone exceed the budget: truncate the seeds
            b = keep[0]
            chosen[b] = chosen[b][: max(1, budget + 1)]
            slack = 0
        extras = {b: [t for t in usable[b] if t not in chosen[b]] for b in keep}
        while slack > 0 and any(extras.values()):
            for b in keep:  # round robin: one more term per block per pass, best rank first
                if slack > 0 and extras[b]:
                    chosen[b].append(extras[b].pop(0))
                    slack -= 1
        plan_blocks = {b: sorted(chosen[b], key=Term.key) for b in keep}
        return Plan(plan_blocks, dropped=[b for b in usable if b not in keep], budget=budget)  # original block order
    return Plan({b: usable[b] for b in keep}, dropped=[b for b in usable if b not in keep], budget=None)


# --- local filter: the part of the query a source could not take ----------------------------------------
def _word_re(text):
    """Lenient: a term matches as the START of a word (couple -> couples, coupled); phrases word by word."""
    words = [re.escape(w) for w in re.split(r"[\s\-]+", text.strip().lower()) if w]
    return re.compile(r"\b" + r"[\s\-]+".join(w + r"\w*" for w in words), re.I) if words else None


def block_matcher(terms):
    pats = [p for p in (_word_re(t.text) for t in terms) if p]
    return lambda text: any(p.search(text) for p in pats)


_X = threading.local()


@contextlib.contextmanager
def use_extra(blocks):
    """Blocks of the current batch that were NOT sent to the source (anchor mode) and must be checked locally."""
    prev = getattr(_X, "b", {})
    _X.b = blocks or {}
    try:
        yield
    finally:
        _X.b = prev


def extra_blocks():
    return getattr(_X, "b", {})


def local_filter(records, blocks, check, log_name=""):
    """Keep records whose title+abstract match at least one term of every block in `check`.

    Records WITHOUT an abstract cannot be judged on the missing blocks: they are kept and flagged
    `unverified_local_filter` (a systematic review should not lose a paper over a missing field).
    Returns (kept, n_removed).
    """
    from lit_search.records import add_flag

    extra = extra_blocks()  # anchor mode: blocks that could not be sent are verified here as well
    if extra:
        blocks = {**blocks, **extra}
        check = list(check) + [b for b in extra if b not in check]
    if not check:
        return list(records), 0
    ms = {b: block_matcher(blocks[b]) for b in check}
    kept = []
    for r in records:
        text = f"{r.get('title') or ''} {r.get('abstract') or ''}"
        if all(m(text) for m in ms.values()):
            kept.append(r)
        elif not (r.get("abstract") or "").strip():
            add_flag(r, "unverified_local_filter")
            kept.append(r)
    removed = len(records) - len(kept)
    if log_name:
        log(log_name, f"local filter on {', '.join(check)}: kept {len(kept)}, removed {removed}")
    return kept, removed


# --- learned limits ---------------------------------------------------------------------------------------
def _limits_path():
    return config.SEARCH_DIR / "query_limits.json"


def learned_limit(source):
    try:
        return int(json.loads(_limits_path().read_text(encoding="utf-8"))[source]["max_ops"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def remember_limit(source, ops):
    p = _limits_path()
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    except ValueError:
        d = {}
    d[source] = {"max_ops": int(ops), "learned": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(d, indent=2), encoding="utf-8")
    except OSError:
        pass


# Refusals that fail at ANY size (shrinking only wastes requests): bad syntax, bad parameter, no entitlement
_SYNTAX = re.compile(r"disallowed|syntax|unbalanced|parse|unexpected|invalid[ _](?:field|query|input|param)|not supported|unauthori[sz]ed|forbidden", re.I)
_COMPLEX = re.compile(r"HTTP (?:400|413|414|422|431|500|502|504)|too many|too complex|operator|clause|boolean|query (?:is )?too|too long|length|failed after retries", re.I)


_HARD = re.compile(r"HTTP (?:400|413|414|422|431)|too many|too complex|operator|clause|too long", re.I)


def is_too_complex(err):
    """Only complexity errors shrink the plan. A syntax rejection (DOAJ: 'disallowed Lucene features')
    would fail at any size, so it is raised instead of being 'fixed' by dropping terms."""
    msg = str(err)
    return bool(_COMPLEX.search(msg)) and not _SYNTAX.search(msg)


@dataclass
class Negotiated:
    plan: Plan
    query: str
    first: object
    attempts: list
    budget: object


def negotiate(source, blocks, render, probe, wildcard=False, budget0=None, shrink=0.6, floor=0, tries=14):
    """Find the largest plan `source` accepts. render(plan) -> query string; probe(query) -> first page
    (raises on rejection). Starts at the learned limit, else budget0 (None = send everything)."""
    start = learned_limit(source)
    budget = start if start is not None else budget0
    attempts = []
    for _ in range(tries):
        plan = build_plan(blocks, budget, wildcard)
        query = render(plan)
        try:
            first = probe(query)
        except Exception as e:
            if not is_too_complex(e):
                raise
            attempts.append({"budget": budget, "operators": plan.ops, "blocks": list(plan.blocks), "error": str(e)[:200]})
            named = explicit_limit(e)  # "Max allowed is 4": use the number the server gave us
            if named is not None and named < plan.ops:
                remember_limit(source, named)
                log(source, f"server limit is {named} operators; retrying with {named}")
                budget = named
                continue
            nxt = max(floor, int(plan.ops * shrink))
            if nxt >= plan.ops:
                break
            log(source, f"query refused at {plan.ops} operators ({str(e)[:90]}); retrying with {nxt}")
            budget = nxt
            continue
        # Remember the size only when the refusals were about the QUERY (HTTP 4xx / "too many ..."), never
        # after a 5xx outage, and never below 3 operators (a self-correcting floor: if even 3 is refused
        # the next run simply shrinks again).
        # Two refusals followed by a success at a smaller size is size-related too (an outage fails at every size).
        if any(_HARD.search(a["error"]) for a in attempts) or len(attempts) >= 2:
            remember_limit(source, max(plan.ops, 3))
        if plan.dropped:
            log(source, f"blocks {', '.join(plan.dropped)} are applied locally (query limit)")
        return Negotiated(plan, query, first, attempts, budget)
    raise RuntimeError(f"{source}: no query size was accepted; attempts: {json.dumps(attempts)[:600]}")


def plan_meta(neg, removed=0):
    """What search_log.json records about the query that was really sent (PRISMA-S)."""
    return {
        "query": neg.query,
        "blocks_sent": list(neg.plan.blocks),
        "blocks_applied_locally": list(neg.plan.dropped),
        "operators": neg.plan.ops,
        "refused_attempts": neg.attempts,
        "local_filter_removed": removed,
    }


# --- batching: split a query into requests that each fit the source's limit (v3.3) ------------------------
_EXPLICIT = re.compile(r"[Mm]ax(?:imum)?(?: allowed)?(?: is| of|:)?\s+(\d+)")


def explicit_limit(err):
    """The limit a server names in its refusal ("Too many logical operators found. Max allowed is 4"), or None."""
    msg = str(err)
    if not re.search(r"operator|clause|boolean|term", msg, re.I):
        return None
    m = _EXPLICIT.search(msg)
    return int(m.group(1)) if m else None


def _chunks_needed(sizes, slack):
    """Chunk size per block (>= 1) so that sum(chunk - 1) <= slack, minimising the number of batches."""
    c = {b: 1 for b in sizes}
    for _ in range(max(0, slack)):
        growable = [b for b in sizes if c[b] < sizes[b]]
        if not growable:
            break
        b = max(growable, key=lambda x: -(-sizes[x] // c[x]))  # the block that still needs the most chunks
        c[b] += 1
    return c


def count_batches(blocks, limit, wildcard=False):
    """Number of requests one combination needs under `limit` operators; None if even the ANDs do not fit."""
    usable = {b: _usable(ts, wildcard) for b, ts in blocks.items() if ts}
    slack = limit - (len(usable) - 1)
    if slack < 0:
        return None
    sizes = {b: len(ts) for b, ts in usable.items()}
    c = _chunks_needed(sizes, slack)
    n = 1
    for b in usable:
        n *= -(-sizes[b] // c[b])
    return n


def plan_batches(blocks, limit, wildcard=False):
    """The batches of ONE combination: [{block: [Term chunk]}], best terms first, whose union is exactly
    the full query. Each batch has at most `limit` operators. None if the ANDs alone exceed the limit."""
    import itertools

    usable = {b: _usable(ts, wildcard) for b, ts in blocks.items() if ts}
    slack = limit - (len(usable) - 1)
    if slack < 0:
        return None
    sizes = {b: len(ts) for b, ts in usable.items()}
    c = _chunks_needed(sizes, slack)
    chunks = {b: [usable[b][i:i + c[b]] for i in range(0, sizes[b], c[b])] for b in usable}
    out = []
    for idx in itertools.product(*[range(len(chunks[b])) for b in usable]):
        out.append((sum(idx), idx, {b: chunks[b][i] for b, i in zip(usable, idx)}))
    out.sort(key=lambda x: (x[0], x[1]))  # first chunks (the seeds) first
    return [blk for _s, _i, blk in out]


@dataclass
class Unit:
    key: str
    label: str
    blocks: dict  # what is SENT to the source
    extra: dict = field(default_factory=dict)  # blocks checked locally because the ANDs did not fit the limit


def anchors(combo, limit):
    """(sent blocks, locally checked blocks). If the AND operators of all blocks exceed the limit (5 blocks need 4,
    OpenAIRE allows 3) the first `limit` blocks, in priority order, are sent, with room left for one OR, and the
    remaining blocks are checked locally on the records that come back."""
    if len(combo) - 1 <= limit:
        return tuple(combo), ()
    n = max(1, limit)
    return tuple(combo[:n]), tuple(combo[n:])


def build_units(combos, everything, limit, wildcard=False, cap=None):
    """All requests for a source: [Unit], plus an info dict. limit None = one unit per combination.

    With a limit, every combination is split into batches (plan_batches). If the combination has more blocks than
    the operator limit allows (anchors()), only the anchor blocks are batched and sent; the others travel with the
    unit as `extra` and are verified locally. If the total would exceed `cap`, the LOWEST ranked non-seed terms are
    dropped from every block (never the seeds) until it fits: "preferring the base terms".
    """
    from lit_search import ledger

    cap = cap or config.MAX_BATCHES
    info = {"limit": limit, "combinations": len(combos), "terms_per_block": None, "batches": len(combos),
            "trimmed": False, "unbatchable": [], "anchored": []}
    if limit is None:
        return [Unit(ledger.batch_key("+".join(c), {b: everything[b] for b in c}), "+".join(c), {b: everything[b] for b in c}) for c in combos], info

    def trimmed(names, t):
        out = {}
        for b in names:
            ranked = _usable(everything[b], wildcard)
            n_seed = sum(1 for x in ranked if x.origin == "seed") or 1
            out[b] = ranked[: max(t, n_seed)]
        return out

    split = {tuple(c): anchors(c, limit) for c in combos}
    top = max(len(_usable(ts, wildcard)) for ts in everything.values())
    chosen_t = 1
    for t in range(top, 0, -1):
        total = sum(count_batches(trimmed(split[tuple(c)][0], t), limit, wildcard) or 1 for c in combos)
        if total <= cap or t == 1:
            chosen_t = t
            break
    units = []
    for c in combos:
        anc, ext = split[tuple(c)]
        plan = plan_batches(trimmed(anc, chosen_t), limit, wildcard)
        if ext:
            info["anchored"].append("+".join(c))
        extra = {b: _usable(everything[b], wildcard) for b in ext}  # all terms: the local check is lenient
        if plan is None:  # cannot happen with anchors(); kept as a safety net
            info["unbatchable"].append("+".join(c))
            units.append(Unit(ledger.batch_key("+".join(c), {b: everything[b] for b in c}), "+".join(c), {b: everything[b] for b in c}))
            continue
        for i, bl in enumerate(plan, 1):
            label = f"{'+'.join(c)} [{i}/{len(plan)}]"
            units.append(Unit(ledger.batch_key(label, {**bl, **{"_x_" + k: v for k, v in extra.items()}}), label, bl, extra))
    info.update(terms_per_block=chosen_t, batches=len(units),
                trimmed=chosen_t < top)
    return units, info
