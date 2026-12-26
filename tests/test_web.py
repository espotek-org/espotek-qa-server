import json
from pathlib import Path

import pytest
from results_tree import RUNNING, STOPPED, build

from espotek_qa.web.app import create_app


@pytest.fixture
def results(tmp_path: Path) -> Path:
    return build(tmp_path / "results")


@pytest.fixture
def client(results: Path):
    return create_app(results, results.parent / "requests", "k" * 48).test_client()


def test_pages_and_api_are_public(client):
    for path in ("/", "/runs/r1", "/runs/r1/linux-deb", "/api/runs", "/api/runs/latest", "/api/runs/r1/linux-deb",
                 "/agents", "/api/status", f"/runs/{RUNNING}", f"/runs/{RUNNING}/windows11"):
        assert client.get(path).status_code == 200, path


def test_crawlers_are_asked_to_stay_out(client):
    assert "Disallow: /" in client.get("/robots.txt").get_data(as_text=True)
    assert client.get("/").headers["X-Robots-Tag"] == "noindex, nofollow"


def test_a_pause_is_shown_with_its_reason(client, results):
    assert "Paused for work" not in client.get("/").text
    paused = {"reason": "new <b>host</b> version", "since": "2026-12-25T00:00:00+00:00",
              "until": "2126-12-25T00:00:00+00:00"}
    (results / "paused.json").write_text(json.dumps(paused))
    page = client.get("/").text
    assert "Paused for work on the tester since 2026-12-25 00:00:00" in page and "new &lt;b&gt;host" in page
    assert "until 2126-12-25 00:00:00" in page and client.get("/api/status").json["paused"] == paused
    (results / "paused.json").write_text(json.dumps(paused | {"until": "2026-12-25T01:00:00+00:00"}))  # ran out
    assert "Paused for work" not in client.get("/").text and client.get("/api/status").json["paused"] is None


def test_files_cannot_escape_the_results_dir(client):
    assert client.get("/files/r1/run.json").status_code == 200
    assert client.get("/files/../../../etc/passwd").status_code == 404


def test_files_a_build_wrote_cannot_run_scripts_on_the_site(client, results: Path):
    # a build under test writes what /files/ serves, and an .html file is served as a page
    (results / "r1" / "page.html").write_text("<script>fetch('/api/queue', {method: 'POST'})</script>")
    resp = client.get("/files/r1/page.html")
    assert resp.status_code == 200 and resp.mimetype == "text/html"
    assert resp.headers["Content-Security-Policy"] == "sandbox"
    assert client.get("/files/r1/run.json").headers["Content-Security-Policy"] == "sandbox"


def test_unknown_run_is_404(client):
    assert client.get("/runs/nope").status_code == 404
    assert client.get("/runs/r1/nope").status_code == 404


def test_a_partial_run_says_so(client):
    page = client.get(f"/runs/{RUNNING}").get_data(as_text=True)
    assert "Suite: standard level, tests hw.wiring, 3 times, so this is a partial run" in page
    assert "Started from the queue" in page
    assert "partial run: standard level, tests hw.wiring, 3 times" in client.get("/").get_data(as_text=True)


def test_a_run_from_before_requests_shows_nothing_about_its_request(client):
    assert "Suite:" not in client.get("/runs/r1").get_data(as_text=True)


def test_a_running_target_shows_its_progress(client):
    page = client.get(f"/runs/{RUNNING}/windows11").get_data(as_text=True)
    assert '<meta http-equiv="refresh" content="15">' in page
    # 3 install checks and 6 of 9 planned tests done, of 3 + 9 + the board check
    assert "<b>9 of 13 tests completed</b>, now running --auto-qa." in page
    assert "6/9 hw.wiring.sg2: fail (0.6 s)" in page
    assert "Not run yet (3)" in page
    assert "Tests so far" in page


def test_a_repeated_run_summarises_each_test(client):
    page = client.get(f"/runs/{RUNNING}/windows11").get_data(as_text=True)
    assert "Each test over 3 iterations" in page
    assert '<span class="out-of-range">1 of 3 passed</span><span class="muted">, 2 run so far</span>' in page


def test_a_finished_target_does_not_refresh(client):
    page = client.get("/runs/r1/windows11").get_data(as_text=True)
    assert "http-equiv" not in page and "Not run" not in page


def test_the_run_page_and_runs_list_show_progress(client):
    assert "9 of 13 tests completed, running --auto-qa" in client.get(f"/runs/{RUNNING}").get_data(as_text=True)
    home = client.get("/").get_data(as_text=True)
    assert "Running now" in home and "9 of 13 tests completed, running --auto-qa" in home


def test_a_stopped_target_says_how_far_it_got(client):
    page = client.get(f"/runs/{STOPPED}/windows11").get_data(as_text=True)
    assert '<span class="pill stopped">stopped</span>' in page and "http-equiv" not in page
    assert "The target was stopped with 7 of 15 tests completed." in page
    assert "Not run (8)" in page
    page = client.get(f"/runs/{STOPPED}/macos").get_data(as_text=True)
    assert "ended without a report: <b>not started: the run was stopped before this target</b>" in page
    assert '<span class="pill stopped">stopped</span>' in client.get(f"/runs/{STOPPED}").get_data(as_text=True)


def test_the_status_api_lists_whats_running(client):
    [run] = client.get("/api/status").get_json()["running"]
    assert run["run_id"] == RUNNING
    assert run["targets"][0]["progress"]["done"] == 9 and run["targets"][0]["progress"]["total"] == 13


def test_an_unfinished_report_is_served_by_the_api(client):
    body = client.get(f"/api/runs/{RUNNING}/windows11").get_json()
    assert body["complete"] is False and body["result"] is None and len(body["auto_qa"]["planned"]) == 9
