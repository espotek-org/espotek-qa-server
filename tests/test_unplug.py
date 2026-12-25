"""The app asking for the board to be unplugged, through the files of its output directory."""

import subprocess
from pathlib import Path

import pytest

from espotek_qa.platforms.linux import UBUNTU_X86_64, LinuxPlatform
from espotek_qa.unplug import Unplugger, parse_request

REQUEST = '{"request": 1, "off_ms": 4000, "on_ms": 0, "times": 1}\n'


class ShellGuest:
    """The Linux platform's own commands, run by a real shell."""
    name = "linux"

    def run(self, command: str, *, timeout: float) -> subprocess.CompletedProcess:
        return subprocess.run(["sh", "-c", command], check=True, capture_output=True, text=True, timeout=timeout)


@pytest.fixture
def rig(tmp_path: Path, monkeypatch):
    platform = LinuxPlatform(UBUNTU_X86_64)
    monkeypatch.setattr(platform, "abs_path", lambda *parts: str(tmp_path.joinpath(*parts)))
    cuts: list = []
    unplugger = Unplugger(ShellGuest(), platform, lambda *cut: cuts.append(cut))
    unplugger.offer()
    return unplugger, tmp_path / "out" / "unplug", cuts


def test_a_request_is_carried_out_once_and_answered(rig):
    unplugger, d, cuts = rig
    unplugger.serve()
    assert (unplugger.served, cuts) == (0, [])
    (d / "request-1.json").write_text(REQUEST)
    unplugger.serve()
    unplugger.serve()
    assert cuts == [(4000, 0, 1)] and (d / "answer-1.txt").read_text() == "ok\n"
    (d / "request-2.json").write_text('{"request": 2, "off_ms": 400, "on_ms": 900, "times": 5}\n')
    unplugger.serve()
    assert cuts[1:] == [(400, 900, 5)] and (d / "answer-2.txt").read_text() == "ok\n"


def test_the_app_is_told_when_the_host_refuses(rig):
    unplugger, d, cuts = rig

    def refuse(*cut):
        raise RuntimeError("the board is in its bootloader; `$(id)` 'x'\nmore")
    unplugger.unplug = refuse
    (d / "request-1.json").write_text(REQUEST)
    unplugger.serve()
    answer = (d / "answer-1.txt").read_text()
    assert answer.startswith("refused: the board is in its bootloader; ") and answer.count("\n") == 1
    assert "$" not in answer and "'" not in answer


@pytest.mark.parametrize("text", [
    "", "[]", "7", "{}", '{"request": 1, "off_ms": 4000, "on_ms": 0}', REQUEST.replace("4000", '"4000; id"'),
    REQUEST.replace("4000", "true"), REQUEST.replace('"times": 1', '"times": 1, "vm": 2'), REQUEST.replace('request": 1', 'request": 2'),
])
def test_anything_else_a_build_writes_is_no_request(text):
    with pytest.raises(ValueError):
        parse_request(text, 1)


def test_a_malformed_request_is_refused_and_cuts_nothing(rig):
    unplugger, d, cuts = rig
    (d / "request-1.json").write_text("{}\n")
    unplugger.serve()
    assert cuts == [] and (d / "answer-1.txt").read_text().startswith("refused: ")
