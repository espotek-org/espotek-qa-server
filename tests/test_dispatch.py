"""`qa dispatch` against a scratch QA home. The child `qa run` is a stand-in that behaves like
one as far as the dispatcher can tell: it holds the run lock, records state/running.json,
writes a run.json, prints the run's directory, and stops cleanly on SIGTERM. In mode "wait"
it runs until it is stopped or the test creates <home>/go. In mode "ignore-term" it hangs
and ignores SIGTERM, with a `sleep` of its own in its process group (its pid in
<home>/sleeper.pid)."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from espotek_qa import dispatch, spool
from espotek_qa.config import Paths
from espotek_qa.dispatch import STALE_TMP_S, Dispatcher
from espotek_qa.locks import flock
from espotek_qa.pause import MAX_MINUTES, extend, pause, resume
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
signal.signal(signal.SIGTERM, signal.SIG_IGN if mode == "ignore-term" else term)
lock = open(home / "state" / "run.lock", "a")
fcntl.flock(lock, fcntl.LOCK_EX)
run_id = time.strftime("%Y%m%d-%H%M%S") + "-" + os.urandom(4).hex()[:7]
run = home / "results.noindex" / run_id
run.mkdir(parents=True)
(home / "state" / "running.json").write_text(json.dumps({"run_id": run_id, "pid": os.getpid()}))
if mode == "ignore-term":
    import subprocess
    sleeper = subprocess.Popen(["sleep", "60"])
    (home / "sleeper.pid").write_text(str(sleeper.pid))
    time.sleep(30)
deadline = time.monotonic() + 20
while mode == "wait" and not stopped and not (home / "go").exists() and time.monotonic() < deadline:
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
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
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
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    with flock(home / "state" / "run.lock", "run"):  # the poll, say
        d.step()
        d.step()
        assert item(d, "a" * 16)["status"] == "queued" and d.child is None and not d.idle()
    drive(d, lambda: item(d, "a" * 16)["status"] == "done")


def test_the_queue_takes_ten_and_refuses_duplicates(home: Path):
    d = dispatcher(home)
    with flock(home / "state" / "run.lock", "run"):
        for i in range(11):
            spool.write(home / "requests", spool.Queue(f"{i:016x}", request(repeat=i + 1), "normal"))
        spool.write(home / "requests", spool.Queue("d" * 16, request(repeat=3), "normal"))  # the same as the 3rd
        spool.write(home / "requests", spool.Queue(f"{0:016x}", request(level="quick"), "normal"))  # an id used before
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
        spool.write(home / "requests", spool.Queue("a" * 16, request(repeat=2), "normal"))
        spool.write(home / "requests", spool.Queue("b" * 16, request(repeat=2), "normal"))
        d.step()
    assert item(d, "b" * 16)["message"] == f"an identical request ({'a' * 16}) is already waiting in the queue"


# --- priorities -----------------------------------------------------------------------------


def started_order(d: Dispatcher, ids: list[str], timeout: float = 15) -> list[str]:
    """Step until every item in `ids` has finished, recording the order they started in (one
    child at a time, so at most one item leaves the queue in a step)."""
    order: list[str] = []
    deadline = time.monotonic() + timeout
    while any(item(d, i)["status"] in ("queued", "running") for i in ids):
        assert time.monotonic() < deadline, "timed out"
        d.step()
        order += [i for i in ids if item(d, i)["status"] != "queued" and i not in order]
        time.sleep(0.02)
    return order


def test_normal_requests_start_before_low_ones_whatever_order_they_came_in(home: Path):
    d = dispatcher(home)
    ids = [f"{i:016x}" for i in range(5)]
    with flock(home / "state" / "run.lock", "run"):
        for n, (item_id, priority) in enumerate(zip(ids, ("low", "normal", "low", "low", "normal"))):
            spool.write(home / "requests", spool.Queue(item_id, request(repeat=n + 1), priority))
        d.step()
    assert [item(d, i)["priority"] for i in ids] == ["low", "normal", "low", "low", "normal"]
    assert started_order(d, ids) == [ids[1], ids[4], ids[0], ids[2], ids[3]]
    assert [i["priority"] for i in view(home)["items"]] == ["low", "normal", "low", "low", "normal"]


def test_a_running_low_priority_run_is_not_interrupted_and_a_normal_request_starts_next(home: Path):
    d = dispatcher(home, mode="wait")
    low, later_low, normal = "a" * 16, "b" * 16, "c" * 16
    spool.write(home / "requests", spool.Queue(low, request(), "low"))
    drive(d, lambda: (home / "state" / "running.json").exists())
    spool.write(home / "requests", spool.Queue(later_low, request(repeat=2), "low"))
    spool.write(home / "requests", spool.Queue(normal, request(repeat=3), "normal"))
    for _ in range(10):
        d.step()
        time.sleep(0.02)
    assert [item(d, i)["status"] for i in (low, later_low, normal)] == ["running", "queued", "queued"]
    assert item(d, low)["message"] == ""
    (home / "go").touch()  # the low-priority run ends by itself
    drive(d, lambda: item(d, normal)["status"] != "queued")
    assert (item(d, low)["status"], item(d, low)["result"]) == ("done", "pass")
    assert item(d, later_low)["status"] == "queued"
    drive(d, lambda: item(d, later_low)["status"] == "done")


def test_each_priority_has_its_own_cap(home: Path, monkeypatch):
    monkeypatch.setattr(spool, "MAX_QUEUED_LOW", 3)
    d = dispatcher(home)
    with flock(home / "state" / "run.lock", "run"):
        for i in range(4):
            spool.write(home / "requests", spool.Queue(f"{i:016x}", request(level="quick", repeat=i + 1), "low"))
        for i in range(11):
            spool.write(home / "requests", spool.Queue(f"{16 + i:016x}", request(repeat=i + 1), "normal"))
        d.step()
    statuses = [(i["priority"], i["status"]) for i in d.state["items"]]
    assert statuses[:4] == [("low", "queued")] * 3 + [("low", "rejected")]
    assert item(d, f"{3:016x}")["message"] == (
        "the queue already holds 3 waiting low-priority requests, the most it takes")
    # the three low-priority requests waiting don't count towards the cap of ten
    assert statuses[4:] == [("normal", "queued")] * 10 + [("normal", "rejected")]
    assert item(d, f"{26:016x}")["message"] == "the queue already holds 10 waiting requests, the most it takes"


def test_a_duplicate_is_refused_whatever_either_priority(home: Path):
    d = dispatcher(home)
    with flock(home / "state" / "run.lock", "run"):
        spool.write(home / "requests", spool.Queue("a" * 16, request(repeat=2), "low"))
        spool.write(home / "requests", spool.Queue("b" * 16, request(repeat=2), "normal"))
        spool.write(home / "requests", spool.Queue("c" * 16, request(repeat=3), "normal"))
        spool.write(home / "requests", spool.Queue("e" * 16, request(repeat=3), "low"))
        d.step()
    assert item(d, "b" * 16)["message"] == (
        f"an identical request ({'a' * 16}) is already waiting in the queue at low priority")
    assert item(d, "e" * 16)["message"] == f"an identical request ({'c' * 16}) is already waiting in the queue"


def test_low_priority_is_refused_from_any_account_but_the_spool_directorys_owner(home: Path, monkeypatch):
    # The test can't chown its files, so the spool directory is made to look as if another
    # account (the tester's admin account) owned it: the files are the site's, say.
    monkeypatch.setattr(spool, "spool_owner_uid", lambda spool_dir: os.getuid() + 1)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "low"))
    spool.write(home / "requests", spool.Queue("b" * 16, request(repeat=2), "normal"))
    d = dispatcher(home)
    with flock(home / "state" / "run.lock", "run"):
        d.step()
    assert [i["id"] for i in d.state["items"]] == ["b" * 16]
    assert d.state["actions"][-1] | {"at": None} == {
        "at": None, "action": "file", "subject": "a" * 16, "status": "rejected",
        "message": "the request file was refused: only the tester's admin account (the spool directory's owner) "
                   "may queue at low priority, and this file has another owner"}


def test_nothing_starts_while_the_hold_lock_is_held(home: Path, capsys):
    d = dispatcher(home)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    spool.write(home / "requests", spool.Queue("b" * 16, request(repeat=2), "low"))
    with flock(home / "state" / "hold.lock", "poll"):  # held by `qa poll`
        for _ in range(5):
            d.step()
        assert [item(d, i)["status"] for i in ("a" * 16, "b" * 16)] == ["queued", "queued"]
        assert d.child is None and not d.idle()
    err = capsys.readouterr().err
    assert err.count("the hold lock is held (a new release to test, a run started by hand, or a deploy), "
                     "so nothing starts from the queue until it is let go") == 1
    drive(d, lambda: item(d, "b" * 16)["status"] == "done")
    assert item(d, "a" * 16)["status"] == "done"


def test_a_paused_tester_starts_nothing_between_one_command_and_the_next(home: Path):
    # 25 December 2026: the locks were free for a moment between two runs by hand, and a queued run started
    paths, d = Paths(home), dispatcher(home)
    pause(paths, "installing a new host version", 30, settle_s=0.01)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    for _ in range(3):
        with flock(paths.hold, "hold"), flock(paths.run_lock, "run"):  # one command by hand
            d.step()
        d.step()  # nothing holds a lock now
    assert item(d, "a" * 16)["status"] == "queued" and d.child is None and not d.idle()
    d = dispatcher(home)  # the tester restarted
    d.step()
    assert item(d, "a" * 16)["status"] == "queued"
    with pytest.raises(RuntimeError, match="installing a new host version"):
        pause(paths, "somebody else", 30, settle_s=0.01)
    resume(paths)
    drive(d, lambda: item(d, "a" * 16)["status"] == "done")
    with pytest.raises(RuntimeError, match="isn't paused"):
        resume(paths)


def test_a_pause_waits_for_the_run_in_progress(home: Path):
    d = dispatcher(home, "wait")
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    drive(d, lambda: (home / "state" / "running.json").exists())
    t = threading.Thread(target=pause, args=(Paths(home), "work", 30), kwargs={"settle_s": 0.02})
    t.start()
    for _ in range(60):
        d.step()
        time.sleep(0.02)
    assert t.is_alive()
    # the wait costs none of the 30 minutes: since stays, and until has moved on by the second or so waited
    waited = json.loads(Paths(home).paused.read_text())
    assert datetime.fromisoformat(waited["until"]) - datetime.fromisoformat(waited["since"]) > timedelta(minutes=30)
    (home / "go").touch()
    drive(d, lambda: item(d, "a" * 16)["status"] == "done")
    t.join(5)
    assert not t.is_alive()


def run_out(paths: Paths) -> None:
    """What the clock does to a pause."""
    paused = json.loads(paths.paused.read_text())
    paths.paused.write_text(json.dumps(paused | {"until": "2026-12-25T02:05:00+00:00"}))


def test_a_pause_nobody_ended_runs_out(home: Path):
    # 26 December 2026: an agent was cut off while it held the pause, and the tester stood idle for seven hours
    paths, d = Paths(home), dispatcher(home)
    pause(paths, "trial builds", 60, settle_s=0.01)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    d.step()
    assert item(d, "a" * 16)["status"] == "queued"
    run_out(paths)
    drive(d, lambda: item(d, "a" * 16)["status"] == "done")
    [action] = [a for a in d.state["actions"] if a["action"] == "pause"]
    assert action["status"] == "ran out" and "trial builds" in action["message"]


def test_a_run_by_hand_goes_on_past_the_limit(home: Path):
    paths, d = Paths(home), dispatcher(home)
    pause(paths, "work", 60, settle_s=0.01)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    with flock(paths.hold, "hold"), flock(paths.run_lock, "run"):  # `qa run --while-paused`
        run_out(paths)
        for _ in range(3):
            d.step()
        assert item(d, "a" * 16)["status"] == "queued" and d.child is None
    drive(d, lambda: item(d, "a" * 16)["status"] == "done")


def test_extend_moves_the_limit_of_a_pause_in_force_only(home: Path):
    paths = Paths(home)
    with pytest.raises(RuntimeError, match="isn't paused"):
        extend(paths, 10)
    pause(paths, "work", 1, settle_s=0.01)
    extend(paths, 90)
    paused = json.loads(paths.paused.read_text())
    assert paused["reason"] == "work"
    assert datetime.fromisoformat(paused["until"]) > datetime.now(UTC) + timedelta(minutes=89)
    run_out(paths)
    with pytest.raises(RuntimeError, match="ran out at .*: work"):  # a run may be starting
        extend(paths, 10)


def test_the_next_to_pause_is_told_what_a_pause_that_ran_out_may_have_left(home: Path):
    paths = Paths(home)
    pause(paths, "trial firmware", 30, settle_s=0.01)
    run_out(paths)
    with pytest.raises(RuntimeError, match="trial firmware.*update-firmware --force"):
        pause(paths, "somebody else", 30, settle_s=0.01)
    resume(paths)
    pause(paths, "somebody else", 30, settle_s=0.01)


def test_a_wait_whose_pause_was_ended_does_not_take_it_back(home: Path):
    paths = Paths(home)
    failed: list[str] = []

    def wait():
        try:
            pause(paths, "work", 30, settle_s=0.02)
        except RuntimeError as e:
            failed.append(str(e))

    with flock(paths.run_lock, "run"):
        t = threading.Thread(target=wait)
        t.start()
        while not paths.paused.exists():
            time.sleep(0.005)
        time.sleep(0.05)
        while paths.paused.exists():  # it may be rewriting the file just as this ends the pause
            resume(paths)
            time.sleep(0.05)
        t.join(5)
    assert not t.is_alive() and not paths.paused.exists()
    assert failed and "qa resume" in failed[0]


@pytest.mark.parametrize("minutes", [0, -5, MAX_MINUTES + 1])
def test_a_pause_has_a_sane_length(home: Path, minutes: int):
    with pytest.raises(ValueError, match=f"1 to {MAX_MINUTES} minutes"):
        pause(Paths(home), "work", minutes, settle_s=0.01)
    assert not Paths(home).paused.exists()


def test_a_poll_that_died_holds_nothing_up(home: Path):
    # a poll killed while it waited (SIGKILL, or the tester losing power) leaves nothing behind
    holder = subprocess.Popen(
        [sys.executable, "-c", "import fcntl, sys, time; f = open(sys.argv[1], 'a'); fcntl.flock(f, fcntl.LOCK_EX); "
                               "print('held', flush=True); time.sleep(60)", str(home / "state" / "hold.lock")],
        stdout=subprocess.PIPE, text=True)
    assert holder.stdout is not None and holder.stdout.readline() == "held\n"
    d = dispatcher(home)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    d.step()
    d.step()
    assert item(d, "a" * 16)["status"] == "queued"
    holder.kill()
    holder.wait()
    holder.stdout.close()
    drive(d, lambda: item(d, "a" * 16)["status"] == "done")


# --- the low-priority limit -----------------------------------------------------------------


def limited(home: Path, mode: str, limit_s: float, kill_after_s: float) -> Dispatcher:
    return Dispatcher(Paths(home), child_argv=standin(home, mode), poll_s=0.01, low_limit_s=limit_s,
                      low_kill_after_s=kill_after_s)


def alive(pid: int) -> bool:
    """Whether a process exists and isn't a zombie waiting to be reaped."""
    stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return stat != "" and not stat.startswith("Z")


