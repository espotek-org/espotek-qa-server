import json
from pathlib import Path

from espotek_qa.checks import Checks
from espotek_qa.release import Asset, Release
from espotek_qa.runner import write_target_report

FINAL = {"complete": True, "phase": "finished", "line": ""}


class FakePlatform:
    name = "linux"


class FakeTarget:
    id = "linux-deb"
    asset_name = "a.deb"
    platform = FakePlatform()


def auto_qa_report(result: str) -> dict:
    return {
        "schema_version": 1, "suite": {"name": "s", "commit": None}, "app": {}, "platform": {},
        "started_at": "", "finished_at": "", "result": result,
        "tests": [{"id": "hw.x", "group": "hw", "title": "x", "status": "pass" if result == "pass" else "fail",
                   "duration_s": 1, "message": "", "measurements": [],
                   "artifacts": [{"path": "plots/x.png", "kind": "png", "caption": ""}]}],
        "screenshots": [{"id": "s", "path": "screenshots/s.png", "caption": "", "expect": ""}],
    }


def test_merge_prefixes_suite_paths_and_counts_install_checks(tmp_path: Path):
    checks = Checks("install")
    checks.record("udev", "udev rule", False, "missing")
    report = write_target_report(tmp_path, FakeTarget(), checks, Checks("board"),
                                 auto_qa_report=auto_qa_report("pass"), problem=None, **FINAL)
    assert report["counts"] == {"pass": 1, "fail": 1, "skip": 0, "error": 0}
    assert report["result"] == "fail"  # a failed install check fails the target even when --auto-qa passed
    assert report["tests"][1]["artifacts"][0]["path"] == "auto-qa/plots/x.png"
    assert report["screenshots"][0]["path"] == "auto-qa/screenshots/s.png"
    assert json.loads((tmp_path / "report.json").read_text()) == report


def test_auto_qa_problem_is_an_error_test(tmp_path: Path):
    report = write_target_report(tmp_path, FakeTarget(), Checks("install"), Checks("board"), auto_qa_report=None,
                                 problem="--auto-qa exited 1 without writing report.json", **FINAL)
    assert report["counts"]["error"] == 1 and report["result"] == "fail"


def test_auto_qa_problem_names_only_the_logs_that_were_saved(tmp_path: Path):
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / "auto-qa.log").write_text("x")
    report = write_target_report(tmp_path, FakeTarget(), Checks("install"), Checks("board"), auto_qa_report=None,
                                 problem="the VM died", **FINAL)
    assert [a["path"] for a in report["tests"][-1]["artifacts"]] == ["logs/auto-qa.log"]


def test_release_fingerprint_follows_assets():
    a = Asset("x.deb", 1, "aa", "t", "u")
    r1 = Release("o/r", "t", "n", "c" * 40, "p", True, {"x.deb": a})
    r2 = Release("o/r", "t", "n", "c" * 40, "p", True, {"x.deb": Asset("x.deb", 1, "bb", "t", "u")})
    assert r1.fingerprint == Release("o/r", "t", "n", "c" * 40, "p", True, {"x.deb": a}).fingerprint
    assert r1.fingerprint != r2.fingerprint


def test_report_completeness_by_schema():
    import pytest
    from espotek_qa.runner import report_complete

    assert report_complete({"schema_version": 1}) is True  # written once, at the end
    assert report_complete({"schema_version": 2, "complete": False}) is False
    assert report_complete({"schema_version": 2, "complete": True}) is True
    assert report_complete({"schema_version": 3, "complete": False}) is False
    with pytest.raises(ValueError):
        report_complete({"schema_version": 4})


def test_a_run_whose_process_died_is_closed(tmp_path: Path, monkeypatch):
    from espotek_qa import runner
    from espotek_qa.config import Paths

    monkeypatch.setattr(runner, "PATHS", Paths(tmp_path))
    run = tmp_path / "results.noindex" / "r1"
    (run / "linux-deb").mkdir(parents=True)
    progress = {"phase": "running --auto-qa", "done": 5, "total": 20, "line": "5/18 hw.x", "updated_at": "u"}
    target = {"id": "linux-deb", "result": None, "counts": None, "progress": None, "message": ""}
    (run / "run.json").write_text(json.dumps({
        "run_id": "r1", "status": "running", "result": None, "started_at": "s", "finished_at": None,
        "release": {"commit": "c" * 40, "tag": "t"}, "request": None,
        "targets": [target | {"status": "running", "progress": progress},
                    target | {"id": "macos", "status": "pending"}]}))
    (run / "linux-deb" / "report.json").write_text(json.dumps(
        {"complete": False, "result": None, "progress": progress, "tests": []}))
    runner.close_abandoned_runs()
    s = json.loads((run / "run.json").read_text())
    assert s["status"] == "done" and s["result"] == "fail"
    assert [(t["status"], t["result"]) for t in s["targets"]] == [("done", "error"), ("done", "error")]
    assert "the tester stopped during this run" in s["targets"][0]["message"]
    # the started target's report is finished too, so its page stops showing it as running
    report = json.loads((run / "linux-deb" / "report.json").read_text())
    assert report["complete"] is True and report["result"] == "error"
    assert report["progress"]["phase"] == "abandoned" and report["progress"]["done"] == 5
    assert s["targets"][0]["progress"] == report["progress"] and s["targets"][1]["progress"] is None
    index = json.loads((tmp_path / "results.noindex" / "index.json").read_text())
    assert index["runs"][0]["status"] == "done"


def test_release_cache_keeps_what_runs_used_this_week(tmp_path: Path, monkeypatch):
    import os
    import time

    from espotek_qa import release
    from espotek_qa.config import Paths

    monkeypatch.setattr(release, "PATHS", Paths(tmp_path))
    old = time.time() - 8 * 86400
    for entry, used in (("releases/aaaa", old), ("releases/bbbb", time.time()), ("qa-releases/1", old)):
        f = tmp_path / "cache" / entry / "asset"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"x" * 10)
        os.utime(f, (used, used))
    release.prune_release_cache()
    left = sorted(str(p.relative_to(tmp_path / "cache")) for p in (tmp_path / "cache").glob("*/*"))
    assert left == ["releases/bbbb"]
