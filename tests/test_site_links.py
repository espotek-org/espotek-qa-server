"""Every link on every page of the results site leads somewhere: a results tree shaped like the
tester's real output (results_tree.py: a finished run with every kind of target, and a partial
run in progress) is crawled page by page."""

import json
import os
import stat
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlparse

import pytest
from results_tree import RUNNING, STOPPED, build

from espotek_qa.guest import make_public
from espotek_qa.web.app import create_app

@pytest.fixture
def results(tmp_path: Path) -> Path:
    return build(tmp_path / "results")


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag, attrs):
        self.links += [v for k, v in attrs if k in ("href", "src") and v]


def test_every_link_on_every_page_resolves(results: Path):
    client = create_app(results, results.parent / "requests", "k" * 48).test_client()
    seen = {"/", "/key", "/agents", "/api/runs", "/api/runs/latest", "/api/runs/r1", "/api/runs/r1/windows11",
            "/api/status", f"/api/runs/{RUNNING}/windows11"}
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
    assert f"/runs/{RUNNING}/macos" in seen  # the pending target's page
    assert f"/runs/{STOPPED}/windows11" in seen and f"/runs/{STOPPED}/macos" in seen
    assert f"/files/{RUNNING}/windows11/auto-qa/plots/hw.wiring.sg2.png" in seen
    assert not any(p.startswith("/files/r1/macos/logs/") and p.endswith(("serial.log", "vmware.log")) for p in seen)


def test_a_nan_measurement_shows_as_out_of_range(results: Path):
    page = create_app(results, results.parent / "requests", "k" * 48).test_client().get("/runs/r1/windows11").get_data(as_text=True)
    assert '<td class="mono out-of-range">NaN s</td>' in page


def test_an_artifact_that_was_never_saved_is_not_a_link(results: Path):
    page = create_app(results, results.parent / "requests", "k" * 48).test_client().get("/runs/r1/linux-deb").get_data(as_text=True)
    assert "app stdout/stderr (not saved" in page


def test_a_target_that_ended_without_a_report_says_why(results: Path):
    page = create_app(results, results.parent / "requests", "k" * 48).test_client().get("/runs/r1/windows10").get_data(as_text=True)
    assert "ended without a report: <b>the tester stopped during this run</b>" in page


def test_api_lists_a_targets_logs(results: Path):
    body = create_app(results, results.parent / "requests", "k" * 48).test_client().get("/api/runs/r1/macos").get_json()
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