def test_the_limits_default_to_fifty_minutes_and_ten_more_to_stop():
    assert (spool.LOW_PRIORITY_LIMIT_S, spool.LOW_PRIORITY_KILL_AFTER_S) == (50 * 60, 10 * 60)
    d = Dispatcher(Paths(Path("/nonexistent")))
    assert (d.low_limit_s, d.low_kill_after_s) == (3000, 600)


def test_a_low_priority_run_is_asked_to_stop_at_its_limit(home: Path):
    d = limited(home, "wait", 0.5, 30)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "low"))
    d.step()
    drive(d, lambda: item(d, "a" * 16)["status"] not in ("queued", "running"))
    i = item(d, "a" * 16)
    # it stopped cleanly, and the message says why (a cancel's would be status cancelled)
    assert (i["status"], i["result"]) == ("done", "stopped")
    assert i["message"] == "exceeded the 0.5 s limit for low-priority runs and was asked to stop"
    assert json.loads((home / "results.noindex" / i["run_id"] / "run.json").read_text())["result"] == "stopped"


def test_the_time_a_low_priority_run_waits_for_the_tester_does_not_count(home: Path, monkeypatch):
    # 27 December 2026: a poll took the run lock for a new release just after a low-priority run was
    # started, which was then stopped after 50 minutes of waiting, without having tested anything.
    d = limited(home, "wait", 0.5, 30)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "low"))
    with flock(home / "state" / "run.lock", "a new release"):
        with monkeypatch.context() as m:
            m.setattr(dispatch.locks, "is_held", lambda path: False)  # the poll took it a moment later
            d.step()
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.2:
            d.step()
            time.sleep(0.02)
        assert (item(d, "a" * 16)["status"], item(d, "a" * 16)["message"]) == ("running", "")
    t0 = time.monotonic()
    drive(d, lambda: item(d, "a" * 16)["status"] != "running")  # the tester is its own, and the limit counts
    assert time.monotonic() - t0 > 0.5
    assert (item(d, "a" * 16)["status"], item(d, "a" * 16)["result"]) == ("done", "stopped")
    assert item(d, "a" * 16)["message"] == "exceeded the 0.5 s limit for low-priority runs and was asked to stop"


