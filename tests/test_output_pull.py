"""The copy of the guest's --auto-qa output directory that the host keeps while a target runs:
only the files that are new or changed are fetched, the report last."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from espotek_qa import guest as guest_module
from espotek_qa.guest import Guest
from espotek_qa.platforms.registry import platform
from espotek_qa.runner import OutputPull, parse_listing


class FakeGuest:
    """A guest whose output directory is a local one; records what each pull fetched."""

    def __init__(self, out: Path):
        self.name = "qa-test"
        self.out = out
        self.fetched: list[list[str]] = []

    def run(self, command: str, *, timeout: float, check: bool = True, log_to=None):
        files = sorted(f for f in self.out.rglob("*") if f.is_file())
        listing = "".join(f"{f.stat().st_size} {f.stat().st_mtime_ns} {f.relative_to(self.out).as_posix()}\n" for f in files)
        return subprocess.CompletedProcess(command, 0, listing, "")

    def get_files(self, remote_dir: str, names: list[str], local_dir: Path, *, timeout: float = 1800) -> None:
        assert remote_dir == "qa-run/out-pull"
        self.fetched.append(names)
        for name in names:
            (local_dir / name).parent.mkdir(parents=True, exist_ok=True)
            (local_dir / name).write_bytes((self.out / name).read_bytes())


PLATFORM = SimpleNamespace(snapshot_out_cmd=lambda: "snapshot", stage_dir=lambda: "qa-run", command_timeout_s=1.0)


def write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def test_a_pull_fetches_only_what_is_new_or_changed_and_the_report_last(tmp_path: Path):
    out, tdir = tmp_path / "out", tmp_path / "target"
    write(out / "report.json", "{}")
    write(out / "progress.log", "1/3\n")
    write(out / "captures" / "a.csv", "t,CH1\n")
    g = FakeGuest(out)
    pull = OutputPull(g, PLATFORM, tdir)

    pull.pull()
    assert g.fetched == [["captures/a.csv", "progress.log", "report.json"]]
    assert (tdir / "auto-qa" / "captures" / "a.csv").read_text() == "t,CH1\n"

    # nothing changed: nothing is fetched (a 60 s soak writes no file but the progress log)
    pull.pull()
    assert g.fetched == [["captures/a.csv", "progress.log", "report.json"]]

    # a new capture, and the report and the log rewritten: those three, the report last
    write(out / "captures" / "b.csv", "t,CH1\n0,1\n")
    write(out / "report.json", '{"tests": [1]}')
    write(out / "progress.log", "1/3\n2/3\n")
    pull.pull()
    assert g.fetched[-1] == ["captures/b.csv", "progress.log", "report.json"]
    assert (tdir / "auto-qa" / "report.json").read_text() == '{"tests": [1]}'
    assert (tdir / "auto-qa" / "captures" / "a.csv").exists()


def test_a_file_the_guest_no_longer_has_is_removed(tmp_path: Path):
    out, tdir = tmp_path / "out", tmp_path / "target"
    write(out / "report.json", "{}")
    write(out / "progress.log", "1/3\n")
    write(out / "plots" / "old.png", "png")
    g = FakeGuest(out)
    pull = OutputPull(g, PLATFORM, tdir)
    pull.pull()
    (out / "plots" / "old.png").unlink()
    pull.pull()
    assert not (tdir / "auto-qa" / "plots" / "old.png").exists()
    assert (tdir / "auto-qa" / "report.json").exists()


def test_a_listing_without_the_progress_log_is_an_error_not_an_empty_directory(tmp_path: Path):
    out, tdir = tmp_path / "out", tmp_path / "target"
    write(out / "report.json", "{}")
    write(out / "progress.log", "1/3\n")
    g = FakeGuest(out)
    pull = OutputPull(g, PLATFORM, tdir)
    pull.pull()
    g.run = lambda command, **kw: subprocess.CompletedProcess(command, 0, "", "")  # a listing that printed nothing
    with pytest.raises(RuntimeError, match="no progress.log"):
        pull.pull()
    assert (tdir / "auto-qa" / "report.json").exists()


def test_listings_from_each_kind_of_guest_parse_to_the_same_paths():
    linux = "120 1764331200.1234567890 report.json\n88 1764331201.0000000000 captures/sg1 only.csv\n"
    macos = "120 1764331200.123456789 ./report.json\n88 1764331201.000000000 ./captures/sg1 only.csv\n"
    windows = "120 639000000001234567 report.json\r\n88 639000000010000000 captures/sg1 only.csv\r\n"
    for text in (linux, macos, windows):
        assert list(parse_listing(text)) == ["report.json", "captures/sg1 only.csv"]
    assert parse_listing(linux)["report.json"] == "120 1764331200.1234567890"
    assert parse_listing("") == {}


@pytest.mark.parametrize("name", ["../outside.json", "/etc/passwd", "a/../../b", "a//b", "a\\b", "./"])
def test_a_listed_path_that_leaves_the_directory_is_refused(name: str):
    with pytest.raises(ValueError, match="listed an output file"):
        parse_listing(f"1 2 {name}\n")


def test_every_platforms_snapshot_command_lists_what_it_copied():
    linux, macos, windows = (platform(name).snapshot_out_cmd() for name in ("linux", "macos", "windows7"))
    assert "--exclude='*.tmp'" in linux and "find . -type f -printf '%s %T@ %P\\n'" in linux
    assert "--exclude='*.tmp'" in macos and "stat -f '%z %Fm %N'" in macos
    assert "/XF *.tmp" in windows and "LastWriteTimeUtc.Ticks" in windows and ".Replace('\\', '/')" in windows
    # PowerShell 2.0 wraps pipeline output at 79 characters; the listing must not go through it
    assert "[Console]::Out.WriteLine((" in windows and windows.startswith("$ErrorActionPreference = 'Stop'; ")


def test_a_listing_line_cut_in_two_is_refused():
    with pytest.raises(ValueError, match="not a size, a modification time and a path"):
        parse_listing("30420 639314704930468750 screenshots/gui.mobile_480x720.no\nboard.png\n")


def test_get_files_fetches_through_one_sftp_batch_and_renames_into_place(tmp_path: Path, monkeypatch):
    calls = []

    def fake_run(argv, *, input, capture_output, text, timeout):
        calls.append((argv, input))
        for line in input.splitlines():  # do what sftp would: write each local file named
            local = line.split('" "')[1].rstrip('"')
            Path(local).write_text("x")
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(guest_module.subprocess, "run", fake_run)
    g = Guest("qa-linux", "192.0.2.10", 22)
    g.get_files("qa-run/out-pull", ["report.json", "captures/a b.csv"], tmp_path / "auto-qa")
    (argv, batch), = calls
    assert argv[0] == "sftp" and argv[-3:] == ["-b", "-", "qa@192.0.2.10"]
    assert batch == (f'get "qa-run/out-pull/report.json" "{tmp_path}/auto-qa/report.json.part"\n'
                     f'get "qa-run/out-pull/captures/a b.csv" "{tmp_path}/auto-qa/captures/a b.csv.part"\n')
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file()) == [
        "auto-qa/captures/a b.csv", "auto-qa/report.json"]
    assert (tmp_path / "auto-qa" / "report.json").stat().st_mode & 0o777 == 0o644


def test_get_files_fails_loudly_when_sftp_does(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(guest_module.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", "File not found"))
    with pytest.raises(RuntimeError, match="sftp exited 1"):
        Guest("qa-linux", "192.0.2.10", 22).get_files("qa-run/out-pull", ["report.json"], tmp_path / "auto-qa")
