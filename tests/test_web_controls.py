"""Queueing, cancelling and stopping runs from the results site. The site only writes spool
files; these tests read back what it wrote."""

import os
from pathlib import Path

import pytest
from markupsafe import escape
from results_tree import LOW_QUEUED, QUEUED, RUNNING, STOPPED, TIMED_OUT, build

from espotek_qa import spool
from espotek_qa.request import RunRequest, Source
from espotek_qa.web.app import KEY_COOKIE, create_app

KEY = "0123456789abcdef" * 3

FORM = {"source": "release", "branch": "", "level": "quick", "tests": "hw.gain, *_831hz", "repeat": "5",
        "targets": ["windows11", "macos"]}


@pytest.fixture
def results(tmp_path: Path) -> Path:
    return build(tmp_path / "results")


@pytest.fixture
def spool_dir(results: Path) -> Path:
    return results.parent / "requests"


@pytest.fixture
def stranger(results: Path, spool_dir: Path):
    """A visitor without the API key."""
    return create_app(results, spool_dir, KEY).test_client()


@pytest.fixture
def client(results: Path, spool_dir: Path):
    """A browser the API key was entered in."""
    client = create_app(results, spool_dir, KEY).test_client()
    assert client.post("/key", data={"key": f" {KEY}\n"}).status_code == 303
    return client


def sent(spool_dir: Path) -> list:
    return [c for c in spool.pending(spool_dir) if c != spool.Cancel("0" * 15 + "8")]  # the tree's own


def test_the_home_page_shows_the_queue_and_the_form(client):
    page = client.get("/").get_data(as_text=True)
    assert f'action="/queue/{QUEUED}/cancel"' in page and "Cancel and stop its run" in page
    assert "The tester hasn't read this yet." in page  # the pending cancel
    assert "an identical request (0000000000000001) is already waiting in the queue" in page
    assert f'<a class="mono" href="/runs/{STOPPED}">' in page
    assert "the request file was refused: not JSON" in page
    assert '<input type="checkbox" name="targets" value="windows7-x86"' in page
    assert "At most 10 requests can wait at once, not counting the owner's low-priority background runs" in page
    # suggestions from the newest full run that finished, without the server's own checks
    assert '<option value="hw.trigger.ch1_rising">' in page and "install.files" not in page


def test_the_queue_shows_low_priority_runs_after_the_rest_and_marked(client):
    page = client.get("/").get_data(as_text=True)
    # queued before QUEUED, but listed (and started) after it
    assert page.index(f'action="/queue/{QUEUED}/cancel"') < page.index(f'action="/queue/{LOW_QUEUED}/cancel"')
    low = page[page.index("<summary>1 low-priority background run waiting</summary>"):]
    assert ('<span class="pill queued">queued</span> <span class="pill low">low priority</span> '
            f'<span class="mono">{LOW_QUEUED}</span>: quick level, tests hw.stream.*, 20 times') in low
    assert page.count('<span class="pill low">low priority</span>') == 2  # the waiting one, and TIMED_OUT


def test_the_queue_says_what_the_low_priority_limit_did(client):
    page = client.get("/").get_data(as_text=True)
    assert "which start only when nothing else is waiting and are stopped after 50 minutes" in page
    history = page[page.index("What the queue did lately"):]
    row = history[history.index(f'<span class="mono">{TIMED_OUT}</span>'):]
    row = row[:row.index("</tr>")]
    assert '<span class="pill low">low priority</span>' in row and '<span class="pill stopped">stopped</span>' in row
    assert "exceeded the 50 min limit for low-priority runs and was asked to stop" in row


def test_queueing_a_run_writes_one_request_and_redirects(client, spool_dir: Path):
    resp = client.post("/queue", data=FORM)
    assert resp.status_code == 303
    item_id = resp.headers["Location"].removeprefix("/?queued=").removesuffix("#queue")
    assert spool.ID.fullmatch(item_id)
    assert sent(spool_dir) == [spool.Queue(item_id, RunRequest(
        Source("release", None), targets=("windows11", "macos"), level="quick", tests=("hw.gain", "*_831hz"),
        repeat=5, origin="web"), "normal")]
    page = client.get(resp.headers["Location"]).get_data(as_text=True)
    assert f"Request {item_id} was sent." in page


