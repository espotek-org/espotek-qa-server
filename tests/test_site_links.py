"""Every link on every page of the results site leads somewhere: a results tree shaped like the
tester's real output (a Windows target with plots, screenshots, VM screens and a NaN measurement,
a macOS target without VM logs, a target that broke, one still pending) is crawled page by page."""

import json
import os
import stat
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

import pytest
from espotek_qa.guest import make_public
from espotek_qa.web.app import create_app

COUNTS = {"pass": 1, "fail": 1, "skip": 0, "error": 0}
RELEASE = {"tag": "unified-continuous", "name": "x", "commit": "c" * 40, "published_at": "2026-11-27T00:00:00Z",
           "assets": {"Labrador-for-Windows.exe": {"size": 4e7, "sha256": "a" * 64, "updated_at": "2026-11-27T00:00"}}}


def write(path: Path, data: dict | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data))


def report(result: str, tests: list[dict], screenshots: list[dict]) -> dict:
    return {"result": result, "counts": COUNTS, "asset": "a", "auto_qa": None, "tests": tests,
            "screenshots": screenshots}


@pytest.fixture
def results(tmp_path: Path) -> Path:
    run = tmp_path / "r1"
    targets = []

    # Windows: everything the app writes, as pulled off the guest
    w = run / "windows11"
    for p in ("logs/install.log", "logs/auto-qa.log", "logs/inno-install.log", "logs/serial.log", "logs/vmware.log",
              "auto-qa/progress.log", "auto-qa/plots/hw_trigger_CH1.png", "auto-qa/captures/hw_trigger.csv",
              "auto-qa/screenshots/gui_desktop.png", "vm-screens/0000.png"):
        write(w / p, "x")
    write(w / "vm-screens" / "index.json", {"screens": [{"path": "vm-screens/0000.png", "t_s": 0.0, "caption": "c"}]})
    write(w / "report.json", report("fail", [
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
    targets.append({"id": "windows11", "asset": "a", "status": "done", "result": "fail", "counts": COUNTS,
                    "message": ""})

    # macOS runs natively: no serial or VMware logs, no VM screens
    m = run / "macos"
    for p in ("logs/install.log", "logs/auto-qa.log", "auto-qa/progress.log"):
        write(m / p, "x")
    write(m / "report.json", report("pass", [], []))
    targets.append({"id": "macos", "asset": "a", "status": "done", "result": "pass", "counts": COUNTS,
                    "message": ""})

    # a target whose session broke before --auto-qa wrote anything
    e = run / "linux-deb"
    for p in ("logs/install.log", "logs/error.txt"):
        write(e / p, "x")
    # reports from before 28 Nov 2026 name the app's logs even when neither was saved
    write(e / "report.json", report("error", [
        {"id": "auto_qa.run", "group": "auto_qa", "title": "t", "status": "error", "duration_s": 0,
         "message": "the VM died", "measurements": [],
         "artifacts": [{"path": "logs/auto-qa.log", "kind": "log", "caption": "app stdout/stderr"}]}], []))
    targets.append({"id": "linux-deb", "asset": "a", "status": "done", "result": "error", "counts": COUNTS,
                    "message": "the VM died"})

    targets.append({"id": "linux-appimage", "asset": "a", "status": "pending", "result": None, "counts": None,
                    "message": ""})
    # a target of a run that stopped early ends without a report
    targets.append({"id": "windows10", "asset": "a", "status": "done", "result": "error", "counts": None,
                    "message": "the tester stopped during this run"})
    write(run / "run.json", {"run_id": "r1", "status": "running", "result": None, "release": RELEASE,
                             "request": None, "started_at": "2026-11-28T00:00:00+00:00", "finished_at": None, "targets": targets})
    write(tmp_path / "index.json", {"runs": [{
        "run_id": "r1", "status": "running", "result": None, "started_at": "2026-11-28T00:00:00+00:00",
        "finished_at": None, "commit": "c" * 40, "tag": "unified-continuous",
        "targets": [{"id": t["id"], "result": t["result"], "counts": t["counts"]} for t in targets]}]})
    return tmp_path


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.links += [v for k, v in attrs if k in ("href", "src") and v]


def test_every_link_on_every_page_resolves(results: Path):
    client = create_app(results).test_client()
    seen = {"/", "/agents", "/api/runs", "/api/runs/latest", "/api/runs/r1", "/api/runs/r1/windows11"}
    queue = sorted(seen)
    broken = []
    while queue:
        path = queue.pop()
        resp = client.get(path)
        if resp.status_code != 200:
            broken.append((resp.status_code, path))
            continue
        if resp.mimetype != "text/html":
            continue
        parser = Links()
        parser.feed(resp.get_data(as_text=True))
        for link in parser.links:
            u = urlparse(link)
            if u.netloc or not u.path.startswith("/") or u.path in seen:
                continue
            seen.add(u.path)
            queue.append(u.path)
    assert not broken
    # the crawl reached the files the pages are meant to show
    assert "/files/r1/windows11/auto-qa/plots/hw_trigger_CH1.png" in seen
    assert "/files/r1/windows11/logs/vmware.log" in seen
    assert "/files/r1/linux-deb/logs/error.txt" in seen
    assert not any(p.startswith("/files/r1/macos/logs/") and p.endswith(("serial.log", "vmware.log")) for p in seen)


def test_a_nan_measurement_shows_as_out_of_range(results: Path):
    page = create_app(results).test_client().get("/runs/r1/windows11").get_data(as_text=True)
    assert '<td class="mono out-of-range">NaN s</td>' in page


def test_an_artifact_that_was_never_saved_is_not_a_link(results: Path):
    page = create_app(results).test_client().get("/runs/r1/linux-deb").get_data(as_text=True)
    assert "app stdout/stderr (not saved" in page


def test_a_target_that_ended_without_a_report_says_why(results: Path):
    page = create_app(results).test_client().get("/runs/r1/windows10").get_data(as_text=True)
    assert "ended without a report: <b>the tester stopped during this run</b>" in page


def test_api_lists_a_targets_logs(results: Path):
    body = create_app(results).test_client().get("/api/runs/r1/macos").get_json()
    assert body["logs"] == ["logs/auto-qa.log", "logs/install.log"]


def test_pulled_files_are_made_readable_by_every_account(tmp_path: Path):
    # what scp leaves behind when Windows' sshd reports 700 directories and 600 files
    d = tmp_path / "out" / "plots"
    d.mkdir(parents=True)
    (d / "p.png").write_text("x")
    os.chmod(d / "p.png", 0o600)
    os.chmod(d, 0o700)
    os.chmod(tmp_path / "out", 0o700)
    make_public(tmp_path / "out")
    assert stat.S_IMODE(os.stat(tmp_path / "out").st_mode) == 0o755
    assert stat.S_IMODE(os.stat(d).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(d / "p.png").st_mode) == 0o644
