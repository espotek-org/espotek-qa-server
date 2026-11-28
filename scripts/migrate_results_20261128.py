"""One-time migration of the tester's results tree to the shape the runner writes since
28 Nov 2026, run once on the tester and then deleted:

    cd /Users/Shared/espotek-qa/app
    /usr/local/bin/uv run --no-sync scripts/migrate_results_20261128.py --dry-run
    /usr/local/bin/uv run --no-sync scripts/migrate_results_20261128.py

run.json schema 1 -> 2: adds "request": null, which means the run was recorded before
requests existed (every such run tested the default suite), and gives each target entry
the progress its report now carries (null for a target that never started).

<target>/report.json schema 1 -> 2: adds "complete" (true: every report written before
28 Nov 2026 was written once, at the end), a final "progress" (phase "finished", every
result done, total null because no build before schema 3 reported a plan) and, when the
report holds the app's summary, its suite fields (level, selection, repeat, planned) as
null, which is what the runner records for a build from before schema 3.

It holds the run lock, so no run writes results while it works, and it is idempotent:
a file already at the new schema is left alone. It prints every file it changes, and
keeps each file's modification time, which is how an abandoned run is dated. Runs
still marked as running were abandoned (nothing else can hold the lock), so once every
file is migrated it closes them as `qa run` would, and rebuilds index.json."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from espotek_qa.config import PATHS
from espotek_qa.locks import flock
from espotek_qa.runner import SUITE_KEYS, close_abandoned_runs, write_json


def rewrite(path: Path, data: dict) -> None:
    """Write a migrated file, keeping its modification time."""
    st = path.stat()
    write_json(path, data)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))


def migrate_report(report: dict, finished_at: str) -> bool:
    """Bring one target report to schema 2 in place; returns whether it changed."""
    if report["schema_version"] == 2:
        return False
    if report["schema_version"] != 1:
        raise ValueError(f"report of {report['target']}: unexpected schema_version {report['schema_version']}")
    report["complete"] = True
    report["progress"] = {"phase": "finished", "done": len(report["tests"]), "total": None, "line": "",
                          "updated_at": finished_at}
    if report["auto_qa"] is not None:
        report["auto_qa"] |= dict.fromkeys(SUITE_KEYS)
    report["schema_version"] = 2
    return True


def migrate_run(run_dir: Path, summary: dict, *, dry_run: bool) -> list[str]:
    """Bring one run.json and its target reports to schema 2. The reports are written unless
    dry_run; the caller writes the summary. Returns what changed (empty if it was current)."""
    if summary["schema_version"] == 2:
        return []
    if summary["schema_version"] != 1:
        raise ValueError(f"run {summary['run_id']}: unexpected schema_version {summary['schema_version']}")
    if "request" in summary:
        raise ValueError(f"run {summary['run_id']}: schema 1 with a request, which no runner wrote")
    notes = ["run.json schema 1 -> 2, request null"]
    summary["request"] = None
    for entry in summary["targets"]:
        path = run_dir / entry["id"] / "report.json"
        entry["progress"] = None
        if not path.exists():  # the target never started, or its run ended before it wrote one
            continue
        report = json.loads(path.read_text())
        if entry["finished_at"] is None:
            raise ValueError(f"{path}: a report for a target that never finished, but schema 1 reports "
                             "were written only when a target finished")
        if migrate_report(report, entry["finished_at"]):
            notes.append(f"{entry['id']}/report.json schema 1 -> 2")
            if not dry_run:
                rewrite(path, report)
        entry["progress"] = report["progress"]
    summary["schema_version"] = 2
    return notes


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print what would change and write nothing")
    args = ap.parse_args()
    files = sorted(PATHS.results.glob("*/run.json"))
    print(f"{len(files)} runs under {PATHS.results}", flush=True)
    changed = 0
    with flock(PATHS.run_lock, "run"):
        for i, f in enumerate(files, 1):
            summary = json.loads(f.read_text())
            notes = migrate_run(f.parent, summary, dry_run=args.dry_run)
            if not notes:
                continue
            changed += 1
            print(f"[{i}/{len(files)}] {f.relative_to(PATHS.results)}: {'; '.join(notes)}", flush=True)
            if not args.dry_run:
                rewrite(f, summary)
        if not args.dry_run:
            close_abandoned_runs()  # rebuilds index.json too
    print(f"{'would change' if args.dry_run else 'changed'} {changed} of {len(files)} runs"
          + ("" if args.dry_run else "; index.json rebuilt"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
