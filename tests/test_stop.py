"""Stopping a run on SIGTERM. Every test sends this process a real SIGTERM: inside the
interruptible region it raises RunStopped, outside it only sets the flag, and a second one
during the cleanup changes nothing. A run is stopped end to end through a stand-in platform
whose session, guest and app record what happens to them."""

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from autoqa_fixtures import IDS, planned, schema3

from espotek_qa import cli, runner, stop
from espotek_qa.config import Paths
from espotek_qa.locks import flock
from espotek_qa.platforms import Installed
from espotek_qa.release import Asset, Release
from espotek_qa.request import RunRequest, Source
from espotek_qa.session import Session
from espotek_qa.stop import RunStopped


@pytest.fixture(autouse=True)
def fresh_stop_state(monkeypatch):
    before = signal.getsignal(signal.SIGTERM)
    monkeypatch.setattr(stop, "_requested", False)
    monkeypatch.setattr(stop, "_interruptible", False)
    stop.install()
    yield
    signal.signal(signal.SIGTERM, before)


def sigterm() -> None:
    os.kill(os.getpid(), signal.SIGTERM)


def test_outside_the_region_sigterm_only_sets_the_flag():
    sigterm()
    time.sleep(0.05)  # nothing raised here
    assert stop.requested()
    with pytest.raises(RunStopped):
        stop.check()


def test_inside_the_region_sigterm_raises_at_once():
    t0 = time.monotonic()
    with pytest.raises(RunStopped):
        with stop.interruptible():
            sigterm()
            time.sleep(10)
    assert time.monotonic() - t0 < 5


def test_a_second_sigterm_during_the_cleanup_does_not_interrupt_it():
    cleaned = False
    try:
        with stop.interruptible():
            sigterm()
            time.sleep(10)
    except RunStopped:
        sigterm()  # interruption is off now
        time.sleep(0.05)
        cleaned = True
    assert cleaned and stop.requested()


def test_a_region_entered_after_a_stop_raises_on_entry():
    sigterm()
    time.sleep(0.05)
    entered = False
    with pytest.raises(RunStopped):
        with stop.interruptible():
            entered = True
    assert not entered


def test_a_stop_ends_the_wait_for_a_lock(tmp_path: Path):
    lock = tmp_path / "run.lock"
    with flock(lock, "run"):
        threading.Timer(0.2, sigterm).start()
        t0 = time.monotonic()
        with pytest.raises(RunStopped):
            with flock(lock, "run", on_wait=stop.check):
                pytest.fail("took a lock that was held")
        assert time.monotonic() - t0 < 5


# --- a run stopped end to end ---------------------------------------------------------------


class FakeGuest:
    def __init__(self, app_out: Path, events: list):
        self.app_out = app_out
        self.events = events

    def run(self, command: str, *, timeout: float, check: bool = True, log_to=None):
        # the snapshot command lists the output directory, as a platform's does
        listing = "".join(f"{f.stat().st_size} {f.stat().st_mtime_ns} {f.name}\n" for f in sorted(self.app_out.iterdir()))
        return subprocess.CompletedProcess(command, 0, listing if command == "snapshot" else "", "")

    def get(self, remote: str, local: Path, *, timeout: float = 1800) -> None:
        local.write_text("labrador --auto-qa\n")

    def get_files(self, remote_dir: str, names: list[str], local_dir: Path, *, timeout: float = 1800) -> None:
        local_dir.mkdir(parents=True, exist_ok=True)
        for name in names:
            shutil.copyfile(self.app_out / name, local_dir / name)