def test_a_low_priority_run_that_does_not_stop_has_its_process_group_killed(home: Path):
    d = limited(home, "ignore-term", 0.3, 1.0)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "low"))
    drive(d, lambda: (home / "sleeper.pid").exists() and (home / "sleeper.pid").read_text() != "")
    sleeper = int((home / "sleeper.pid").read_text())
    drive(d, lambda: item(d, "a" * 16)["message"] != "")
    assert item(d, "a" * 16)["status"] == "running"  # asked to stop, and ignoring it
    assert item(d, "a" * 16)["message"] == "exceeded the 0.3 s limit for low-priority runs and was asked to stop"
    drive(d, lambda: item(d, "a" * 16)["status"] != "running")
    i = item(d, "a" * 16)
    assert (i["status"], i["run_id"]) == ("failed", None)  # it never got to print its run's directory
    assert i["message"] == ("exceeded the 0.3 s limit for low-priority runs and was asked to stop, and was still "
                            "running 1 s later, so its process group was killed")
    deadline = time.monotonic() + 10
    while alive(sleeper):  # the run's own process went with it
        assert time.monotonic() < deadline, f"pid {sleeper} in the killed run's process group is still running"
        time.sleep(0.05)
    # the tester carries on with the queue
    spool.write(home / "requests", spool.Queue("b" * 16, request(repeat=2), "normal"))
    d.child_argv = standin(home, "quick")
    d.step()
    drive(d, lambda: item(d, "b" * 16)["status"] == "done")


