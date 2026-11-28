"""One-time migration of the tester's results tree to the shape the runner writes since
28 Nov 2026, run once on the tester and then deleted:

    cd /Users/Shared/espotek-qa/app
    /usr/local/bin/uv run --no-sync scripts/migrate_results_20261128.py --dry-run
    /usr/local/bin/uv run --no-sync scripts/migrate_results_20261128.py

run.json schema 1 -> 2: adds "request": null, which means the run was recorded before
requests existed (every such run tested the default suite).

It holds the run lock, so no run writes results while it works, and it is idempotent:
a file already at the new schema is left alone. It prints every file it changes. At the
end it rebuilds index.json from the migrated run.json files."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from espotek_qa.config import PATHS
from espotek_qa.locks import flock
from espotek_qa.runner import update_index, write_json


def migrate_run(summary: dict) -> list[str]:
    """Bring one run.json to schema 2 in place; returns what changed (empty if it was current)."""
    if summary["schema_version"] == 2:
        return []
    if summary["schema_version"] != 1:
        raise ValueError(f"run {summary['run_id']}: unexpected schema_version {summary['schema_version']}")
    if "request" in summary:
        raise ValueError(f"run {summary['run_id']}: schema 1 with a request, which no runner wrote")
    summary["request"] = None
    summary["schema_version"] = 2
    return ["schema 1 -> 2, request null"]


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
            notes = migrate_run(summary)
            if not notes:
                continue
            changed += 1
            print(f"[{i}/{len(files)}] {f.relative_to(PATHS.results)}: {'; '.join(notes)}", flush=True)
            if not args.dry_run:
                write_json(f, summary)
        if not args.dry_run:
            update_index()
    print(f"{'would change' if args.dry_run else 'changed'} {changed} of {len(files)} runs"
          + ("" if args.dry_run else "; index.json rebuilt"), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
