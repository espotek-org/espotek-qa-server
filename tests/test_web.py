import json
from pathlib import Path

import pytest
from espotek_qa.web.app import create_app


@pytest.fixture
def results(tmp_path: Path) -> Path:
    run = tmp_path / "r1"
    (run / "linux-deb").mkdir(parents=True)
    (run / "run.json").write_text(json.dumps({
        "run_id": "r1", "status": "done", "result": "pass", "started_at": "2026-11-23T08:00:00+00:00",
        "finished_at": "2026-11-23T09:00:00+00:00", 
        "release": {"tag": "unified-continuous", "name": "x", "commit": "c" * 40, "published_at": "2026-10-22",
                    "assets": {}},
        "request": {"source": {"kind": "release", "ref": None}, "targets": None, "level": "quick",
                    "tests": ["hw.gain"], "repeat": 1, "origin": "cli"},
        "targets": [{"id": "linux-deb", "asset": "a.deb", "status": "done", "result": "pass",
                     "counts": {"pass": 1, "fail": 0, "skip": 0, "error": 0}, "message": ""}],
    }))
    (run / "linux-deb" / "report.json").write_text(json.dumps({
        "result": "pass", "counts": {"pass": 1, "fail": 0, "skip": 0, "error": 0}, "asset": "a.deb", "auto_qa": None,
        "tests": [{"id": "t", "group": "g", "title": "T", "status": "pass", "duration_s": 1.0, "message": "",
                   "measurements": [], "artifacts": []}], "screenshots": [],
    }))
    (tmp_path / "index.json").write_text(json.dumps({"runs": [{
        "run_id": "r1", "status": "done", "result": "pass", "started_at": "2026-11-23T08:00:00+00:00",
        "finished_at": "x", "commit": "c" * 40, "tag": "unified-continuous",
        "targets": [{"id": "linux-deb", "result": "pass", "counts": None}]}]}))
    return tmp_path


@pytest.fixture
def client(results: Path):
    return create_app(results).test_client()


def test_pages_and_api_are_public(client):
    for path in ("/", "/runs/r1", "/runs/r1/linux-deb", "/api/runs", "/api/runs/latest", "/api/runs/r1/linux-deb",
                 "/agents"):
        assert client.get(path).status_code == 200, path


def test_crawlers_are_asked_to_stay_out(client):
    assert "Disallow: /" in client.get("/robots.txt").get_data(as_text=True)
    assert client.get("/").headers["X-Robots-Tag"] == "noindex, nofollow"


def test_files_cannot_escape_the_results_dir(client):
    assert client.get("/files/r1/run.json").status_code == 200
    assert client.get("/files/../../../etc/passwd").status_code == 404


def test_unknown_run_is_404(client):
    assert client.get("/runs/nope").status_code == 404
    assert client.get("/runs/r1/nope").status_code == 404


def test_a_partial_run_says_so(client):
    page = client.get("/runs/r1").get_data(as_text=True)
    assert "Suite: quick level, tests hw.gain, so this is a partial run" in page
    assert "Started by hand with qa run." in page