def test_the_site_only_queues_at_normal_priority(client, spool_dir: Path):
    assert client.post("/queue", data=FORM | {"priority": "low"}).status_code == 303
    assert [c.priority for c in sent(spool_dir)] == ["normal"]
    resp = client.post("/api/queue", json={"source": {"kind": "release", "ref": None}, "priority": "low"})
    assert resp.status_code == 400 and resp.get_json()["error"].startswith("unknown keys ['priority']")
    assert len(sent(spool_dir)) == 1


def test_a_low_priority_file_from_another_account_shows_as_refused(client, spool_dir: Path, monkeypatch):
    # what the site (account qaweb) sees of a low-priority file that it, not the admin account, wrote
    monkeypatch.setattr(spool, "spool_owner_uid", lambda d: os.getuid() + 1)
    spool.write(spool_dir, spool.Queue("e" * 16, RunRequest(Source("release", None), origin="web"), "low"))
    refused = {"action": "refused", "id": "e" * 16,
               "reason": "only the tester's admin account (the spool directory's owner) may queue at low priority, "
                         "and this file has another owner"}
    assert refused in client.get("/api/status").get_json()["pending"]
    assert f"a request file the tester will refuse: {escape(refused['reason'])}" in client.get("/").get_data(
        as_text=True)


def test_a_qa_release_branch_and_no_targets(client, spool_dir: Path):
    assert client.post("/queue", data=FORM | {"source": "qa-release", "branch": " qa/pr470 ", "targets": [],
                                              "tests": "", "repeat": "1", "level": "standard"}).status_code == 303
    [cmd] = sent(spool_dir)
    assert cmd.request == RunRequest(Source("qa-release", "qa/pr470"), origin="web")


@pytest.mark.parametrize("fields, message", [
    ({"tests": "hw.gain;reboot"}, "test item &#39;hw.gain;reboot&#39; is not an id"),
    ({"source": "qa-release", "branch": "unified-app"}, "is not of the form qa/&lt;name&gt;"),
    ({"source": "branch"}, "choose the published release or a QA release branch"),
    ({"repeat": "lots"}, "repeat must be a whole number from 1 to 200, got &#39;lots&#39;"),
    ({"repeat": "201"}, "repeat must be a whole number from 1 to 200"),
    ({"level": "extreme"}, "level &#39;extreme&#39; is not one of"),
    ({"targets": ["windows12"]}, "unknown targets"),
])
def test_a_bad_request_gets_a_specific_message_and_writes_nothing(client, spool_dir: Path, fields, message):
    resp = client.post("/queue", data=FORM | fields)
    page = resp.get_data(as_text=True)
    assert resp.status_code == 400 and message in page
    assert "<details id=\"queue-form\" style=\"margin-top: 16px;\" open>" in page  # the form stays open, filled in
    assert sent(spool_dir) == []


def test_an_identical_request_is_refused(client, spool_dir: Path):
    # the tree's queued request: the published release, quick level, *_831hz
    resp = client.post("/queue", data=FORM | {"tests": "*_831hz", "repeat": "1", "targets": []})
    assert resp.status_code == 409
    assert f"Not queued: an identical request ({QUEUED}) is already waiting in the queue." in resp.get_data(
        as_text=True)
    assert client.post("/queue", data=FORM).status_code == 303
    assert client.post("/queue", data=FORM).status_code == 409  # identical to the one still in the spool


def test_an_eleventh_request_is_refused(client, spool_dir: Path):
    for i in range(2, 11):  # the tree has one waiting already, and one at low priority, which isn't counted
        assert client.post("/queue", data=FORM | {"repeat": str(i)}).status_code == 303
    resp = client.post("/queue", data=FORM | {"repeat": "11"})
    assert resp.status_code == 409
    assert "the queue already holds 10 waiting requests, the most it takes" in resp.get_data(as_text=True)
    assert len(sent(spool_dir)) == 9


def test_a_post_from_another_site_is_refused(client, spool_dir: Path):
    assert client.post("/queue", data=FORM, headers={"Origin": "https://evil.example"}).status_code == 403
    assert client.post("/queue", data=FORM, headers={"Origin": "null"}).status_code == 403
    assert client.post(f"/runs/{RUNNING}/stop", headers={"Origin": "https://evil.example"}).status_code == 403
    assert sent(spool_dir) == []
    assert client.post("/queue", data=FORM, headers={"Origin": "http://localhost"}).status_code == 303


