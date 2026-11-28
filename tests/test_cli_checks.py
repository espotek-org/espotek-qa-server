import json
import subprocess
from pathlib import Path

from espotek_qa.checks import Checks
from espotek_qa.cli_checks import CliChecks, command_line, read_file_command


class Sh:
    powershell = False
    command_timeout_s = 60

    def abs_path(self, *parts: str) -> str:
        return "/".join(["/home/qa/qa-run", *parts])


class Ps(Sh):
    powershell = True

    def abs_path(self, *parts: str) -> str:
        return "\\".join([r"C:\Users\qa\qa-run", *parts])


INFO = {"command": "info", "state": "application", "firmware": {"version": 13, "variant": 3},
        "expected_firmware": {"version": 13, "variant": 3}, "firmware_current": True, "transport": "iso6",
        "calibration": None}


def measure(ch1_hz=829.65, ch2_hz=829.7, dropped=0, periodic=True) -> dict:
    channel = lambda hz: {"samples": 75000, "vpp": 2.1, "periodic": periodic, "frequency_hz": hz}  # noqa: E731
    return {"command": "measure", "transport": "iso6",
            "stimulus": {"psu_v": 4.5, "sg1": {"actual": {"frequency_hz": 829.646}},
                         "sg2": {"actual": {"frequency_hz": 829.646}}},
            "ch1": channel(ch1_hz), "ch2": channel(ch2_hz),
            "frames": {"ok": 200 - dropped, "bad_checksum": 0, "dropped": dropped, "unvalidated": 0}}


def capture_files(dropped=0, low=0.49, high=2.5) -> tuple[dict, str]:
    rows = ["t,CH1,CH2"] + [f"{(i - 750) / 375000:.9g},{low if i < 750 else high},0.06" for i in range(2250)]
    return ({"sample_rate_hz": 375000, "samples": 2250, "pre_samples": 750, "frames_bad_checksum": 0,
             "frames_dropped": dropped}, "\n".join(rows) + "\n")


class FakeGuest:
    """Answers the CLI's commands from a script: a list of results per command, used in order."""

    def __init__(self, info, measures, captures):
        self.info, self.measures, self.captures = info, list(measures), list(captures)
        self.meta, self.csv = None, None
        self.commands: list[str] = []

    def run(self, command, *, timeout, check=True, log_to=None):
        self.commands.append(command)
        done = lambda out, code=0, err="": subprocess.CompletedProcess(command, code, out, err)  # noqa: E731
        if " info " in command or command.endswith("--json") and "info" in command:
            return done(json.dumps(self.info)) if isinstance(self.info, dict) else done("", *self.info)
        if "measure" in command:
            return done(json.dumps(self.measures.pop(0)))
        if "capture" in command and "--out" in command:
            self.meta, self.csv = self.captures.pop(0)
            return done("wrote the capture\n")
        if command.startswith("cat ") or "ReadAllText" in command:
            return done(json.dumps(self.meta) if ".json" in command else self.csv)
        raise AssertionError(f"unexpected command {command!r}")


def run(guest, platform=None, tmp=Path("/tmp")) -> dict[str, dict]:
    checks = Checks("install")
    CliChecks(guest, platform or Sh(), "/usr/bin/labrador-cli", checks, tmp / "unused.log").run_all()
    return {item["id"]: item for item in checks.items}


def patch_sleep(monkeypatch):
    monkeypatch.setattr("espotek_qa.cli_checks.time.sleep", lambda s: None)


def test_a_healthy_cli_passes_all_three(tmp_path):
    guest = FakeGuest(INFO, [measure()], [capture_files()])
    items = run(guest, tmp=tmp_path)
    assert [(i, items[i]["status"]) for i in items] == [("install.cli_info", "pass"),
                                                        ("install.cli_measure_831hz", "pass"),
                                                        ("install.cli_capture_831hz", "pass")]
    assert "over iso6" in items["install.cli_measure_831hz"]["message"]
    # exactly 831 Hz, on both generators and for the capture's trigger
    assert sum(c.count(":831:") for c in guest.commands) == 3


def test_a_board_on_other_firmware_fails_info(tmp_path):
    items = run(FakeGuest(INFO | {"firmware_current": False}, [measure()], [capture_files()]), tmp=tmp_path)
    assert items["install.cli_info"]["status"] == "fail"
    assert "not the one this release expects" in items["install.cli_info"]["message"]
    assert items["install.cli_measure_831hz"]["status"] == "pass"  # the other checks still run


