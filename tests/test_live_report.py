"""The merged report while a target runs: what it holds after each step, the progress numbers,
and the same progress in run.json and index.json."""

import json
from pathlib import Path

import pytest
from autoqa_fixtures import IDS, planned, schema2, schema3

from espotek_qa import runner
from espotek_qa.config import Paths
from espotek_qa.release import Asset, Release
from espotek_qa.request import RunRequest, Source
from espotek_qa.runner import LiveReport, Run

INSTALL_CHECKS = 14  # what the Windows target records


class FakePlatform:
    name = "windows11"
    has_image = True


class FakeTarget:
    id = "windows11"
    asset_name = "Labrador-for-Windows.exe"
    platform = FakePlatform()


@pytest.fixture
def run(tmp_path: Path, monkeypatch) -> Run:
    monkeypatch.setattr(runner, "PATHS", Paths(tmp_path))
    (tmp_path / "results.noindex").mkdir()
    release = Release("espotek-org/labrador", "unified-continuous", "n", "d" * 40, "2026-11-28T05:07:59Z",
                      {"Labrador-for-Windows.exe": Asset("Labrador-for-Windows.exe", 1, "aa", "t", "u")})
    return Run(None, RunRequest(Source("release", None)), release, [FakeTarget()])


def start(run: Run) -> LiveReport:
    (run.dir / "windows11" / "logs").mkdir(parents=True)
    live = LiveReport(run, FakeTarget())
    live.update("starting the VM")
    for i in range(INSTALL_CHECKS):
        live.install.record(f"check{i}", "an install check", True)
    live.update("running --auto-qa")
    return live


def pulled(run: Run, app_report: dict) -> None:
    d = run.dir / "windows11" / "auto-qa"
    d.mkdir(parents=True, exist_ok=True)
    (d / "report.json").write_text(json.dumps(app_report))


def on_disk(run: Run) -> tuple[dict, dict, dict]:
    report = json.loads((run.dir / "windows11" / "report.json").read_text())
    summary = json.loads((run.dir / "run.json").read_text())
    index = json.loads((run.dir.parent / "index.json").read_text())
    return report, summary["targets"][0], index["runs"][0]["targets"][0]


def test_a_target_that_hasnt_started_has_no_progress(run: Run):
    assert not (run.dir / "windows11" / "report.json").exists()
    entry = json.loads((run.dir / "run.json").read_text())["targets"][0]
    indexed = json.loads((run.dir.parent / "index.json").read_text())["runs"][0]["targets"][0]
    assert entry["progress"] is None and indexed["progress"] is None and indexed["status"] == "pending"


def test_before_the_app_reports_its_plan_the_total_is_unknown(run: Run):
    start(run)
    report, entry, _ = on_disk(run)
    assert report["complete"] is False and report["result"] is None and report["auto_qa"] is None
    assert report["progress"] | {"updated_at": None} == {
        "phase": "running --auto-qa", "done": INSTALL_CHECKS, "total": None, "line": "", "updated_at": None}
    assert entry["counts"] == {"pass": INSTALL_CHECKS, "fail": 0, "skip": 0, "error": 0}


def test_progress_counts_every_result_against_the_planned_total(run: Run):
    live = start(run)
    plan = planned(IDS + [f"hw.more.t{i:03d}" for i in range(118 - len(IDS))])  # 118, as in the Windows run
    pulled(run, schema3(plan, 37, failing=(("hw.gain.x4", 1),)))
    live.update(line="[  246.7 s] 37/118 hw.gain.x16_831hz: pass (15.6 s)")
    report, entry, indexed = on_disk(run)
    # 14 install checks + 118 planned + the board check: "51 of 133"
    assert (report["progress"]["done"], report["progress"]["total"]) == (INSTALL_CHECKS + 37, 133)
    assert report["progress"]["line"].endswith("37/118 hw.gain.x16_831hz: pass (15.6 s)")
    assert report["counts"]["fail"] == 1 and report["result"] is None
    assert report["auto_qa"]["planned"] == plan and report["auto_qa"]["level"] == "standard"
    assert all(t["iteration"] == 1 for t in report["tests"] if t["group"] in ("hw", "gui", "firmware"))
    assert entry["progress"] == report["progress"] == indexed["progress"]
    assert entry["counts"] == report["counts"] == indexed["counts"]


def test_a_schema_2_build_reports_no_plan(run: Run):
    live = start(run)
    pulled(run, schema2([], complete=False))
    live.update()
    report, _, _ = on_disk(run)
    assert report["progress"]["total"] is None
    assert {k: report["auto_qa"][k] for k in ("level", "selection", "repeat", "planned")} == dict.fromkeys(
        ("level", "selection", "repeat", "planned"))


def test_the_finished_report_is_complete_and_keeps_each_iteration(run: Run):
    live = start(run)
    plan = planned(IDS[:3], repeat=50)
    app = schema3(plan, len(plan), selection=["hw.wiring"], repeat=50, failing=(("hw.wiring.sg2", 7),))
    live.board.record("firmware_after", "board check", True)
    report = live.finish(auto_qa_report=app, problem=None, stopped=False)
    assert report["complete"] is True and report["result"] == "fail"
    assert report["progress"]["phase"] == "finished"
    assert report["progress"]["done"] == report["progress"]["total"] == INSTALL_CHECKS + 150 + 1
    assert [t["iteration"] for t in report["tests"] if t["id"] == "hw.wiring.sg2"] == list(range(1, 51))
    assert report["auto_qa"]["repeat"] == 50 and report["auto_qa"]["selection"] == ["hw.wiring"]