def test_cancel(client, spool_dir: Path):
    resp = client.post(f"/queue/{QUEUED}/cancel")
    assert resp.status_code == 303 and resp.headers["Location"] == f"/?cancel={QUEUED}#queue"
    assert sent(spool_dir) == [spool.Cancel(QUEUED)]
    assert client.post("/queue/..%2f..%2fetc/cancel").status_code == 404
    assert client.post("/queue/ABCDEF0123456789/cancel").status_code == 404


def test_stop_takes_two_deliberate_clicks_and_no_script(client, spool_dir: Path):
    page = client.get(f"/runs/{RUNNING}").get_data(as_text=True)
    assert "<details" in page and "<summary>Stop this run</summary>" in page
    assert f'<form class="panel box" method="post" action="/runs/{RUNNING}/stop"' in page and "<script" not in page
    assert "Stop this run" not in client.get(f"/runs/{STOPPED}").get_data(as_text=True)
    resp = client.post(f"/runs/{RUNNING}/stop")
    assert resp.status_code == 303 and resp.headers["Location"] == f"/runs/{RUNNING}?stop=sent"
    assert sent(spool_dir) == [spool.Stop(RUNNING)]
    assert "The stop was sent." in client.get(resp.headers["Location"]).get_data(as_text=True)


def test_a_finished_or_unknown_run_cannot_be_stopped(client, spool_dir: Path):
    assert client.post(f"/runs/{STOPPED}/stop").status_code == 409
    assert client.post("/runs/20991231-000000-0000000/stop").status_code == 404
    assert client.post("/runs/r1/stop").status_code == 404
    assert sent(spool_dir) == []


def test_the_run_page_shows_what_came_of_a_stop(client):
    assert f"run {STOPPED} was asked to stop" in client.get(f"/runs/{STOPPED}").get_data(as_text=True)


# --- the API key ----------------------------------------------------------------------------


def test_every_post_route_needs_the_key(stranger, spool_dir: Path):
    """Walks the app's own routes, so that one added later is covered too."""
    params = {"item_id": QUEUED, "run_id": RUNNING}
    posts = [r for r in stranger.application.url_map.iter_rules() if "POST" in r.methods and r.rule != "/key"]
    assert len(posts) == 6
    for rule in posts:
        path = stranger.application.url_map.bind("localhost").build(
            rule.endpoint, {a: params[a] for a in rule.arguments}, method="POST")
        for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": f"Bearer {KEY}x"},
                        {"Authorization": f"Basic {KEY}"}, {"Authorization": "Bearer"},
                        {"Cookie": f"{KEY_COOKIE}=wrong"}, {"X-Api-Key": KEY}):
            resp = stranger.post(path, data=FORM, headers=headers)
            assert resp.status_code == 401, (path, headers)
        if path.startswith("/api/"):
            assert "Authorization: Bearer" in resp.get_json()["error"]
            assert resp.headers["WWW-Authenticate"] == "Bearer"
    assert sent(spool_dir) == []


def test_the_key_as_a_bearer_token_opens_the_api(stranger, spool_dir: Path):
    auth = {"Authorization": f"Bearer {KEY}"}
    body = {"source": {"kind": "qa-release", "ref": "qa/x"}}
    assert stranger.post("/api/queue", json=body, headers=auth).status_code == 202
    assert stranger.post(f"/api/queue/{QUEUED}/cancel", headers=auth).status_code == 202
    assert [type(c) for c in sent(spool_dir)] == [spool.Queue, spool.Cancel]
    assert stranger.post("/api/queue", json=body).status_code == 401  # the token isn't remembered


def test_a_stranger_sees_the_results_and_no_controls(stranger):
    page = stranger.get("/").get_data(as_text=True)
    assert "<form" not in page and "Queue a run" not in page and '<a href="/key">API key</a>' in page
    assert QUEUED in page  # the queue itself stays public
    assert "Stop this run" not in stranger.get(f"/runs/{RUNNING}").get_data(as_text=True)


def test_entering_the_key(stranger):
    resp = stranger.post("/key", data={"key": "guess"})
    assert resp.status_code == 401 and "That isn&#39;t the API key." in resp.get_data(as_text=True)
    assert "Set-Cookie" not in resp.headers
    resp = stranger.post("/key", data={"key": KEY}, base_url="https://qa-results.example")
    assert resp.status_code == 303
    for attribute in ("Secure", "HttpOnly", "SameSite=Strict"):
        assert attribute in resp.headers["Set-Cookie"]
    page = stranger.get("/key", base_url="https://qa-results.example").get_data(as_text=True)
    assert "This browser has the key" in page and KEY not in page


