"""The ONLY search terms a person edits: a few seed words per concept block (search_seeds.json).

Everything else (word forms, synonyms, per-database syntax, operator budgets) is generated
by expand.py / queryplan.py / query.py. The ORDER of the blocks is their priority: when a source
accepts only a short query, blocks are dropped from the END (and applied locally instead).

How the blocks are combined (v3.1): a paper qualifies if it matches AT LEAST `min_blocks` of the
blocks (and always every block in `required`). min_blocks = number of blocks is a strict AND,
1 is a plain OR; "auto" measures PubMed and picks the strictest value whose result size falls
inside `target` (calibrate.py).
"""

import json
import os
import re
from pathlib import Path

from lit_search import config

DEFAULT = {
    "blocks": {
        "online": ["online"],
        "couple": ["couple"],
        "intervention": ["intervention"],
        "health": ["health"],
        "outcome": ["effect", "outcome"],  # "effect" and "outcome" are one concept
        "satisfaction": ["satisfaction"],
    },
    # Datamuse "topics" hint (max 5 words): steers synonyms toward the review's field
    "topics": ["psychology", "health", "relationship"],
    "min_blocks": "auto",  # integer, or "auto" = pick it so the result size lands inside `target`
    "required": [],  # blocks every paper must match (e.g. ["couple"]); they count toward min_blocks
    "target": [100000, 1000000],  # wanted size of the first-step collection (citations)
    "min_score": None,  # optional cut-off for the automatic synonyms (0..1); None = config.EXPAND_MIN_SCORE
}


def path():
    env = os.environ.get("LIT_SEARCH_SEEDS")
    return Path(env) if env else config.PROJECT_ROOT / "search_seeds.json"


HELP = [
    "Edit this file by hand or with:  python run.py seeds list | edit | set | add | remove | order | required | threshold",
    "blocks: one entry per concept. A paper must match at least min_blocks of them. The ORDER is the priority:",
    "  when a source takes only short queries, the LAST blocks are checked locally instead of sent. Put the most selective first.",
    "Add or delete whole blocks freely; synonyms are fetched automatically, only for new seed words.",
    "required: blocks every paper must match. min_blocks: a number, or \"auto\" (measured by `calibrate`).",
]


def _block_name(name):
    n = re.sub(r"[^a-z0-9_]", "", re.sub(r"[\s\-]+", "_", str(name).strip().lower()))
    if not re.fullmatch(r"[a-z][a-z0-9_]*", n):
        raise ValueError(f"block name {name!r}: use letters, digits, spaces or _, starting with a letter")
    return n


def _words(seeds):
    """Seed words from a list, or from a string with commas / semicolons ("effect, outcome")."""
    out = []
    for item in seeds if isinstance(seeds, (list, tuple)) else [seeds]:
        for piece in re.split(r"[;,]", str(item)):
            w = re.sub(r"[\"'()*\[\]]", "", piece).strip().lower()
            if w and w not in out:
                out.append(w)
    return out


def validate(d):
    blocks = d.get("blocks")
    if not isinstance(blocks, dict) or not blocks:
        raise ValueError("search_seeds.json needs a non-empty 'blocks' object")
    clean = {}
    for name, seeds in blocks.items():
        words = _words(seeds)
        if not words:
            raise ValueError(f"block {name!r} has no seed terms (delete the block, or give it at least one word)")
        clean[_block_name(name)] = words
    topics = [str(t).strip().lower() for t in d.get("topics", DEFAULT["topics"]) if str(t).strip()][:5]
    mb = d.get("min_blocks", "auto")
    if mb != "auto":
        try:
            mb = int(mb)
        except (TypeError, ValueError):
            raise ValueError("min_blocks must be a whole number or \"auto\"")
        if mb < 1:
            raise ValueError("min_blocks must be at least 1")
    # a required block that no longer exists (you deleted the block) is dropped, not an error
    required = []
    for r in d.get("required", []):
        try:
            r = _block_name(r)
        except ValueError:
            continue
        if r in clean and r not in required:
            required.append(r)
    target = d.get("target", DEFAULT["target"])
    try:
        lo, hi = (int(x) for x in target)
    except (TypeError, ValueError):
        raise ValueError("target must be two whole numbers: [smallest, largest]")
    if not 0 < lo <= hi:
        raise ValueError("target needs 0 < smallest <= largest")
    ms = d.get("min_score")
    if ms is not None:
        try:
            ms = float(ms)
        except (TypeError, ValueError):
            raise ValueError("min_score must be a number between 0 and 1, or null")
        if not 0 <= ms <= 1:
            raise ValueError("min_score must be between 0 and 1")
    return {"blocks": clean, "topics": topics, "min_blocks": mb, "required": required, "target": [lo, hi], "min_score": ms}


def load():
    p = path()
    if not p.is_file():
        save(DEFAULT)  # write it once so the file exists to be edited
        return validate(DEFAULT)
    try:
        return validate(json.loads(p.read_text(encoding="utf-8")))
    except ValueError as e:
        raise SystemExit(f"{p}: {e}")


