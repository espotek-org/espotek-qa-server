"""host/relay.py: the command the USB relay gets, and what counts as its answer."""

import importlib.util
import socket
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("relay", Path(__file__).parents[1] / "host" / "relay.py")
assert spec is not None and spec.loader is not None
relay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(relay)


@pytest.fixture
def wire():
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    with ours, theirs:
        yield ours, theirs


# Both frames switched the real relay on 2026-12-25.
@pytest.mark.parametrize("on, frame", [(True, "a00101a2"), (False, "a00100a1")])
def test_the_command_and_its_echo(wire, on, frame):
    ours, theirs = wire
    # The real relay's answer: the four bytes it was sent, then whatever is in its memory.
    theirs.send(bytes.fromhex(frame) + bytes.fromhex("332defbffb77") + bytes(54))
    relay.send(ours.fileno(), on)
    assert theirs.recv(100) == b"\0" + bytes.fromhex(frame) + bytes(60)


def test_another_answer_or_none_is_an_error(wire, monkeypatch):
    ours, theirs = wire
    monkeypatch.setattr(relay, "ECHO_TIMEOUT_S", 0.05)
    with pytest.raises(RuntimeError, match="didn't answer"):
        relay.send(ours.fileno(), True)
    theirs.send(bytes.fromhex("a00100a1") + bytes(60))
    with pytest.raises(RuntimeError, match="answered a0 01 01 a2 with a0 01 00 a1"):
        relay.send(ours.fileno(), True)


def test_only_one_relay_and_nothing_else_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(relay, "HIDRAW", tmp_path)

    def plug_in(name: str, hid_id: str) -> None:
        (tmp_path / name / "device").mkdir(parents=True)
        (tmp_path / name / "device" / "uevent").write_text(f"DRIVER=hid-generic\nHID_ID={hid_id}\nHID_NAME=\n")

    plug_in("hidraw0", "0003:000005AC:00008294")
    with pytest.raises(RuntimeError, match="found 0"):
        relay.find()
    plug_in("hidraw1", "0003:00005131:00002007")
    assert relay.find() == Path("/dev/hidraw1")
    plug_in("hidraw2", "0003:00005131:00002007")
    with pytest.raises(RuntimeError, match="found 2"):
        relay.find()