# --- the JSON API ---------------------------------------------------------------------------


def test_api_queue(client, spool_dir: Path):
    resp = client.post("/api/queue", json={"source": {"kind": "qa-release", "ref": "qa/x"}, "tests": ["hw.gain"],
                                           "repeat": 3})
    assert resp.status_code == 202
    body = resp.get_json()
    assert body["status"] == "sent" and body["request"]["origin"] == "web" and body["request"]["level"] == "standard"
    assert sent(spool_dir) == [spool.Queue(body["id"], RunRequest.from_json(body["request"]), "normal")]
    again = client.post("/api/queue", json={"source": {"kind": "qa-release", "ref": "qa/x"}, "tests": ["hw.gain"],
                                            "repeat": 3})
    assert again.status_code == 409 and "identical request" in again.get_json()["error"]


@pytest.mark.parametrize("body, message", [
    ({"level": "quick"}, "source is required"),
    ({"source": {"kind": "release", "ref": None}, "origin": "cli"}, "unknown keys ['origin']"),
    ({"source": {"kind": "release", "ref": None}, "tests": "hw.gain"}, "tests must be a list or null"),
    ([1, 2], "the body must be a JSON object"),
])
def test_api_queue_refuses_bad_requests(client, spool_dir: Path, body, message):
    resp = client.post("/api/queue", json=body)
    assert resp.status_code == 400 and message in resp.get_json()["error"]
    assert sent(spool_dir) == []


def test_api_queue_refuses_a_body_that_is_not_json(client):
    resp = client.post("/api/queue", data="source=release", content_type="application/x-www-form-urlencoded")
    assert resp.status_code == 400 and resp.get_json()["error"] == "the body must be a JSON object"


def test_api_cancel_and_stop(client, spool_dir: Path):
    assert client.post(f"/api/queue/{QUEUED}/cancel").status_code == 202
    assert client.post("/api/queue/nope/cancel").status_code == 404
    assert client.post(f"/api/runs/{RUNNING}/stop").get_json() == {"run_id": RUNNING, "status": "sent"}
    assert client.post(f"/api/runs/{STOPPED}/stop").status_code == 409
    assert sent(spool_dir) == [spool.Cancel(QUEUED), spool.Stop(RUNNING)]


def test_api_status_has_the_queue(client):
    body = client.get("/api/status").get_json()
    assert [r["run_id"] for r in body["running"]] == [RUNNING]
    assert [(i["status"], i["priority"]) for i in body["queue"]["items"]] == [
        ("done", "low"), ("done", "normal"), ("rejected", "normal"), ("running", "normal"), ("queued", "low"),
        ("queued", "normal")]
    assert body["pending"] == [{"action": "cancel", "id": "0" * 15 + "8"}]


def test_controls_are_documented_for_agents(client):
    text = client.get("/agents").get_data(as_text=True)
    for route in ("POST /api/queue", "POST /api/queue/<id>/cancel", "POST /api/runs/<run_id>/stop"):
        assert route in text
    assert "read-only" not in text
    assert "Authorization: Bearer <key>" in text and KEY not in text


def test_agents_are_told_what_low_priority_means(client):
    text = " ".join(client.get("/agents").get_data(as_text=True).split())
    assert "Low-priority items are the owner's background exploration" in text
    assert "only when no normal item is waiting and nothing that goes before the queue is waiting" in text
    assert ("each low-priority run has a hard time limit: 50 minutes after it started it is asked to stop" in text)
    assert "if it is still running 10 minutes after that, it is killed" in text


def test_a_bad_file_waiting_in_the_spool_does_not_break_the_page(client, spool_dir: Path):
    (spool_dir / "9-z.json").write_text('{"action": "queue", "id": "0123456789abcdef", "request": {"argv": ["sh"]}}')
    (spool_dir / "9-zz.json").symlink_to(spool_dir.parent / "results" / "index.json")
    page = client.get("/").get_data(as_text=True)
    assert "a request file the tester will refuse: a symbolic link, not a request file" in page
    assert client.post("/queue", data=FORM).status_code == 303
