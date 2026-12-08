"""`qa queue`, `qa stop` and `qa run --request-json` (what the dispatcher starts)."""

import json
from pathlib import Path

import pytest

from espotek_qa import cli, spool
from espotek_qa.config import Paths
from espotek_qa.request import RunRequest, Source


@pytest.fixture
def home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(cli, "PATHS", Paths(tmp_path))
    for d in ("requests", "results.noindex", "state"):
        (tmp_path / d).mkdir()
    return tmp_path


def qa(*argv: str) -> int:
    args = cli.build_parser().parse_args(list(argv))
    return args.fn(args)


def test_queue_add_sends_a_request_with_origin_web(home: Path, capsys):
    assert qa("queue", "add", "--qa-release", "qa/x", "--tests", "hw.gain", "--repeat", "3") == 0
    item_id = capsys.readouterr().out.strip()
    assert spool.pending(home / "requests") == [spool.Queue(item_id, RunRequest(
        Source("qa-release", "qa/x"), tests=("hw.gain",), repeat=3, origin="web"), "normal")]


def test_queue_add_at_low_priority(home: Path, capsys):
    assert qa("queue", "add", "--level", "quick", "--priority", "low") == 0
    item_id = capsys.readouterr().out.strip()
    assert spool.pending(home / "requests") == [spool.Queue(item_id, RunRequest(
        Source("release", None), level="quick", origin="web"), "low")]
    with pytest.raises(SystemExit) as e:
        qa("queue", "add", "--priority", "high")
    assert e.value.code == 2


def test_queue_add_refuses_a_bad_request(home: Path):
    with pytest.raises(SystemExit) as e:
        qa("queue", "add", "--tests", "$(reboot)")
    assert e.value.code == 2 and spool.pending(home / "requests") == []


def test_queue_cancel(home: Path):
    assert qa("queue", "cancel", "a" * 16) == 0
    assert spool.pending(home / "requests") == [spool.Cancel("a" * 16)]
    with pytest.raises(SystemExit):
        qa("queue", "cancel", "nope")


def test_stop_defaults_to_the_run_in_progress(home: Path):
    assert qa("stop") == 1  # nothing is running
    (home / "state" / "running.json").write_text(json.dumps({"run_id": "20261128-051028-dba7a80", "pid": 1}))
    assert qa("stop") == 0
    assert qa("stop", "20261127-232039-c16a2ad") == 0
    assert spool.pending(home / "requests") == [spool.Stop("20261128-051028-dba7a80"),
                                                spool.Stop("20261127-232039-c16a2ad")]


def test_queue_list(home: Path, capsys):
    assert qa("queue", "list") == 0
    assert capsys.readouterr().out == "the queue is empty\n"
    spool.write(home / "requests", spool.Cancel("b" * 16))
    request = RunRequest(Source("release", None), level="quick", origin="web").to_json()
    (home / "results.noindex" / "queue.json").write_text(json.dumps({"updated_at": "u", "max_queued": 10, "items": [
        {"id": "a" * 16, "request": request, "priority": "normal", "status": "done", "message": "", "queued_at": "q",
         "started_at": "s", "finished_at": "f", "run_id": "20261128-051028-dba7a80", "result": "pass"},
        {"id": "c" * 16, "request": request | {"repeat": 2}, "priority": "low", "status": "queued", "message": "",
         "queued_at": "q", "started_at": None, "finished_at": None, "run_id": None, "result": None}], "actions": [
        {"at": "t", "action": "stop", "subject": "20261128-051028-dba7a80", "status": "rejected",
         "message": "run 20261128-051028-dba7a80 isn't running: no run is in progress"}]}))
    assert qa("queue", "list") == 0
    out = capsys.readouterr().out.splitlines()
    assert out == [
        '(not read yet) {"action": "cancel", "id": "bbbbbbbbbbbbbbbb"}',
        f"{'a' * 16}  done       normal  quick level, every test run 20261128-051028-dba7a80 pass",
        f"{'c' * 16}  queued     low     quick level, every test, 2 times",
        "t  stop 20261128-051028-dba7a80: rejected, run 20261128-051028-dba7a80 isn't running: no run is in progress"]


def test_run_takes_the_whole_request_as_json():
    request = RunRequest(Source("qa-release", "qa/x"), targets=("macos",), repeat=2, origin="web")
    p = cli.build_parser()
    args = p.parse_args(["run", "--request-json", json.dumps(request.to_json())])
    assert cli.request_from_json_arg(args.parser, args) == request


@pytest.mark.parametrize("argv", [["--request-json", "{}"], ["--request-json", "not json"],
                                  ["--request-json", json.dumps(RunRequest(Source("release", None)).to_json()),
                                   "--level", "quick"]])
def test_a_bad_request_json_is_a_usage_error(argv):
    args = cli.build_parser().parse_args(["run", *argv])
    with pytest.raises(SystemExit) as e:
        cli.request_from_json_arg(args.parser, args)
    assert e.value.code == 2
