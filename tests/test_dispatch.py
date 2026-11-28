"""`qa dispatch` against a scratch QA home. The child `qa run` is a stand-in that behaves like
one as far as the dispatcher can tell: it holds the run lock, records state/running.json,
writes a run.json, prints the run's directory, and stops cleanly on SIGTERM."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from espotek_qa import spool
from espotek_qa.config import Paths
from espotek_qa.dispatch import STALE_TMP_S, Dispatcher
from espotek_qa.locks import flock
from espotek_qa.request import RunRequest, Source

STANDIN = r'''
import fcntl, json, os, signal, sys, time
from pathlib import Path
home, mode, request = Path(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])
if mode == "fail-early":
    print("qa run: error: no successful qa-release.yml run on qa/nothing", file=sys.stderr)
    sys.exit(1)
stopped = False
def term(signum, frame):
    global stopped
    stopped = True
signal.signal(signal.SIGTERM, term)
lock = open(home / "state" / "run.lock", "a")
fcntl.flock(lock, fcntl.LOCK_EX)
run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(4).hex()[:7]
run = home / "results.noindex" / run_id
run.mkdir(parents=True)
(home / "state" / "running.json").write_text(json.dumps({"run_id": run_id, "pid": os.getpid()}))
deadline = time.monotonic() + 20
while mode == "wait" and not stopped and time.monotonic() < deadline:
    time.sleep(0.02)
result = "stopped" if stopped else "pass" if request["repeat"] == 1 else "fail"
(run / "run.json").write_text(json.dumps({"run_id": run_id, "result": result}))
(home / "state" / "running.json").unlink()
print(run)
sys.exit(143 if stopped else 0)
'''


@pytest.fixture
def home(tmp_path: Path) -> Path:
    for d in ("requests", "results.noindex", "state"):
        (tmp_path / d).mkdir()
    (tmp_path / "standin.py").write_text(STANDIN)
    return tmp_path


def standin(home: Path, mode: str = "quick"):
    return lambda request: [sys.executable, str(home / "standin.py"), str(home), mode, json.dumps(request.to_json())]


def dispatcher(home: Path, mode: str = "quick") -> Dispatcher:
    return Dispatcher(Paths(home), child_argv=standin(home, mode), poll_s=0.01)


def request(**fields) -> RunRequest:
    return RunRequest(Source("release", None), origin="web", **fields)


def drive(d: Dispatcher, until, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while not until():
        assert time.monotonic() < deadline, "timed out"
        d.step()
        time.sleep(0.02)


def item(d: Dispatcher, item_id: str) -> dict:
    return next(i for i in d.state["items"] if i["id"] == item_id)


def view(home: Path) -> dict:
    return json.loads((home / "results.noindex" / "queue.json").read_text())


def test_a_queued_request_runs_and_records_its_run(home: Path):
    d = dispatcher(home)
    spool.write(home / "requests", spool.Queue("a" * 16, request()))
    d.step()
    assert list((home / "requests").iterdir()) == []  # every spool file is deleted
    assert item(d, "a" * 16)["status"] == "running"
    drive(d, lambda: item(d, "a" * 16)["status"] != "running")
    done = item(d, "a" * 16)
    assert (done["status"], done["result"], done["message"]) == ("done", "pass", "")
    assert (home / "results.noindex" / done["run_id"] / "run.json").exists()
    assert view(home)["items"] == d.state["items"] and view(home)["max_queued"] == 10
    assert d.idle()


def test_nothing_starts_while_another_run_holds_the_run_lock(home: Path):
    d = dispatcher(home)
    spool.write(home / "requests", spool.Queue("a" * 16, request()))
    with flock(home / "state" / "run.lock", "run"):  # the poll, say
        d.step()
        d.step()
        assert item(d, "a" * 16)["status"] == "queued" and d.child is None and not d.idle()
    drive(d, lambda: item(d, "a" * 16)["status"] == "done")


def test_the_queue_takes_ten_and_refuses_duplicates(home: Path):
    d = dispatcher(home)
    with flock(home / "state" / "run.lock", "run"):
        for i in range(11):
            spool.write(home / "requests", spool.Queue(f"{i:016x}", request(repeat=i + 1)))
        spool.write(home / "requests", spool.Queue("d" * 16, request(repeat=3)))  # the same as the 3rd
        spool.write(home / "requests", spool.Queue(f"{0:016x}", request(level="quick")))  # an id used before
        d.step()
    statuses = [(i["id"][-2:], i["status"]) for i in d.state["items"]]
    assert statuses[:10] == [(f"{i:02x}", "queued") for i in range(10)]
    assert item(d, f"{10:016x}")["message"] == "the queue already holds 10 waiting requests, the most it takes"
    # with the queue full, a duplicate gets the same answer as any other request
    assert item(d, "d" * 16)["message"] == "the queue already holds 10 waiting requests, the most it takes"
    assert d.state["actions"][-1] | {"at": None} == {
        "at": None, "action": "queue", "subject": f"{0:016x}", "status": "rejected",
        "message": "a request with this id was sent before"}


def test_a_duplicate_is_refused_while_there_is_room(home: Path):
    d = dispatcher(home)
    with flock(home / "state" / "run.lock", "run"):
        spool.write(home / "requests", spool.Queue("a" * 16, request(repeat=2)))
        spool.write(home / "requests", spool.Queue("b" * 16, request(repeat=2)))
        d.step()
    assert item(d, "b" * 16)["message"] == f"an identical request ({'a' * 16}) is already waiting in the queue"


def test_cancel_removes_a_request_that_has_not_started(home: Path):
    d = dispatcher(home)
    with flock(home / "state" / "run.lock", "run"):
        spool.write(home / "requests", spool.Queue("a" * 16, request()))
        spool.write(home / "requests", spool.Cancel("a" * 16))
        spool.write(home / "requests", spool.Cancel("f" * 16))
        d.step()
    assert (item(d, "a" * 16)["status"], item(d, "a" * 16)["message"]) == ("cancelled", "cancelled before it started")
    assert [(a["subject"], a["status"]) for a in d.state["actions"]] == [("a" * 16, "done"), ("f" * 16, "rejected")]
    assert d.idle()


def test_cancelling_a_started_request_stops_its_run(home: Path):
    d = dispatcher(home, mode="wait")
    spool.write(home / "requests", spool.Queue("a" * 16, request()))
    drive(d, lambda: (home / "state" / "running.json").exists())
    spool.write(home / "requests", spool.Cancel("a" * 16))
    drive(d, lambda: item(d, "a" * 16)["status"] != "running")
    i = item(d, "a" * 16)
    assert (i["status"], i["result"]) == ("cancelled", "stopped")
    assert i["message"] == "cancelled while it ran, so its run was stopped"


def test_stop_signals_a_run_whoever_started_it(home: Path):
    d = dispatcher(home)
    spool.write(home / "requests", spool.Stop("20261128-051028-dba7a80"))
    d.step()
    assert d.state["actions"][-1]["message"] == "run 20261128-051028-dba7a80 isn't running: no run is in progress"
    # `qa run` started by hand over ssh
    proc = subprocess.Popen(standin(home, "wait")(request()), stdout=subprocess.PIPE, text=True)
    deadline = time.monotonic() + 10
    while not (home / "state" / "running.json").exists():
        assert time.monotonic() < deadline
        time.sleep(0.02)
    run_id = json.loads((home / "state" / "running.json").read_text())["run_id"]
    spool.write(home / "requests", spool.Stop("20261128-051028-dba7a80"))
    d.step()
    assert d.state["actions"][-1]["message"] == f"run 20261128-051028-dba7a80 isn't running (run {run_id} is)"
    spool.write(home / "requests", spool.Stop(run_id))
    d.step()
    assert d.state["actions"][-1]["message"] == f"run {run_id} was asked to stop"
    assert proc.wait(timeout=10) == 143
    assert json.loads((home / "results.noindex" / run_id / "run.json").read_text())["result"] == "stopped"


def test_a_stale_running_json_without_the_lock_is_not_trusted(home: Path):
    (home / "state" / "running.json").write_text(json.dumps({"run_id": "20261128-051028-dba7a80", "pid": 1}))
    d = dispatcher(home)
    spool.write(home / "requests", spool.Stop("20261128-051028-dba7a80"))
    d.step()
    assert d.state["actions"][-1]["status"] == "rejected"


def test_bad_files_are_deleted_and_recorded_and_never_run(home: Path):
    spool_dir = home / "requests"
    (spool_dir / "1-a.json").write_text("{not json")
    (spool_dir / "2-b.json").write_text(json.dumps({"action": "cancel", "id": "a" * 16, "x": "y" * 5000}))
    (spool_dir / "3-c.json").symlink_to(home / "standin.py")
    (spool_dir / "4-d.json").write_text(json.dumps(
        {"action": "queue", "id": "e" * 16, "request": request().to_json() | {"tests": ["$(reboot)"]}}))
    d = dispatcher(home)
    d.step()
    assert list(spool_dir.iterdir()) == [] and d.child is None and d.state["items"] == []
    messages = [(a["subject"], a["message"].split(": ", 1)[1]) for a in d.state["actions"]]
    assert [m[0] for m in messages] == ["1-a.json", "2-b.json", "3-c.json", "e" * 16]
    assert messages[1][1] == "larger than 4096 bytes" and messages[2][1] == "a symbolic link, not a request file"
    assert "'$(reboot)' is not an id" in messages[3][1]


def test_a_request_that_starts_no_run_fails_with_the_reason(home: Path):
    d = dispatcher(home, mode="fail-early")
    spool.write(home / "requests", spool.Queue("a" * 16, request()))
    d.step()
    drive(d, lambda: item(d, "a" * 16)["status"] not in ("queued", "running"))
    i = item(d, "a" * 16)
    assert i["status"] == "failed" and i["run_id"] is None
    assert i["message"] == ("qa run exited 1 without starting a run: "
                            "qa run: error: no successful qa-release.yml run on qa/nothing")


def test_an_item_left_running_by_an_earlier_dispatcher_is_closed(home: Path):
    (home / "logs" / "queue").mkdir(parents=True)
    (home / "logs" / "queue" / f"{'a' * 16}.out").write_text(f"{home}/results.noindex/20261128-051028-dba7a80\n")
    (home / "logs" / "queue" / f"{'a' * 16}.log").write_text("")
    (home / "results.noindex" / "20261128-051028-dba7a80").mkdir()
    (home / "results.noindex" / "20261128-051028-dba7a80" / "run.json").write_text(json.dumps({"result": "fail"}))
    (home / "state" / "queue.json").write_text(json.dumps({"actions": [], "items": [{
        "id": "a" * 16, "request": request().to_json(), "status": "running", "message": "",
        "queued_at": "q", "started_at": "s", "finished_at": None, "run_id": None, "result": None}]}))
    d = dispatcher(home)
    d.recover()
    i = item(d, "a" * 16)
    assert (i["status"], i["run_id"], i["result"]) == ("failed", "20261128-051028-dba7a80", "fail")
    assert i["message"].startswith("the dispatcher that started this run ended while it ran")


def test_temporary_files_are_left_to_their_writer_until_they_are_stale(home: Path):
    fresh, stale = home / "requests" / ".1-a.json.tmp", home / "requests" / ".2-b.json.tmp"
    fresh.write_text("{")
    stale.write_text("{")
    old = time.time() - STALE_TMP_S - 5
    os.utime(stale, (old, old))
    d = dispatcher(home)
    d.step()
    assert fresh.exists() and not stale.exists() and d.idle()


def test_history_is_trimmed(home: Path):
    d = dispatcher(home)
    with flock(home / "state" / "run.lock", "run"):
        for i in range(30):
            spool.write(home / "requests", spool.Queue(f"{i:016x}", request(repeat=i + 1)))
            spool.write(home / "requests", spool.Cancel(f"{i:016x}"))
        d.step()
    assert len(d.state["items"]) == 20 and len(view(home)["actions"]) == 20
    assert d.state["items"][-1]["id"] == f"{29:016x}"


@pytest.fixture
def restore_sigterm():
    before = signal.getsignal(signal.SIGTERM)
    yield
    signal.signal(signal.SIGTERM, before)


def test_the_dispatcher_exits_when_there_is_nothing_left(home: Path, restore_sigterm):
    spool.write(home / "requests", spool.Queue("a" * 16, request()))
    assert dispatcher(home).run() == 0
    assert view(home)["items"][0]["status"] == "done"
    assert dispatcher(home).run() == 0  # and at once when there is nothing to do


def test_a_second_dispatcher_leaves_the_spool_to_the_first(home: Path, restore_sigterm):
    spool.write(home / "requests", spool.Queue("a" * 16, request()))
    with flock(home / "state" / "dispatch.lock", "dispatch"):
        assert dispatcher(home).run() == 0
    assert len(list((home / "requests").iterdir())) == 1


def test_sigterm_stops_the_dispatcher_and_its_run(home: Path, restore_sigterm):
    spool.write(home / "requests", spool.Queue("a" * 16, request()))
    spool.write(home / "requests", spool.Queue("b" * 16, request(repeat=2)))
    d = dispatcher(home, mode="wait")

    def term_once_running():
        while not (home / "state" / "running.json").exists():
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=term_once_running, daemon=True).start()
    assert d.run() == 0
    first, second = d.state["items"]
    assert first["status"] == "failed" and "the dispatcher was stopped while this ran" in first["message"]
    assert second["status"] == "queued"  # left for the next start
    deadline = time.monotonic() + 10
    while (home / "state" / "running.json").exists():  # the run was asked to stop, and does
        assert time.monotonic() < deadline
        time.sleep(0.02)
