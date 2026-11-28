"""Checks of the installed labrador-cli against the real board, run in the session after
the install and before the app's --auto-qa, which needs the board to itself. --auto-qa
drives the board in-process through librador, so without these the command-line tool,
which ships in every package, would only ever be asked for --help.

The signals are at exactly 831 Hz (CLAUDE.md, the hard constraint): its period is not a
whole fraction of the 1 ms USB frame, so a lost or repeated frame shows in what the CLI
measures."""

from __future__ import annotations

import json
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any

from .checks import Checks
from .guest import Guest
from .platforms import Platform

SG1 = "sine:831:2:0.5"
SG2 = "triangle:831:1.5:0.8"
# The CLI's own frequency (from level crossings over the window) against the frequency the
# generator reports making. The app's suite allows 0.1 % on longer fits; a 0.2 s window of
# crossings is good to about 0.1 %.
FREQUENCY_TOLERANCE = 0.003
# A capture that had lost or corrupt USB frames is taken again, as the app's suite does:
# these checks judge the CLI, and a hypervisor can leave the board unserviced for a moment.
TRIES = 3
RETRY_WAIT_S = 1.0
PRE_S, POST_S = 0.002, 0.004
SAMPLE_RATE_HZ = 375000


class CheckFailed(Exception):
    """What a CLI check found wrong; recorded as that check's failure."""


def command_line(platform: Platform, argv: list[str]) -> str:
    """A guest command line that runs argv and exits with its exit code."""
    if platform.powershell:
        quoted = " ".join("'" + a.replace("'", "''") + "'" for a in argv)
        return f"& {quoted}; exit $LASTEXITCODE"
    return shlex.join(argv)


def kill_cli_command(platform: Platform) -> str:
    """A guest command that ends any labrador-cli still running, so that it lets go of the board."""
    if platform.powershell:
        return "Get-Process labrador-cli -ErrorAction SilentlyContinue | Stop-Process -Force"
    return "pkill -KILL -x labrador-cli; true"


def read_file_command(platform: Platform, path: str) -> str:
    # PowerShell 2.0 (Windows 7) has no Get-Content -Raw, and it wraps what the pipeline prints
    # at 79 characters when its output is redirected, so the text goes through [Console]::Out.
    if platform.powershell:
        return "[Console]::Out.Write([IO.File]::ReadAllText('" + path.replace("'", "''") + "'))"
    return "cat " + shlex.quote(path)


def field(data: Any, *path: str) -> Any:
    """data[path[0]][path[1]]..., failing the check when the CLI's JSON lacks a documented key."""
    for i, key in enumerate(path):
        if not isinstance(data, dict) or key not in data:
            raise CheckFailed(f"the CLI's JSON has no {'.'.join(path[:i + 1])}")
        data = data[key]
    return data


