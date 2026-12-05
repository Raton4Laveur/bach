"""Search runs: one folder per run under 01_search/runs/<date>/ plus a manifest.json.

Why (plan T01): v1 merged EVERY raw_*.csv lying in 01_search/, so files from old queries were
silently mixed into new results. Now `merge` reads only the files the manifest of one run lists.

    01_search/runs/2026-11-09/
        manifest.json        which raw file belongs to which source (and where it came from)
        raw_<source>.csv     one file per source
        merged_deduped.csv   the table that goes to screening
        excluded_*.csv       moved out of the table, never deleted
        search_log.json, merge_log.json, manual_searches.json

Manual databases (PsycINFO, Embase, ...) are imported once and CARRIED OVER into later runs:
the new manifest points at the old file instead of copying it.
"""

import json
from datetime import datetime, timezone
from pathlib import Path

from lit_search import config


def runs_root():
    return config.SEARCH_DIR / "runs"


def list_runs():
    root = runs_root()
    return sorted(p for p in root.iterdir() if p.is_dir()) if root.is_dir() else []


class Run:
    def __init__(self, path):
        self.path = Path(path)
        self.manifest_path = self.path / "manifest.json"
        if self.manifest_path.is_file():
            self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        else:
            self.manifest = {
                "run": self.path.name,
                "created": datetime.now(timezone.utc).isoformat(),
                "files": {},
            }

    @property
    def name(self):
        return self.path.name

    def save(self):
        self.path.mkdir(parents=True, exist_ok=True)
        self.manifest_path.write_text(json.dumps(self.manifest, indent=2), encoding="utf-8")

    def add_file(self, source, filename, kind="api", records=None, **extra):
        """Register `filename` (relative to the run folder, or ../other_run/...) for `source`."""
        entry = {"file": filename, "kind": kind, "added": datetime.now(timezone.utc).isoformat()}
        if records is not None:
            entry["records"] = records
        entry.update(extra)
        self.manifest["files"][source] = entry
        self.save()

    def files(self, exclude=()):
        """{source: absolute path} of the manifest's raw files, minus `exclude`."""
        out = {}
        for source, e in self.manifest["files"].items():
            if source in exclude:
                continue
            out[source] = (self.path / e["file"]).resolve()
        return out

    def file_for(self, name):
        return self.path / name


def _unique_name(base):
    root = runs_root()
    if not (root / base).exists():
        return base
    n = 2
    while (root / f"{base}_{n}").exists():
        n += 1
    return f"{base}_{n}"


def new_run(carry_manual=True, name=None):
    """Create today's run folder. Manual-database files of the previous run are carried over."""
    prev = latest_run()
    run = Run(runs_root() / (name or _unique_name(datetime.now().strftime("%Y-%m-%d"))))
    run.path.mkdir(parents=True, exist_ok=True)
    if prev and carry_manual:
        carried = []
        for source, e in prev.manifest["files"].items():
            if e.get("kind") == "manual":
                target = (prev.path / e["file"]).resolve()
                rel = Path("..") / prev.name / e["file"] if not e["file"].startswith("..") else Path(e["file"])
                run.manifest["files"][source] = {
                    **e,
                    "file": rel.as_posix(),
                    "carried_from": e.get("carried_from", prev.name),
                }
                carried.append(source)
        log_prev = prev.path / "manual_searches.json"
        if carried and log_prev.is_file():
            entries = json.loads(log_prev.read_text(encoding="utf-8"))
            keep = [e for e in entries if e.get("source") in carried]
            (run.path / "manual_searches.json").write_text(json.dumps(keep, indent=2), encoding="utf-8")
    run.save()
    return run


def latest_run():
    rs = list_runs()
    return Run(rs[-1]) if rs else None


def get_run(name=None, create=False):
    """The run called `name`, else the latest one; if there is none and create=True, a new one."""
    if name:
        p = runs_root() / name
        if not p.is_dir():
            raise SystemExit(f"No run folder {p}. Existing runs: {[r.name for r in list_runs()] or 'none'}")
        return Run(p)
    run = latest_run()
    if run is None:
        if not create:
            raise SystemExit(
                f"No search run found in {runs_root()}. Run `search` or `import` first."
            )
        run = new_run()
    return run


def archive_legacy(dest_name="archive_2026-10"):
    """Move v1 raw_*.csv / merged_deduped.csv / logs from 01_search/ into 01_search/<dest_name>/.

    Move, never delete. Returns the list of moved file names.
    """
    root = config.SEARCH_DIR
    dest = root / dest_name
    moved = []
    names = list(root.glob("raw_*.csv")) + [
        root / n
        for n in ("merged_deduped.csv", "search_log.json", "merge_log.json", "manual_searches.json",
                  "citation_chasing.csv", "citation_chasing_log.json")
        if (root / n).is_file()
    ]
    for p in names:
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / p.name
        n = 2
        while target.exists():  # never overwrite an earlier archive
            target = dest / f"{p.stem}_{n}{p.suffix}"
            n += 1
        p.replace(target)
        moved.append(p.name)
    return moved
