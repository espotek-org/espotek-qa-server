"""The first run after a pause that ran out flashes the release's firmware whatever version the
board reports: whoever left may have left trial firmware on it under the release's own number."""

import json
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from espotek_qa import runner
from espotek_qa.config import Paths
from espotek_qa.release import Asset, Release
from espotek_qa.request import RunRequest, Source

RELEASE = Release("espotek-org/labrador", "unified-continuous", "n", "d" * 40, "p", True, {"a": Asset("a", 1, "aa", "t", "u")})


class Board:
    """A guest with the board, which records how it was asked to update it."""

    def __init__(self, exit_code: int):
        self.exit_code = exit_code
        self.commands: list[str] = []

    def put(self, local: Path, remote: str) -> None:
        pass

    def run(self, command: str, *, timeout: float, check: bool = True) -> subprocess.CompletedProcess:
        self.commands.append(command)
        return subprocess.CompletedProcess(command, self.exit_code, "firmware 0x0015 variant 3 is on the board\n", "")


def run_with(home: Path, monkeypatch, paused: dict | None, exit_code: int = 0) -> tuple[Board, str]:
    monkeypatch.setattr(runner, "PATHS", Paths(home))
    (home / "results.noindex").mkdir()
    if paused is not None:
        Paths(home).paused.write_text(json.dumps({"reason": "trial", "since": "2026-12-25T01:00:00+00:00"} | paused))
    board = Board(exit_code)
    monkeypatch.setattr(runner, "fetch_asset", lambda release, name: home / name)
    monkeypatch.setattr(runner, "vm_session", lambda cfg, platform, logs: nullcontext(SimpleNamespace(guest=board)))
    run = runner.Run(SimpleNamespace(board_lock=home / "board.lock"), RunRequest(Source("release", None)), RELEASE, [])
    run.execute()
    return board, run.summary["result"]


RAN_OUT = {"until": "2026-12-25T02:00:00+00:00"}
IN_FORCE = {"until": "2126-12-26T02:00:00+00:00"}  # a `qa run --while-paused`


@pytest.mark.parametrize("paused, forced", [(None, False), (IN_FORCE, False), (RAN_OUT, True)])
def test_only_a_pause_that_ran_out_forces_the_flash(tmp_path: Path, monkeypatch, paused, forced):
    board, result = run_with(tmp_path, monkeypatch, paused)
    assert result == "pass"
    assert [c.endswith("cli update-firmware --force") for c in board.commands] == [forced]
    assert Paths(tmp_path).paused.exists() == (paused is IN_FORCE)


def test_a_flash_that_failed_is_forced_again_by_the_next_run(tmp_path: Path, monkeypatch):
    _, result = run_with(tmp_path, monkeypatch, RAN_OUT, exit_code=1)
    assert result == "fail" and Paths(tmp_path).paused.exists()
