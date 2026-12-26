"""`qa poll` goes ahead of the queue: from the moment it finds a new release until that
release's run has ended it holds the hold lock, which keeps the dispatcher from starting
anything (test_dispatch.py). The release lookup and the run are stand-ins here."""

import json
import signal
from pathlib import Path
from types import SimpleNamespace

import pytest

from espotek_qa import cli, locks, release, runner, stop
from espotek_qa.config import Paths
from espotek_qa.locks import flock

RELEASE = SimpleNamespace(tag="unified-continuous", commit="c" * 40, fingerprint="f" * 16)


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(cli, "PATHS", Paths(tmp_path))
    monkeypatch.setattr(cli, "load_config", lambda: SimpleNamespace(release_repo="espotek-org/labrador",
                                                                    release_tag="unified-continuous"))
    monkeypatch.setattr(release, "fetch_release", lambda repo, tag: RELEASE)
    for d in ("requests", "results.noindex", "state"):
        (tmp_path / d).mkdir()
    before = signal.getsignal(signal.SIGTERM)  # qa poll handles SIGTERM itself
    yield tmp_path
    signal.signal(signal.SIGTERM, before)


@pytest.fixture
def calls(monkeypatch) -> dict:
    """What the poll did: whether it closed abandoned runs, and each run it started, with
    whether the hold lock was held while it ran."""
    calls: dict = {"closed": 0, "runs": []}

    def close_abandoned_runs():
        calls["closed"] += 1

    monkeypatch.setattr(runner, "close_abandoned_runs", close_abandoned_runs)
    return calls


def run_release_standin(home: Path, calls: dict, result: str = "pass"):
    def run_release(cfg, request):
        calls["runs"].append({"origin": request.origin,
                              "hold_held": locks.is_held(home / "state" / "hold.lock")})
        return SimpleNamespace(id="20261208-010203-ccccccc", dir=home / "results.noindex" / "20261208-010203-ccccccc",
                               release=RELEASE, summary={"result": result})
    return run_release


def poll() -> int:
    args = cli.build_parser().parse_args(["poll"])
    return args.fn(args)


def test_a_new_release_holds_the_queue_until_its_run_has_ended(home: Path, calls: dict, monkeypatch):
    monkeypatch.setattr(runner, "run_release", run_release_standin(home, calls))
    assert poll() == 0
    assert calls == {"closed": 1, "runs": [{"origin": "poll", "hold_held": True}]}
    assert not locks.is_held(home / "state" / "hold.lock")
    assert json.loads((home / "state" / "last_tested.json").read_text())["fingerprint"] == RELEASE.fingerprint


def test_a_release_already_tested_holds_nothing(home: Path, calls: dict, monkeypatch):
    monkeypatch.setattr(runner, "run_release", run_release_standin(home, calls))
    (home / "state" / "last_tested.json").write_text(json.dumps({"fingerprint": RELEASE.fingerprint}))
    assert poll() == 0
    assert calls == {"closed": 1, "runs": []}


def test_the_poll_does_not_wait_for_a_run_in_progress_to_look_for_a_release(home: Path, calls: dict, monkeypatch):
    monkeypatch.setattr(runner, "run_release", run_release_standin(home, calls))
    with flock(home / "state" / "run.lock", "run"):  # a queued run, say; it closed abandoned runs when it started
        assert poll() == 0
    assert calls == {"closed": 0, "runs": [{"origin": "poll", "hold_held": True}]}


def test_the_poll_lets_go_of_the_queue_when_it_is_stopped(home: Path, calls: dict, monkeypatch):
    def stopped_while_waiting(cfg, request):
        raise stop.RunStopped("stopped by SIGTERM")

    monkeypatch.setattr(runner, "run_release", stopped_while_waiting)
    assert poll() == stop.EXIT_STOPPED
    assert not locks.is_held(home / "state" / "hold.lock")
    assert not (home / "state" / "last_tested.json").exists()  # the next poll tries again


def run_by_hand(argv: list[str]) -> int:
    args = cli.build_parser().parse_args(["run", *argv])
    return args.fn(args)


def test_a_run_started_by_hand_holds_the_queue_while_it_waits_and_runs(home: Path, calls: dict, monkeypatch):
    monkeypatch.setattr(runner, "run_release", run_release_standin(home, calls))
    assert run_by_hand(["--targets", "linux-deb", "--tests", "hw.gain"]) == 0
    assert calls["runs"] == [{"origin": "cli", "hold_held": True}]
    assert not locks.is_held(home / "state" / "hold.lock")


def test_the_dispatchers_own_run_takes_no_hold(home: Path, calls: dict, monkeypatch):
    from espotek_qa.request import RunRequest, Source

    monkeypatch.setattr(runner, "run_release", run_release_standin(home, calls))
    request = RunRequest(Source("qa-release", "qa/explore"), targets=("macos",), tests=("explore.edges",))
    assert run_by_hand(["--request-json", json.dumps(request.to_json())]) == 0
    assert calls["runs"] == [{"origin": "cli", "hold_held": False}]


def test_a_paused_tester_tests_a_new_release_after_the_pause(home: Path, calls: dict, monkeypatch):
    monkeypatch.setattr(runner, "run_release", run_release_standin(home, calls))
    paused = {"reason": "work", "since": "2026-12-25T00:00:00+00:00", "until": "2126-12-25T00:00:00+00:00"}
    (home / "results.noindex" / "paused.json").write_text(json.dumps(paused))
    assert poll() == 0
    assert calls["runs"] == [] and not (home / "state" / "last_tested.json").exists()
    with pytest.raises(SystemExit, match="paused since .*: work.*--while-paused"):
        args = cli.build_parser().parse_args(["run"])
        args.fn(args)
    args = cli.build_parser().parse_args(["run", "--while-paused"])
    assert args.fn(args) == 0 and len(calls["runs"]) == 1
    (home / "results.noindex" / "paused.json").write_text(json.dumps(paused | {"until": "2026-12-25T01:00:00+00:00"}))
    with pytest.raises(SystemExit, match="ran out at .*: work"):  # not yours any more
        args.fn(args)
    assert poll() == 0 and len(calls["runs"]) == 2


def test_a_pause_needs_a_time_limit(home: Path, capsys):
    with pytest.raises(SystemExit) as e:
        cli.build_parser().parse_args(["pause", "work"])
    assert e.value.code == 2 and "--minutes" in capsys.readouterr().err
    args = cli.build_parser().parse_args(["pause", "work", "--minutes", "1000"])
    with pytest.raises(SystemExit) as e:
        args.fn(args)
    assert e.value.code == 2 and "`qa extend` gives it more" in capsys.readouterr().err