def save(d):
    p = path()
    body = {"_help": HELP, **validate(d)}
    p.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def show(d=None, print_fn=print):
    d = d or load()
    print_fn(f"Seed terms ({path()}); block order = priority, last block is dropped first:")
    for b, s in d["blocks"].items():
        tag = "  [required]" if b in d["required"] else ""
        print_fn(f"  {b:<14}{', '.join(s)}{tag}")
    print_fn(f"  {'topics':<14}{', '.join(d['topics'])}   (Datamuse context hint)")
    n = len(d["blocks"])
    over = f"  NOTE: only {n} blocks exist, so all of them are required" if isinstance(d["min_blocks"], int) and d["min_blocks"] > n else ""
    print_fn(f"  {'min_blocks':<14}{d['min_blocks']}   (a paper must match at least this many of the {n} blocks){over}")
    print_fn(f"  {'target':<14}{d['target'][0]:,} to {d['target'][1]:,} citations (used when min_blocks is \"auto\")")
    print_fn(f"  {'min_score':<14}{d['min_score'] if d['min_score'] is not None else str(config.EXPAND_MIN_SCORE) + ' (default)'}   (cut-off for automatic synonyms, 0..1)")


def edit_interactive(input_fn=input, print_fn=print):
    """Prompt block by block. Enter keeps a block, '-' removes it, comma-separated words replace it."""
    d = load()
    show(d, print_fn)
    out = {}
    for b, seeds in d["blocks"].items():
        ans = input_fn(f"{b} [{', '.join(seeds)}] > ").strip()
        if ans == "-":
            continue
        out[b] = [w.strip() for w in ans.split(",") if w.strip()] if ans else seeds
    while True:
        name = input_fn("New block name (Enter = done) > ").strip().lower()
        if not name:
            break
        words = input_fn(f"seeds for {name} (comma-separated) > ")
        out[name] = [w.strip() for w in words.split(",") if w.strip()]
    ans = input_fn(f"topics [{', '.join(d['topics'])}] (comma-separated, max 5, Enter = keep) > ").strip()
    mb = input_fn(f"min_blocks [{d['min_blocks']}] (number of blocks a paper must match, or auto; Enter = keep) > ").strip()
    req = input_fn(f"required blocks [{', '.join(d['required'])}] (comma-separated, '-' = none, Enter = keep) > ").strip()
    new = {
        **d,
        "blocks": out,
        "topics": [t.strip() for t in ans.split(",")] if ans else d["topics"],
        "min_blocks": (mb if mb else d["min_blocks"]),
        "required": [] if req == "-" else ([r.strip() for r in req.split(",")] if req else [r for r in d["required"] if r in out]),
    }
    save(new)
    print_fn("Saved. Synonyms are re-gathered automatically on the next search / `expand`.")
    return load()


def set_block(name, seeds):
    """Create the block, or replace its seed words."""
    d = load()
    d["blocks"][_block_name(name)] = _words(seeds)
    save(d)
    return load()


def add_words(name, seeds):
    """Append seed words to a block (created at the END if it does not exist)."""
    d = load()
    key = _block_name(name)
    d["blocks"][key] = list(dict.fromkeys(d["blocks"].get(key, []) + _words(seeds)))
    save(d)
    return load()


def remove_block(name):
    d = load()
    d["blocks"].pop(_block_name(name), None)
    if not d["blocks"]:
        raise ValueError("a search needs at least one block")
    save(d)  # validate() drops it from `required` as well
    return load()


def remove_words(name, seeds):
    """Remove seed words from a block; the block itself goes if it would be left empty."""
    d = load()
    key = _block_name(name)
    gone = set(_words(seeds))
    left = [w for w in d["blocks"].get(key, []) if w not in gone]
    if left:
        d["blocks"][key] = left
    else:
        d["blocks"].pop(key, None)
    if not d["blocks"]:
        raise ValueError("a search needs at least one block")
    save(d)
    return load()


def set_order(names):
    """Priority order of the blocks: the names given come first, in that order; the others follow."""
    d = load()
    first = [_block_name(n) for n in names]
    unknown = [n for n in first if n not in d["blocks"]]
    if unknown:
        raise ValueError(f"unknown block(s) {unknown}; blocks are {list(d['blocks'])}")
    d["blocks"] = {**{n: d["blocks"][n] for n in dict.fromkeys(first)}, **{n: w for n, w in d["blocks"].items() if n not in first}}
    save(d)
    return load()


def set_required(names):
    d = load()
    names = [] if [str(n).lower() for n in names] in (["none"], []) else [_block_name(n) for n in names]
    unknown = [n for n in names if n not in d["blocks"]]
    if unknown:
        raise ValueError(f"unknown block(s) {unknown}; blocks are {list(d['blocks'])}")
    d["required"] = names
    save(d)
    return load()


def set_min_score(value):
    d = load()
    d["min_score"] = None if value in (None, "default") else float(value)
    save(d)
    return load()


def set_threshold(value):
    d = load()
    d["min_blocks"] = value if value == "auto" else int(value)
    save(d)
    return load()
