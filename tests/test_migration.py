"""scripts/migrate_results_20261128.py on a results tree in the shape the tester held before
28 Nov 2026 (taken from run 20261128-051028-dba7a80)."""

import json
import os
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "scripts" / "migrate_results_20261128.py"
OLD = 1764300000  # 2025-11-28: when the abandoned run last wrote anything


def old_report(target: str, auto_qa: bool) -> dict:
    return {"schema_version": 1, "target": target, "platform": target, "asset": "a", "result": "pass",
            "counts": {"pass": 2, "fail": 0, "skip": 0, "error": 0},
            "auto_qa": {"suite": {}, "app": {}, "platform": {}, "started_at": "s", "finished_at": "f",
                        "result": "pass"} if auto_qa else None,
            "tests": [{"id": "install.x", "status": "pass"}, {"id": "hw.board.present", "status": "pass"}],
            "screenshots": [], "vm_screens": "vm-screens/index.json"}


def old_run(run_id: str, status: str, targets: list[dict]) -> dict:
    return {"schema_version": 1, "run_id": run_id, "status": status, "result": "pass" if status == "done" else None,
            "started_at": "2026-11-28T05:10:28+00:00", "finished_at": None,
            "release": {"tag": "unified-continuous", "commit": "d" * 40}, "targets": targets}


def target(target_id: str, status: str) -> dict:
    return {"id": target_id, "platform": target_id, "asset": "a", "status": status,
            "result": "pass" if status == "done" else None, "counts": None, "message": "",
            "started_at": None, "finished_at": "2026-11-28T05:15:53+00:00" if status == "done" else None,
            "report": f"{target_id}/report.json"}


def write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def migrate(home: Path, *args: str) -> str:
    r = subprocess.run([sys.executable, str(SCRIPT), *args], env=os.environ | {"ESPOTEK_QA_HOME": str(home)},
                       capture_output=True, text=True, check=True)
    return r.stdout


def test_migration(tmp_path: Path):
    results = tmp_path / "results"
    done = results / "20261128-051028-dba7a80"
    write(done / "run.json", old_run(done.name, "done", [target("macos", "done"), target("windows11", "done"),
                                                          target("windows10", "done")]))
    write(done / "macos" / "report.json", old_report("macos", True))
    write(done / "windows11" / "report.json", old_report("windows11", False))  # broke before --auto-qa
    # windows10 has no report: its run's board flash failed before it
    abandoned = results / "20261127-232039-c16a2ad"
    write(abandoned / "run.json", old_run(abandoned.name, "running", [target("linux-deb", "running")]))
    for p in abandoned.rglob("*"):
        os.utime(p, (OLD, OLD))
    mtime = (done / "macos" / "report.json").stat().st_mtime_ns

    out = migrate(tmp_path, "--dry-run")
    assert "would change 2 of 2 runs" in out and "macos/report.json schema 1 -> 2" in out
    assert json.loads((done / "run.json").read_text())["schema_version"] == 1

    out = migrate(tmp_path)
    assert "changed 2 of 2 runs; index.json rebuilt" in out
    summary = json.loads((done / "run.json").read_text())
    assert summary["schema_version"] == 2 and summary["request"] is None
    report = json.loads((done / "macos" / "report.json").read_text())
    assert report["schema_version"] == 2 and report["complete"] is True and report["result"] == "pass"
    assert report["progress"] == {"phase": "finished", "done": 2, "total": None, "line": "",
                                  "updated_at": "2026-11-28T05:15:53+00:00"}
    assert {k: report["auto_qa"][k] for k in ("level", "selection", "repeat", "planned")} == dict.fromkeys(
        ("level", "selection", "repeat", "planned"))
    assert json.loads((done / "windows11" / "report.json").read_text())["auto_qa"] is None
    assert [t["progress"] for t in summary["targets"]][1:] == [
        json.loads((done / "windows11" / "report.json").read_text())["progress"], None]
    assert (done / "macos" / "report.json").stat().st_mtime_ns == mtime

    # the abandoned run is closed, dated by its own last write and not by the migration's
    closed = json.loads((abandoned / "run.json").read_text())
    assert closed["status"] == "done" and closed["finished_at"].startswith("2025-11-28")
    index = json.loads((results / "index.json").read_text())
    assert [(r["run_id"], r["full_suite"], r["suite"]) for r in index["runs"]] == [
        (done.name, None, None), (abandoned.name, None, None)]

    assert "changed 0 of 2 runs" in migrate(tmp_path)
