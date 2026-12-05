"""`seeds` and `expand`: the only manual step (a few seed words) and the automatic synonym gathering."""

import sys

from lit_search import expand, query, seeds


def maybe_prompt(assume_yes=False, input_fn=input):
    """Before a search: show the seed terms and offer to edit them (only when a person is at the keyboard)."""
    seeds.show()
    if assume_yes or not sys.stdin.isatty():
        return False
    if input_fn("Edit the seed terms before continuing? [y/N] ").strip().lower() in ("y", "yes"):
        seeds.edit_interactive(input_fn)
        query.reload_terms()
        return True
    return False


def run_seeds(action, block=None, words=None):
    try:
        _run_seeds(action, block, words)
    except ValueError as e:
        raise SystemExit(str(e))


def _run_seeds(action, block, words):
    if action == "list":
        seeds.show()
    elif action == "edit":
        seeds.edit_interactive()
    elif action in ("set", "add"):
        if not (block and words):
            raise SystemExit(f"seeds {action} needs --block NAME and the seed words, e.g.  seeds {action} --block wellbeing mood stress")
        (seeds.set_block if action == "set" else seeds.add_words)(block, words)
        seeds.show()
    elif action == "remove":
        if not block:
            raise SystemExit("seeds remove needs --block NAME (add words after it to remove only those words)")
        (seeds.remove_words(block, words) if words else seeds.remove_block(block))
        seeds.show()
    elif action == "order":
        if not words:
            raise SystemExit("seeds order needs the block names in the order you want, e.g.  seeds order couple online intervention")
        seeds.set_order(words)
        seeds.show()
    elif action == "required":
        seeds.set_required(words or [])
        seeds.show()
    elif action == "threshold":
        if not words:
            raise SystemExit("seeds threshold needs a whole number or auto, e.g.  seeds threshold 3")
        seeds.set_threshold(words[0])
        seeds.show()
    query.reload_terms()


def run_expand(refresh=False, min_score=None, show_rejected=False):
    """Gather synonyms (or re-filter the cached candidates with a new cut-off: no network needed)."""
    if min_score is not None:
        seeds.set_min_score(min_score)  # saved in search_seeds.json
    ex = expand.ensure(refresh=refresh)
    query.reload_terms()
    print(f"Terms: {ex['status']}")
    for b, ts in ex["blocks"].items():
        print(f"\n[{b}]")
        for t in ts:
            if t["origin"] == "seed":
                print(f"  seed  {t['text']}")
            else:
                how = "form" if t["origin"] == "form" else ("2nd run via " + str(t.get("via", "")) if t.get("hop") == 2 else "1st run")
                back = "" if t.get("back") is None else f"  back {t['back']:.2f}"
                print(f"  {t['origin']:<5} {t['text']:<18} score {t['score']:.2f}{back}  ({how})")
        rows = ex.get("judged", {}).get(b, [])
        rej = [r for r in rows if not r["accepted"] and r["origin"] != "seed"]
        if rej:
            why = {}
            for r in rej:
                key = r["reason"].split(" (")[0].split(" below")[0]
                why[key] = why.get(key, 0) + 1
            print(f"  rejected {len(rej)}: " + ", ".join(f"{n} {k}" for k, n in sorted(why.items(), key=lambda kv: -kv[1])))
            if show_rejected:
                for r in sorted(rej, key=lambda r: -r["combined"])[:12]:
                    print(f"     - {r['text']:<16} combined {r['combined']:.2f}  {r['reason']}")
    print(f"\nEvery candidate with its scores and the reason: {expand.terms_dir() / 'expanded.csv'}")
    print("Too strict or too loose?  python run.py expand --min-score 0.2   (re-filters instantly; 'default' resets)")
    print("Unwanted term? Add it (one per line) to search_blocklist.txt.")
    return ex