def test_a_normal_run_has_no_such_limit(home: Path):
    d = limited(home, "wait", 0.1, 0.1)
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    drive(d, lambda: (home / "state" / "running.json").exists())
    t0 = time.monotonic()
    while time.monotonic() - t0 < 0.5:
        d.step()
        time.sleep(0.02)
    assert (item(d, "a" * 16)["status"], item(d, "a" * 16)["message"]) == ("running", "")
    (home / "go").touch()
    drive(d, lambda: item(d, "a" * 16)["status"] == "done")
    assert (item(d, "a" * 16)["result"], item(d, "a" * 16)["message"]) == ("pass", "")


def test_a_queue_recorded_before_priorities_is_migrated_once(home: Path, capsys):
    old = {"id": "a" * 16, "request": request().to_json(), "status": "queued", "message": "", "queued_at": "q",
           "started_at": None, "finished_at": None, "run_id": None, "result": None}
    done = old | {"id": "b" * 16, "status": "done", "finished_at": "f", "run_id": "20261128-051028-dba7a80",
                  "result": "pass"}
    (home / "state" / "queue.json").write_text(json.dumps({"actions": [], "items": [done, old]}))
    d = dispatcher(home)
    assert "migrating the queue: 2 items recorded before priorities existed are normal priority" in (
        capsys.readouterr().err)
    with flock(home / "state" / "run.lock", "run"):
        d.step()
    saved = json.loads((home / "state" / "queue.json").read_text())
    assert [(i["id"], i["priority"]) for i in saved["items"]] == [("b" * 16, "normal"), ("a" * 16, "normal")]
    assert [i["priority"] for i in view(home)["items"]] == ["normal", "normal"]
    dispatcher(home)
    assert "migrating" not in capsys.readouterr().err  # done once, and saved