def test_a_cli_that_exits_nonzero_fails_with_its_output(tmp_path):
    items = run(FakeGuest((3, "labrador-cli: no board found"), [measure()], [capture_files()]), tmp=tmp_path)
    assert items["install.cli_info"]["status"] == "fail"
    assert "exited 3" in items["install.cli_info"]["message"] and "no board found" in items["install.cli_info"]["message"]


def test_a_wrong_frequency_fails_measure(tmp_path):
    # what a lost frame does to an 831 Hz signal: nowhere near 829.65 Hz
    items = run(FakeGuest(INFO, [measure(ch2_hz=1525.2)], [capture_files()]), tmp=tmp_path)
    assert items["install.cli_measure_831hz"]["status"] == "fail"
    assert "CH2 reads 1525.20 Hz where SG2 makes 829.65 Hz" in items["install.cli_measure_831hz"]["message"]


def test_a_window_that_lost_frames_is_measured_again(tmp_path, monkeypatch):
    patch_sleep(monkeypatch)
    items = run(FakeGuest(INFO, [measure(dropped=40), measure()], [capture_files(dropped=3), capture_files()]),
                tmp=tmp_path)
    assert items["install.cli_measure_831hz"]["status"] == "pass"
    assert "1 earlier windows lost frames" in items["install.cli_measure_831hz"]["message"]
    assert items["install.cli_capture_831hz"]["status"] == "pass"


def test_frames_lost_in_every_window_fail(tmp_path, monkeypatch):
    patch_sleep(monkeypatch)
    items = run(FakeGuest(INFO, [measure(dropped=40)] * 3, [capture_files(dropped=2)] * 3), tmp=tmp_path)
    assert items["install.cli_measure_831hz"]["status"] == "fail"
    assert "lost or corrupt in each of 3 windows" in items["install.cli_measure_831hz"]["message"]
    assert items["install.cli_capture_831hz"]["status"] == "fail"


def test_a_missing_documented_key_fails_the_check_and_names_it(tmp_path):
    broken = measure()
    del broken["stimulus"]["sg2"]["actual"]
    items = run(FakeGuest(INFO, [broken], [capture_files()]), tmp=tmp_path)
    assert items["install.cli_measure_831hz"]["status"] == "fail"
    assert "no stimulus.sg2.actual" in items["install.cli_measure_831hz"]["message"]


def test_a_trigger_row_that_did_not_cross_the_level_fails_capture(tmp_path):
    items = run(FakeGuest(INFO, [measure()], [capture_files(high=1.2)]), tmp=tmp_path)
    assert items["install.cli_capture_831hz"]["status"] == "fail"
    assert "rising through 1.5 V" in items["install.cli_capture_831hz"]["message"]


def test_command_lines_quote_for_each_shell():
    cli = r"C:\Program Files\EspoTek Labrador\labrador-cli.exe"
    assert command_line(Ps(), [cli, "info", "--json"]) == (
        r"& 'C:\Program Files\EspoTek Labrador\labrador-cli.exe' 'info' '--json'; exit $LASTEXITCODE")
    assert command_line(Sh(), ["/usr/bin/labrador-cli", "measure", "--sg1", "sine:831:2:0.5"]) == (
        "/usr/bin/labrador-cli measure --sg1 sine:831:2:0.5")
    # through [Console]::Out: PowerShell 2.0 wraps what the pipeline prints at 79 characters
    assert read_file_command(Ps(), r"C:\Users\qa\qa-run\cli-capture.csv.json") == (
        r"[Console]::Out.Write([IO.File]::ReadAllText('C:\Users\qa\qa-run\cli-capture.csv.json'))")
    assert read_file_command(Sh(), "/home/qa/qa-run/x y.csv") == "cat '/home/qa/qa-run/x y.csv'"


def test_a_cli_that_hangs_is_killed_and_fails_its_check(tmp_path):
    class Hanging(FakeGuest):
        def run(self, command, *, timeout, check=True, log_to=None):
            if "measure" in command:
                self.commands.append(command)
                raise subprocess.TimeoutExpired(command, timeout)
            if "pkill" in command:
                self.commands.append(command)
                return subprocess.CompletedProcess(command, 0, "", "")
            return super().run(command, timeout=timeout, check=check, log_to=log_to)

    guest = Hanging(INFO, [], [capture_files()])
    items = run(guest, tmp=tmp_path)
    assert items["install.cli_measure_831hz"]["status"] == "fail"
    assert "did not finish within 60 s and was killed" in items["install.cli_measure_831hz"]["message"]
    assert any("pkill -KILL -x labrador-cli" in c for c in guest.commands)
    assert items["install.cli_capture_831hz"]["status"] == "pass"  # the checks after it still run
