"""Spool files: written atomically, and never trusted when read."""

import json
import os
from pathlib import Path

import pytest

from espotek_qa import spool
from espotek_qa.request import RunRequest, Source

REQUEST = RunRequest(Source("qa-release", "qa/suite-next"), targets=("windows11",), level="quick",
                     tests=("hw.gain", "*_831hz"), repeat=5, origin="web")
ID = "0123456789abcdef"


def put(tmp_path: Path, data, name: str = "1-a.json") -> Path:
    path = tmp_path / name
    path.write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode())
    return path


@pytest.mark.parametrize("cmd", [spool.Queue(ID, REQUEST), spool.Cancel(ID), spool.Stop("20261128-051028-dba7a80")])
def test_what_is_written_reads_back(tmp_path: Path, cmd):
    path = spool.write(tmp_path, cmd)
    assert spool.read(path) == cmd
    assert [p.name for p in tmp_path.iterdir()] == [path.name]  # no temporary file left behind


def test_a_queued_request_always_has_origin_web(tmp_path: Path):
    data = {"action": "queue", "id": ID, "request": REQUEST.to_json() | {"origin": "cli"}}
    assert spool.read(put(tmp_path, data)).request.origin == "web"


def test_pending_skips_files_still_being_written_and_names_bad_ones(tmp_path: Path):
    first = spool.write(tmp_path, spool.Cancel(ID))
    (tmp_path / f".{first.name}.tmp").write_text("{")
    spool.write(tmp_path, spool.Stop("20261128-051028-dba7a80"))
    put(tmp_path, {"action": "queue", "id": ID, "request": {"argv": ["sh"]}}, name="9-z.json")
    assert spool.pending_json(tmp_path) == [
        {"action": "cancel", "id": ID}, {"action": "stop", "run_id": "20261128-051028-dba7a80"},
        {"action": "refused", "id": ID, "reason": "a run request must be an object with exactly the keys "
                                                  "level, origin, repeat, source, targets, tests"}]


@pytest.mark.parametrize("data, reason, claimed", [
    (b"{", "not JSON", None),
    (b"\xff\xfe", "not JSON", None),
    ([], "must hold a JSON object", None),
    ({"action": "run", "id": ID}, "action must be one of", ID),
    ({"action": "queue", "id": ID}, "exactly the keys", ID),
    ({"action": "queue", "id": ID, "request": REQUEST.to_json(), "argv": ["sh"]}, "exactly the keys", ID),
    ({"action": "queue", "id": "../../etc", "request": REQUEST.to_json()}, "is not a request id", None),
    ({"action": "queue", "id": ID.upper(), "request": REQUEST.to_json()}, "is not a request id", None),
    ({"action": "queue", "id": ID, "request": REQUEST.to_json() | {"tests": ["hw.gain; reboot"]}}, "is not an id", ID),
    ({"action": "queue", "id": ID, "request": REQUEST.to_json() | {"repeat": 1000}}, "repeat must be", ID),
    ({"action": "cancel", "id": 7}, "is not a request id", None),
    ({"action": "stop", "run_id": "20261128-051028-dba7a80; reboot"}, "run_id is not a run id", None),
    ({"action": "stop", "run_id": "../r1"}, "run_id is not a run id", None),
])
def test_malformed_files_are_rejected(tmp_path: Path, data, reason, claimed):
    with pytest.raises(spool.Rejected, match=reason) as e:
        spool.read(put(tmp_path, data))
    assert e.value.id == claimed


def test_an_oversized_file_is_rejected_unread(tmp_path: Path):
    data = {"action": "cancel", "id": ID, "padding": "x" * spool.MAX_BYTES}
    with pytest.raises(spool.Rejected, match="larger than 4096 bytes"):
        spool.read(put(tmp_path, data))


def test_a_link_to_another_file_is_not_followed(tmp_path: Path):
    secret = tmp_path / "config.toml"
    secret.write_text('windows_password = "hunter2"\n')
    (tmp_path / "1-a.json").symlink_to(secret)
    with pytest.raises(spool.Rejected, match="symbolic link"):
        spool.read(tmp_path / "1-a.json")
    os.link(secret, tmp_path / "2-b.json")  # a hard link to a file the writer can't read
    with pytest.raises(spool.Rejected, match="more than one link") as e:
        spool.read(tmp_path / "2-b.json")
    assert "hunter2" not in str(e.value)


def test_a_fifo_does_not_block_the_reader(tmp_path: Path):
    os.mkfifo(tmp_path / "1-a.json")
    with pytest.raises(spool.Rejected, match="not a regular file"):
        spool.read(tmp_path / "1-a.json")


def test_the_queue_refuses_an_eleventh_request_and_duplicates():
    waiting = [(f"{i:016x}", RunRequest(Source("release", None), repeat=i + 1, origin="web")) for i in range(9)]
    assert spool.queue_refusal_or_none(REQUEST, waiting) is None
    full = waiting + [(ID, REQUEST)]
    assert "already holds 10 waiting requests" in spool.queue_refusal_or_none(
        RunRequest(Source("release", None), level="quick"), full)
    # the same run, whoever asked for it, is a duplicate
    same = RunRequest(Source("release", None), repeat=3, origin="cli")
    assert spool.queue_refusal_or_none(same, waiting) == (
        "an identical request (0000000000000002) is already waiting in the queue")
