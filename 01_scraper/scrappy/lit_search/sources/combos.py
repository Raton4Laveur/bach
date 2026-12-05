"""Run a source batch by batch ("at least k of the n blocks", operator limits) and keep the results.

Every adapter searches whatever `query.get_blocks()` returns. Here that is narrowed, per thread, to
the blocks AND TERMS of ONE batch (query.use_blocks), so adapters need no knowledge of thresholds or
batching: their query building, negotiation and local filtering all work on the batch.

  combination   a set of k blocks that must all match ("at least k of n" = the union of all combinations)
  batch         a slice of one combination's term lists small enough for the source's operator limit
                (queryplan.build_units). Their union is exactly the combination.

Finished batches are saved to the resume ledger (ledger.py) as they complete, so a crash, Ctrl-C, a failed
batch or an empty daily budget never costs the finished work: the next `search` continues.
"""

import contextlib
import re

from lit_search import config, ledger, query
from lit_search.http import Defer, Skip, log, quiet
from lit_search.queryplan import build_units, learned_limit, use_extra

# A refusal that only means "come back later" (daily budget / quota): stop the source, keep its work, do not call it a failure
_QUOTA = re.compile(r"Insufficient budget|daily quota|quota (?:used|exceeded)|budget (?:used|exhausted)|resets at midnight", re.I)

PER_BATCH = ("query", "hits", "retrieved", "operators", "blocks_sent", "blocks_applied_locally",
             "refused_attempts", "local_filter_removed", "requests", "incomplete", "warnings", "view")


def effective_limit(source):
    lim = learned_limit(source)
    return lim if lim is not None else config.QUERY_BUDGET.get(source)


def _fingerprint(source):
    import hashlib
    import json

    s = {"source": source, "blocks": {b: [t.text for t in ts] for b, ts in query.all_blocks().items()},
         "k": query.min_blocks(), "required": query.threshold_info()["required"],
         # bump when a bug could have left WRONG records in saved state: v4 (v3.3.3) discards the DOAJ batches that
         # were cut to 50 records each, and the OpenAIRE batches planned without anchor mode
         "v": 4}
    return hashlib.sha1(json.dumps(s, sort_keys=True).encode()).hexdigest()[:16]


def run_combos(source, fn):
    everything = query.all_blocks()
    combos = query.threshold_combos()
    wildcard = query.WILDCARD.get(source, False)
    limit = effective_limit(source)
    units, info = build_units(combos, everything, limit, wildcard)
    led = ledger.Ledger(source, _fingerprint(source))
    if led.resumed:
        log(source, f"resuming: {led.resumed} batches finished in an earlier run are kept")
    if limit is not None and info["batches"] > len(combos):
        log(source, f"operator limit {limit}: {info['batches']} batches for {len(combos)} combination(s)"
                    f"{', lowest-ranked synonyms trimmed to ' + str(info['terms_per_block']) + ' per block' if info['trimmed'] else ''}")

    quiet_mode = len(units) > config.QUIET_BATCH_THRESHOLD
    if quiet_mode:
        log(source, f"{len(units)} batches: routine lines are hidden, a progress line is printed every {config.PROGRESS_EVERY} batches")
    metas, errors, resume = [], [], []
    deferred, seen_total = "", 0
    streak = []  # the last failures, digits removed: "no query size was accepted" 20 times is not 20 problems
    i = 0
    while i < len(units):
        u = units[i]
        i += 1
        if led.done(u.key):
            continue
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(query.use_blocks(u.blocks))
                stack.enter_context(use_extra(u.extra))
                stack.enter_context(ledger.use(led, u.key))
                if quiet_mode:
                    stack.enter_context(quiet())
                recs, meta = fn()
        except Defer as d:  # nothing is wrong, the daily budget is simply used up
            deferred = str(d)
            break
        except Skip:
            raise  # e.g. no key / not authorised: the whole source cannot run, do not try the other batches
        except Exception as e:  # one failing batch must not lose the others
            if _QUOTA.search(str(e)):
                deferred = str(e)[:240]
                break
            errors.append(f"{u.label}: {str(e)[:300]}")
            log(source, f"batch {i}/{len(units)} {u.label} FAILED: {str(e)[:300]}")
            import re

            streak.append(re.sub(r"\d+", "#", str(e))[:200])
            if len(streak) >= config.ABORT_AFTER_IDENTICAL_FAILURES and len(set(streak[-config.ABORT_AFTER_IDENTICAL_FAILURES:])) == 1:
                raise RuntimeError(
                    f"{source}: stopped after {len(streak)} identical failures instead of repeating them for all "
                    f"{len(units)} batches. Last error: {str(e)[:300]}. Finished work is kept; fix the cause and run the same search again."
                )
            continue
        streak.clear()
        partial = bool(meta.get("resume"))
        led.add(u.key, recs, mark=not partial)  # a partial batch is stored but stays "not finished"
        if partial:
            resume.append(u.label)
        metas.append({"batch": u.label, **{k: meta[k] for k in PER_BATCH if k in meta}})
        seen_total += len(recs)
        if not quiet_mode:
            log(source, f"batch {i}/{len(units)} {u.label}: {len(recs)} records")
        elif i % config.PROGRESS_EVERY == 0 or i == len(units):
            log(source, f"progress: {i}/{len(units)} batches done, {seen_total} records in this run (before duplicates)")
        new = effective_limit(source)
        if new != limit and new is not None:  # a limit was just discovered: plan the REST of the work with it
            limit = new
            units, info = build_units(combos, everything, limit, wildcard)
            i = 0
            log(source, f"limit learned ({limit} operators): re-planned into {info['batches']} batches, finished ones are skipped")

    if not metas and not led.resumed and not deferred:
        raise RuntimeError(f"{source}: every batch failed: {errors[:3]}")
    records = led.records()
    first = {k: v for k, v in (metas[0] if metas else {}).items() if k != "batch"}
    warnings = [w for m in metas for w in m.get("warnings", [])]
    single = len(units) == 1 and not led.resumed
    meta = dict(first) if single else {
        "min_blocks": query.min_blocks(),
        "batches": info["batches"],
        "batches_run_now": len(metas),
        "batches_resumed": led.resumed,
        "operator_limit": limit,
        "terms_per_block": info["terms_per_block"],
        "synonyms_trimmed_to_fit": info["trimmed"],
        "hits": sum((m.get("hits") or 0) for m in metas),
        "hits_note": "sum over the batches; papers matching several batches are counted more than once",
        "query": first.get("query"),
        "details": metas,
    }
    meta["retrieved"] = len(records) if not single else meta.get("retrieved", len(records))
    if warnings:
        meta["warnings"] = warnings
    if errors:
        meta["incomplete"] = f"{len(errors)} of {len(units)} batches failed"
        meta["failed_batches"] = errors
    if resume:
        meta["incomplete"] = (meta.get("incomplete", "") + "; " if errors else "") + \
            f"{len(resume)} batch(es) only partly downloaded (daily budget): run `search` again later to continue"
        meta["resumable"] = True
    if deferred:
        meta["incomplete"] = (meta.get("incomplete", "") + "; " if meta.get("incomplete") else "") + \
            f"stopped for today ({deferred}); {len(led.keys)} of {len(units)} batches are saved. Run the same search again later to continue"
        meta["resumable"] = True
        log(source, f"deferred: {deferred}")
    if not errors and not resume and not deferred:
        led.finish()  # everything is in the returned records: the next search starts fresh
    else:
        log(source, f"unfinished work is saved in {ledger.state_dir(source)}; run the same search again to continue")
    return (records if not single else (records or [])), meta
