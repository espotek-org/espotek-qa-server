"""A results tree shaped like the tester's output, for the web tests and the link crawl.

r1 is a finished run from before requests existed: a Windows target with plots, screenshots,
VM screens and a NaN measurement, a macOS target without VM logs, a target whose session
broke, and one that ended without a report. RUNNING is a partial run in progress: a Windows
target halfway through a schema 3 report repeated three times, and a target still pending.
STOPPED was stopped on request during its first target, so its second never started. The
reports of both are written by the runner's own code. The queue holds a waiting request and
an older one waiting at low priority, the one RUNNING is running, finished and rejected
ones (a low-priority one stopped at its time limit among them) and the dispatcher's
actions, and the spool a cancel the dispatcher hasn't read yet."""

from __future__ import annotations

import json
from pathlib import Path

from autoqa_fixtures import IDS, planned, schema3

from espotek_qa import spool
from espotek_qa.checks import Checks
from espotek_qa.runner import index_entry, write_target_report

RUNNING = "20261128-090000-ddddddd"
STOPPED = "20261128-070000-ddddddd"
QUEUED = "0" * 15 + "1"
LOW_QUEUED = "0" * 15 + "a"  # waiting at low priority, queued before QUEUED but starting after it
TIMED_OUT = "0" * 15 + "4"  # a low-priority run the dispatcher stopped at its time limit
COUNTS = {"pass": 1, "fail": 1, "skip": 0, "error": 0}
RELEASE = {"tag": "unified-continuous", "name": "x", "commit": "c" * 40, "published_at": "2026-11-27T00:00:00Z",
           "assets": {"Labrador-for-Windows.exe": {"size": 4e7, "sha256": "a" * 64, "updated_at": "2026-11-27T00:00"}}}
FINISHED = {"phase": "finished", "done": 2, "total": None, "line": "", "updated_at": "2026-11-28T01:00:00+00:00"}
RUNNING_REQUEST = {"source": {"kind": "qa-release", "ref": "qa/suite-next"}, "targets": ["windows11", "macos"],
                   "level": "standard", "tests": ["hw.wiring"], "repeat": 3, "origin": "web"}