class FakePlatform:
    name = "linux"
    command_timeout_s = 1.0

    def __init__(self, guest: FakeGuest, events: list, *, on_poll, on_teardown=lambda: None):
        self.guest, self.events, self.on_poll, self.on_teardown = guest, events, on_poll, on_teardown
        self.polls = 0

    @contextmanager
    def session(self, cfg, logs: Path):
        self.events.append("session up")
        try:
            yield Session(guest=self.guest, alive=lambda: True, screendump=lambda path: None, unplug=None)
        finally:
            self.events.append("teardown")
            self.on_teardown()
            time.sleep(0.05)
            self.events.append("reverted")

    def stage_dir(self) -> str:
        return "qa-run"

    def abs_path(self, *parts: str) -> str:
        return "/".join(["/home/qa/qa-run", *parts])

    def mkdir_stage_cmd(self) -> str:
        return "mkdir -p qa-run"

    def file_exists_cmd(self, path: str) -> str:
        return f"test -f {path}"

    def snapshot_out_cmd(self) -> str:
        return "snapshot"

    def start_auto_qa(self, guest, argv: list[str]) -> None:
        self.events.append(("start", argv))

    def exit_code_or_none(self, guest) -> int | None:
        self.polls += 1
        self.on_poll(self.polls)
        return None

    def last_line(self, guest, path: str) -> str:
        return "[   12.0 s] 3/9 hw.wiring.sg2: pass (0.6 s)"

    def stop_auto_qa(self, guest) -> None:
        self.events.append("app stopped")


class FakeTarget:
    asset_name = "Labrador-for-Linux-x86_64.deb"

    def __init__(self, target_id: str, platform: FakePlatform):
        self.id = target_id
        self.platform = platform

    def install(self, guest, asset, signed, checks, log_to, snap) -> Installed:
        checks.record("package", "the package installs", True)
        return Installed(labrador="/usr/bin/labrador", labrador_cli="/usr/bin/labrador-cli")


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(runner, "PATHS", Paths(tmp_path))
    (tmp_path / "results.noindex").mkdir()
    monkeypatch.setattr(runner, "fetch_asset", lambda release, name: tmp_path / name)
    monkeypatch.setattr(runner, "POLL_S", 0.01)
    monkeypatch.setattr(runner, "PULL_EVERY_S", 0)
    return tmp_path


RELEASE = Release("espotek-org/labrador", "continuous", "n", "d" * 40, "p", True,
                  {"a": Asset("a", 1, "aa", "t", "u")})


def make_run(home: Path, events: list, monkeypatch, **platform_hooks) -> runner.Run:
    app_out = home / "guest-out"
    app_out.mkdir()
    (app_out / "progress.log").write_text("3/9 hw.wiring.sg2: pass (0.6 s)\n")
    (app_out / "report.json").write_text(json.dumps(schema3(planned(IDS[:3], repeat=3), 3)))
    platform = FakePlatform(FakeGuest(app_out, events), events, **platform_hooks)
    monkeypatch.setattr(runner, "vm_session", lambda cfg, platform, logs: platform.session(cfg, logs))
    monkeypatch.setattr(runner.Run, "update_board_firmware",
                        lambda self, force=False: (events.append("board check"), (True, True, "already current"))[1])
    # the checks of labrador-cli have their own tests (test_cli_checks.py)
    monkeypatch.setattr(runner, "CliChecks", lambda *args: SimpleNamespace(run_all=lambda: None))
    cfg = SimpleNamespace(board_lock=home / "board.lock")
    targets = [FakeTarget("linux-deb", platform), FakeTarget("linux-appimage", platform)]
    return runner.Run(cfg, RunRequest(Source("release", None), repeat=3), RELEASE, targets)


def test_a_stop_while_the_app_runs_stops_it_cleanly(home: Path, monkeypatch):
    events: list = []
    run = make_run(home, events, monkeypatch, on_poll=lambda n: n == 3 and sigterm(),
                   on_teardown=sigterm)  # and a second SIGTERM during the teardown
    run.execute()
    # the app was stopped inside its session, the session was torn down completely, and the board
    # was still checked (twice: before the run and after the stopped target); the second target
    # never started
    assert [e for e in events if not isinstance(e, tuple)] == [
        "board check", "session up", "app stopped", "teardown", "reverted", "board check"]
    assert run.summary["status"] == "done" and run.summary["result"] == "stopped"
    first, second = run.summary["targets"]
    assert first["result"] == "stopped"
    assert first["message"] == ("stopped on request while running --auto-qa; "
                                "the report keeps the 3 tests the app recorded before that")
    assert (second["status"], second["result"]) == ("done", "stopped")
    assert second["message"] == "not started: the run was stopped before this target"
    assert second["progress"] is None and not (run.dir / "linux-appimage").exists()

    report = json.loads((run.dir / "linux-deb" / "report.json").read_text())
    assert report["complete"] is True and report["result"] == "stopped"
    assert report["progress"]["phase"] == "stopped"
    # install check + board check + the app's 3 results, of 1 + 9 planned + 1
    assert (report["progress"]["done"], report["progress"]["total"]) == (5, 11)
    assert [t["id"] for t in report["tests"]] == ["install.package", "board.firmware_after", "hw.board.present",
                                                  "hw.wiring.sg1", "hw.wiring.sg2"]
    assert (run.dir / "linux-deb" / "auto-qa" / "progress.log").exists()  # the output so far was pulled
    assert first["progress"] == report["progress"]