class CliChecks:
    def __init__(self, guest: Guest, platform: Platform, cli: str, checks: Checks, log_to: Path):
        self.guest = guest
        self.platform = platform
        self.cli = cli
        self.checks = checks
        self.log_to = log_to

    def run_all(self) -> None:
        for id, title, check in (
            ("cli_info", "labrador-cli info finds the board running this release's firmware", self.info),
            ("cli_measure_831hz", "labrador-cli measure reads an 831 Hz sine on CH1 and an 831 Hz triangle on CH2",
             self.measure),
            ("cli_capture_831hz", "labrador-cli capture triggers on an 831 Hz square and writes its CSV", self.capture),
        ):
            t0 = time.monotonic()
            try:
                message = check()
            except CheckFailed as e:
                self.checks.record(id, title, False, str(e), duration_s=time.monotonic() - t0)
            else:
                self.checks.record(id, title, True, message, duration_s=time.monotonic() - t0)

    def run_cli(self, args: list[str]) -> subprocess.CompletedProcess:
        """Run the CLI in the guest. One that doesn't finish in time has hung (the first
        Windows 7 run's `measure` did, on a stream that had stopped, and took the whole target
        with it): it is killed, so that the app's own QA still gets the board, and the check
        fails."""
        try:
            return self.guest.run(command_line(self.platform, [self.cli, *args]),
                                  timeout=self.platform.command_timeout_s, check=False, log_to=self.log_to)
        except subprocess.TimeoutExpired:
            self.guest.run(kill_cli_command(self.platform), timeout=self.platform.command_timeout_s, check=False,
                           log_to=self.log_to)
            raise CheckFailed(f"`labrador-cli {' '.join(args)}` did not finish within "
                              f"{self.platform.command_timeout_s:.0f} s and was killed") from None

    def cli_json(self, args: list[str]) -> dict:
        """Run the CLI and parse the JSON document it prints."""
        r = self.run_cli(args)
        if r.returncode != 0:
            raise CheckFailed(f"`labrador-cli {' '.join(args)}` exited {r.returncode}: {(r.stderr or r.stdout).strip()[-300:]}")
        try:
            data = json.loads(r.stdout)
        except json.JSONDecodeError as e:
            raise CheckFailed(f"`labrador-cli {' '.join(args)}` printed something that isn't JSON ({e}): "
                              f"{r.stdout.strip()[:200]!r}") from e
        if not isinstance(data, dict):
            raise CheckFailed(f"`labrador-cli {' '.join(args)}` printed JSON that isn't an object")
        return data

    def info(self) -> str:
        d = self.cli_json(["info", "--json"])
        state, current, transport = field(d, "state"), field(d, "firmware_current"), field(d, "transport")
        if state != "application":
            raise CheckFailed(f"the board is in state {state!r}, not running its firmware")
        if current is not True:
            raise CheckFailed(f"the board's firmware {field(d, 'firmware')} is not the one this release expects, "
                              f"{field(d, 'expected_firmware')}")
        return f"firmware current, USB transport {transport}"

    def measure(self) -> str:
        args = ["measure", "--sg1", SG1, "--sg2", SG2, "--seconds", "0.2", "--json"]
        retaken = 0
        while True:
            d = self.cli_json(args)
            lost = field(d, "frames", "dropped") + field(d, "frames", "bad_checksum")
            if lost == 0 or retaken == TRIES - 1:
                break
            retaken += 1
            time.sleep(RETRY_WAIT_S)
        parts = []
        for ch, sg in (("ch1", "sg1"), ("ch2", "sg2")):
            made = field(d, "stimulus", sg, "actual", "frequency_hz")
            if field(d, ch, "periodic") is not True:
                raise CheckFailed(f"{ch.upper()} shows no periodic signal (it swings {field(d, ch, 'vpp'):.3f} V) "
                                  f"while {sg.upper()} drives {made:.2f} Hz; {lost} USB frames lost in the window")
            read = field(d, ch, "frequency_hz")
            if abs(read / made - 1) > FREQUENCY_TOLERANCE:
                raise CheckFailed(f"{ch.upper()} reads {read:.2f} Hz where {sg.upper()} makes {made:.2f} Hz "
                                  f"(limit {FREQUENCY_TOLERANCE:.1%}); {lost} USB frames lost in the window")
            parts.append(f"{ch.upper()} {read:.2f} Hz of {made:.2f}")
        if lost:
            raise CheckFailed(f"{lost} USB frames were lost or corrupt in each of {TRIES} windows ({', '.join(parts)})")
        return ", ".join(parts) + f", over {field(d, 'transport')}" + (f"; {retaken} earlier windows lost frames" if retaken else "")

    def capture(self) -> str:
        csv = self.platform.abs_path("cli-capture.csv")
        args = ["capture", "--sg1", "square:831:2:0.5", "--trigger", "ch1:rising:1.5", "--pre", str(PRE_S),
                "--post", str(POST_S), "--timeout", "10", "--out", csv]
        retaken = 0
        while True:
            r = self.run_cli(args)
            if r.returncode != 0:
                raise CheckFailed(f"`labrador-cli {' '.join(args)}` exited {r.returncode}: "
                                  f"{(r.stderr or r.stdout).strip()[-300:]}")
            meta = self._read_json(csv + ".json")
            lost = field(meta, "frames_dropped") + field(meta, "frames_bad_checksum")
            if lost == 0 or retaken == TRIES - 1:
                break
            retaken += 1
            time.sleep(RETRY_WAIT_S)
        samples = round((PRE_S + POST_S) * SAMPLE_RATE_HZ)
        pre = round(PRE_S * SAMPLE_RATE_HZ)
        if (field(meta, "samples"), field(meta, "pre_samples")) != (samples, pre):
            raise CheckFailed(f"the capture has {field(meta, 'samples')} samples with {field(meta, 'pre_samples')} "
                              f"before the trigger, expected {samples} and {pre}")
        rows = self._read(csv).strip().splitlines()
        if rows[0] != "t,CH1,CH2" or len(rows) != samples + 1:
            raise CheckFailed(f"the CSV has the header {rows[0]!r} and {len(rows) - 1} rows, expected t,CH1,CH2 "
                              f"and {samples}")
        # t is 0 at the trigger sample, where CH1 has just risen through the level.
        t, ch1, _ = (float(v) for v in rows[1 + pre].split(","))
        before = float(rows[pre].split(",")[1])
        if t != 0 or not (before < 1.5 <= ch1):
            raise CheckFailed(f"the trigger row reads t={t}, CH1 {before} V then {ch1} V, expected t=0 and CH1 "
                              "rising through 1.5 V")
        if lost:
            raise CheckFailed(f"{lost} USB frames were lost or corrupt in each of {TRIES} captures")
        return (f"{samples} samples, trigger at row {pre}: CH1 {before:.3f} V then {ch1:.3f} V"
                + (f"; {retaken} earlier captures lost frames" if retaken else ""))

    def _read(self, path: str) -> str:
        return self.guest.run(read_file_command(self.platform, path), timeout=self.platform.command_timeout_s,
                              log_to=None).stdout.replace("\r\n", "\n")

    def _read_json(self, path: str) -> dict:
        text = self._read(path)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise CheckFailed(f"{path} isn't JSON ({e})") from e
        if not isinstance(data, dict):
            raise CheckFailed(f"{path} isn't a JSON object")
        return data