def write(path: Path, data: dict | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def finished_report(result: str, tests: list[dict], screenshots: list[dict]) -> dict:
    return {"schema_version": 2, "complete": True, "result": result, "counts": COUNTS, "progress": FINISHED,
            "asset": "a", "auto_qa": None, "tests": tests, "screenshots": screenshots}


def entry(target: str, status: str, result: str | None, *, counts: dict | None = COUNTS,
          progress: dict | None = FINISHED, message: str = "") -> dict:
    return {"id": target, "asset": "a", "status": status, "result": result, "counts": counts, "progress": progress,
            "message": message}


def run_json(run_id: str, status: str, result: str | None, request: dict | None, targets: list[dict]) -> dict:
    return {"schema_version": 2, "run_id": run_id, "status": status, "result": result, "release": RELEASE,
            "request": request, "started_at": "2026-11-28T00:00:00+00:00",
            "finished_at": None if status == "running" else "2026-11-28T02:00:00+00:00", "targets": targets}


class Platform:
    name = "windows11"


class Target:
    id = "windows11"
    asset_name = "Labrador-for-Windows.exe"
    platform = Platform()


def finished_run(results: Path) -> dict:
    run = results / "r1"
    targets = []

    w = run / "windows11"
    for p in ("logs/install.log", "logs/auto-qa.log", "logs/inno-install.log", "logs/serial.log", "logs/qemu.log",
              "auto-qa/progress.log", "auto-qa/plots/hw_trigger_CH1.png", "auto-qa/captures/hw_trigger.csv",
              "auto-qa/screenshots/gui_desktop.png", "vm-screens/0000.png"):
        write(w / p, "x")
    write(w / "vm-screens" / "index.json", {"screens": [{"path": "vm-screens/0000.png", "t_s": 0.0, "caption": "c"}]})
    write(w / "report.json", finished_report("fail", [
        {"id": "hw.trigger.ch1_rising", "group": "hw", "title": "t", "status": "fail", "duration_s": 2.0,
         "message": "scp qa@192.0.2.1:qa-run/out failed",
         "measurements": [
             # NaN in the app arrives as null
             {"name": "crossing", "unit": "s", "value": None, "expected": 0, "min": -8e-6, "max": 8e-6},
             {"name": "firmware", "unit": "", "value": "0x000d", "expected": "0x000d", "min": None, "max": None},
             {"name": "freq", "unit": "Hz", "value": 2030.6, "expected": 1994.7, "min": 1992.7, "max": 1996.7}],
         "artifacts": [{"path": "auto-qa/plots/hw_trigger_CH1.png", "kind": "png", "caption": "plot"},
                       {"path": "auto-qa/captures/hw_trigger.csv", "kind": "csv", "caption": "capture"},
                       {"path": "logs/inno-install.log", "kind": "log", "caption": "Inno Setup log"}]},
        {"id": "install.files", "group": "install", "title": "i", "status": "pass", "duration_s": 0.1,
         "message": "", "measurements": [], "artifacts": []}],
        [{"id": "gui.desktop", "path": "auto-qa/screenshots/gui_desktop.png", "caption": "c", "expect": "e"}]))
    targets.append(entry("windows11", "done", "fail"))

    # as the Mac tester recorded it: no serial or QEMU logs, no VM screens
    m = run / "macos"
    for p in ("logs/install.log", "logs/auto-qa.log", "auto-qa/progress.log"):
        write(m / p, "x")
    write(m / "report.json", finished_report("pass", [], []))
    targets.append(entry("macos", "done", "pass"))

    # a target whose session broke before --auto-qa wrote anything
    e = run / "linux-deb"
    for p in ("logs/install.log", "logs/error.txt"):
        write(e / p, "x")
    # reports from before 28 Nov 2026 name the app's logs even when neither was saved
    write(e / "report.json", finished_report("error", [
        {"id": "auto_qa.run", "group": "auto_qa", "title": "t", "status": "error", "duration_s": 0,
         "message": "the VM died", "measurements": [],
         "artifacts": [{"path": "logs/auto-qa.log", "kind": "log", "caption": "app stdout/stderr"}]}], []))
    targets.append(entry("linux-deb", "done", "error", message="the VM died"))

    # a target of a run that ended early ends without a report
    targets.append(entry("windows10", "done", "error", counts=None, progress=None,
                         message="the tester stopped during this run"))
    summary = run_json("r1", "done", "fail", None, targets)
    write(run / "run.json", summary)
    return summary


def running_run(results: Path) -> dict:
    run = results / RUNNING
    w = run / "windows11"
    install = Checks("install")
    for i in range(3):
        install.record(f"check{i}", "an install check", True)
    # hw.wiring selects both wiring tests, which need hw.board.present; the plan runs three times
    plan = planned(IDS[:3], repeat=3, prerequisites=("hw.board.present",))
    app = schema3(plan, 6, selection=["hw.wiring"], repeat=3, failing=(("hw.wiring.sg2", 2),))
    for t in app["tests"]:
        for a in t["artifacts"]:
            write(w / "auto-qa" / a["path"], "x")
    write(w / "auto-qa" / "screenshots" / "desktop.png", "x")
    write(w / "logs" / "install.log", "x")
    report = write_target_report(w, Target(), install, Checks("board"), auto_qa_report=app, problem=None,
                                 complete=False, phase="running --auto-qa",
                                 line="[   20.1 s] 6/9 hw.wiring.sg2: fail (0.6 s)")
    targets = [entry("windows11", "running", None, counts=report["counts"], progress=report["progress"]),
               entry("macos", "pending", None, counts=None, progress=None)]
    summary = run_json(RUNNING, "running", None, RUNNING_REQUEST, targets)
    write(run / "run.json", summary)
    return summary


def stopped_run(results: Path) -> dict:
    run = results / STOPPED
    w = run / "windows11"
    write(w / "logs" / "install.log", "x")
    install, board = Checks("install"), Checks("board")
    install.record("check0", "an install check", True)
    board.record("firmware_after", "The board is still on this release's firmware after the target", True)
    app = schema3(planned(IDS), 5)
    for p in [a["path"] for t in app["tests"] for a in t["artifacts"]] + ["screenshots/desktop.png"]:
        write(w / "auto-qa" / p, "x")
    report = write_target_report(w, Target(), install, board, auto_qa_report=app, problem=None, complete=True,
                                 stopped=True, phase="stopped", line="[   30.0 s] 5/13 hw.siggen.ch1.sine_831hz: pass")
    message = "stopped on request while running --auto-qa; the report keeps the 5 tests the app recorded before that"
    targets = [entry("windows11", "done", "stopped", counts=report["counts"], progress=report["progress"],
                     message=message),
               entry("macos", "done", "stopped", counts=None, progress=None,
                     message="not started: the run was stopped before this target")]
    summary = run_json(STOPPED, "done", "stopped", RUNNING_REQUEST | {"tests": None, "repeat": 1, "origin": "cli"},
                       targets)
    write(run / "run.json", summary)
    return summary


def queue_item(item_id: str, status: str, request: dict, priority: str = "normal", **fields) -> dict:
    return {"id": item_id, "request": request, "priority": priority, "status": status, "message": "",
            "queued_at": "2026-11-28T08:00:00+00:00", "started_at": None, "finished_at": None, "run_id": None,
            "result": None} | fields


def queue(results: Path) -> None:
    quick = RUNNING_REQUEST | {"source": {"kind": "release", "ref": None}, "targets": None, "level": "quick",
                               "tests": ["*_831hz"], "repeat": 1}
    write(results / "queue.json", {"updated_at": "2026-11-28T09:00:00+00:00", "max_queued": spool.MAX_QUEUED,
                                   "items": [
        queue_item(TIMED_OUT, "done", quick | {"tests": ["hw.stream.soak"], "repeat": 200}, "low", run_id=STOPPED,
                   result="stopped", finished_at="2026-11-28T06:55:00+00:00",
                   message="exceeded the 50 min limit for low-priority runs and was asked to stop"),
        queue_item("0" * 15 + "5", "done", RUNNING_REQUEST | {"repeat": 1}, run_id=STOPPED, result="stopped",
                   finished_at="2026-11-28T07:30:00+00:00"),
        queue_item("0" * 15 + "6", "rejected", quick, message="an identical request (0000000000000001) is already "
                   "waiting in the queue", finished_at="2026-11-28T08:01:00+00:00"),
        queue_item("0" * 15 + "7", "running", RUNNING_REQUEST, started_at="2026-11-28T09:00:00+00:00"),
        queue_item(LOW_QUEUED, "queued", quick | {"tests": ["hw.stream.*"], "repeat": 20}, "low",
                   queued_at="2026-11-28T07:00:00+00:00"),
        queue_item(QUEUED, "queued", quick)],
                                   "actions": [
        {"at": "2026-11-28T07:20:00+00:00", "action": "stop", "subject": STOPPED, "status": "done",
         "message": f"run {STOPPED} was asked to stop"},
        {"at": "2026-11-28T08:02:00+00:00", "action": "file", "subject": "1764316920-ab.json", "status": "rejected",
         "message": "the request file was refused: not JSON: Expecting value: line 1 column 1 (char 0)"}]})
    spool.write(results.parent / "requests", spool.Cancel("0" * 15 + "8"))


def build(results: Path) -> Path:
    """The tree in `results`, with the spool beside it (results.parent / "requests")."""
    (results.parent / "requests").mkdir(parents=True)
    queue(results)
    # newest first, as update_index writes it
    runs = [running_run(results), stopped_run(results), finished_run(results)]
    write(results / "index.json", {"runs": [index_entry(s) for s in runs]})
    return results