def test_a_stop_during_the_only_target_ends_the_run_as_stopped(home: Path, monkeypatch):
    events: list = []
    run = make_run(home, events, monkeypatch, on_poll=lambda n: n == 3 and sigterm())
    run.targets = run.targets[:1]
    run.summary["targets"] = run.summary["targets"][:1]
    run.execute()
    assert (run.summary["status"], run.summary["result"]) == ("done", "stopped")
    assert [t["result"] for t in run.summary["targets"]] == ["stopped"]


def test_a_stop_while_waiting_for_the_board_stops_before_the_session(home: Path, monkeypatch):
    events: list = []
    run = make_run(home, events, monkeypatch, on_poll=lambda n: None)
    with flock(home / "board.lock", "board"):  # someone else has the board
        threading.Timer(0.2, sigterm).start()
        run.execute()
    assert "session up" not in events
    assert [t["result"] for t in run.summary["targets"]] == ["stopped", "stopped"]
    assert run.summary["targets"][0]["message"] == "stopped on request before the target's session was ready"
    assert run.summary["result"] == "stopped"


def test_a_run_stopped_while_waiting_for_the_run_lock_records_nothing(home: Path):
    cfg = SimpleNamespace(platforms=["linux"])
    with flock(home / "state" / "run.lock", "run"):  # another run holds it
        threading.Timer(0.2, sigterm).start()
        with pytest.raises(RunStopped):
            runner.run_release(cfg, RunRequest(Source("release", None)))
    assert list((home / "results.noindex").iterdir()) == []
    assert not (home / "state" / "running.json").exists()


def test_the_running_run_is_recorded_while_it_holds_the_lock(home: Path, monkeypatch):
    seen = {}

    def execute(run):
        seen.update(json.loads((home / "state" / "running.json").read_text()))
        run.summary["result"] = "pass"

    monkeypatch.setattr(runner, "resolve_release", lambda cfg, source: RELEASE)
    monkeypatch.setattr(runner.Run, "execute", execute)
    run = runner.run_release(SimpleNamespace(platforms=["linux"]), RunRequest(Source("release", None)))
    assert seen == {"run_id": run.id, "pid": os.getpid()}
    assert not (home / "state" / "running.json").exists()


def test_the_poll_does_not_record_a_stopped_run_as_tested(home: Path, monkeypatch):
    monkeypatch.setattr(cli, "PATHS", Paths(home))
    monkeypatch.setattr(cli, "load_config", lambda: SimpleNamespace(release_repo="o/r", release_tag="t"))
    monkeypatch.setattr("espotek_qa.release.fetch_release", lambda repo, tag: RELEASE)
    stopped = SimpleNamespace(id="r", release=RELEASE, summary={"result": "stopped"})
    monkeypatch.setattr(runner, "run_release", lambda cfg, request: stopped)
    assert cli.cmd_poll(SimpleNamespace()) == cli.EXIT_STOPPED
    assert not (home / "state" / "last_tested.json").exists()
    passed = SimpleNamespace(id="r", release=RELEASE, summary={"result": "pass"})
    monkeypatch.setattr(runner, "run_release", lambda cfg, request: passed)
    assert cli.cmd_poll(SimpleNamespace()) == 0
    assert json.loads((home / "state" / "last_tested.json").read_text())["fingerprint"] == RELEASE.fingerprint


def test_a_stopped_run_is_not_an_abandoned_one(home: Path, monkeypatch):
    events: list = []
    run = make_run(home, events, monkeypatch, on_poll=lambda n: n == 2 and sigterm())
    run.execute()
    before = (run.dir / "run.json").read_text()
    runner.close_abandoned_runs()
    assert (run.dir / "run.json").read_text() == before