def test_cancel_removes_a_request_that_has_not_started(home: Path):
    d = dispatcher(home)
    with flock(home / "state" / "run.lock", "run"):
        spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
        spool.write(home / "requests", spool.Cancel("a" * 16))
        spool.write(home / "requests", spool.Cancel("f" * 16))
        d.step()
    assert (item(d, "a" * 16)["status"], item(d, "a" * 16)["message"]) == ("cancelled", "cancelled before it started")
    assert [(a["subject"], a["status"]) for a in d.state["actions"]] == [("a" * 16, "done"), ("f" * 16, "rejected")]
    assert d.idle()


def test_cancelling_a_started_request_stops_its_run(home: Path):
    d = dispatcher(home, mode="wait")
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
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
        {"action": "queue", "id": "e" * 16, "request": request().to_json() | {"tests": ["$(reboot)"]},
         "priority": "normal"}))
    d = dispatcher(home)
    d.step()
    assert list(spool_dir.iterdir()) == [] and d.child is None and d.state["items"] == []
    messages = [(a["subject"], a["message"].split(": ", 1)[1]) for a in d.state["actions"]]
    assert [m[0] for m in messages] == ["1-a.json", "2-b.json", "3-c.json", "e" * 16]
    assert messages[1][1] == "larger than 4096 bytes" and messages[2][1] == "a symbolic link, not a request file"
    assert "'$(reboot)' is not an id" in messages[3][1]


def test_a_request_that_starts_no_run_fails_with_the_reason(home: Path):
    d = dispatcher(home, mode="fail-early")
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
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
        "id": "a" * 16, "request": request().to_json(), "priority": "normal", "status": "running", "message": "",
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
            spool.write(home / "requests", spool.Queue(f"{i:016x}", request(repeat=i + 1), "normal"))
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
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    assert dispatcher(home).run() == 0
    assert view(home)["items"][0]["status"] == "done"
    assert dispatcher(home).run() == 0  # and at once when there is nothing to do


def test_a_second_dispatcher_leaves_the_spool_to_the_first(home: Path, restore_sigterm):
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    with flock(home / "state" / "dispatch.lock", "dispatch"):
        assert dispatcher(home).run() == 0
    assert len(list((home / "requests").iterdir())) == 1


def test_sigterm_stops_the_dispatcher_and_its_run(home: Path, restore_sigterm):
    spool.write(home / "requests", spool.Queue("a" * 16, request(), "normal"))
    spool.write(home / "requests", spool.Queue("b" * 16, request(repeat=2), "normal"))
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
