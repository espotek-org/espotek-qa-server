"""Guest platforms (one golden VM image each) and test targets (one release
asset each, installed into its platform's VM, fresh from the golden image)."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Protocol

from ..checks import Checks
from ..config import PATHS, Config
from ..guest import Guest
from ..vmhost import Vm


@dataclass(frozen=True)
class Installed:
    labrador: str  # path inside the guest
    labrador_cli: str


class Platform(Protocol):
    name: str
    powershell: bool  # guest commands are PowerShell (Windows), not sh
    boot_timeout_s: float
    command_timeout_s: float  # for quick guest commands

    def build_base(self, cfg: Config, *, force: bool, resume: bool = False) -> None: ...

    def vm(self, cfg: Config) -> Vm: ...

    def guest(self, vm: Vm) -> Guest:
        """The account in the VM that the tests run in."""
        ...

    def wait_ready(self, guest: Guest) -> None:
        """Wait, once sshd answers, for whatever else a session needs (a desktop to draw on)."""
        ...

    def stage_dir(self) -> str:
        """Guest-side directory for a run, relative to the qa user's home (for scp)."""
        ...

    def abs_path(self, *parts: str) -> str:
        """Absolute guest path of stage_dir()/parts (for commands run in the guest)."""
        ...

    def mkdir_stage_cmd(self) -> str: ...

    def mkdir_cmd(self, path: str) -> str:
        """Shell command that makes a directory, and those above it."""
        ...

    def write_line_cmd(self, path: str, line: str) -> str:
        """Shell command that makes a file holding `line` and a newline."""
        ...

    def file_exists_cmd(self, path: str) -> str:
        """Shell command that exits 0 iff the guest file exists."""
        ...

    def snapshot_out_cmd(self) -> str:
        """Shell command that makes <stage>/out-pull a copy of <stage>/out without the *.tmp
        files --auto-qa is still writing, for the host to copy while nothing changes it, and
        prints one line for every file in the copy: its size, its modification time (any
        token that changes when the file does) and its path under out-pull, with forward
        slashes. The host fetches only the files whose line has changed (runner.OutputPull)."""
        ...

    def start_auto_qa(self, guest: Guest, argv: list[str]) -> None:
        """Start `labrador --auto-qa <dir>` detached, in the desktop session, with stdout/stderr
        going to <stage>/auto-qa.log and the exit code to <stage>/exit_code when it ends."""
        ...

    def exit_code_or_none(self, guest: Guest) -> int | None:
        """--auto-qa's exit code once it has ended; None while it is still running."""
        ...

    def last_line(self, guest: Guest, path: str) -> str:
        """Last line of a guest file, or "" if it doesn't exist (yet) or is empty."""
        ...

    def stop_auto_qa(self, guest: Guest) -> None: ...


class Target(Protocol):
    id: str
    platform: Platform
    asset_name: str

    def install(self, guest: Guest, asset: Path, signed: bool, checks: Checks, log_to: Path,
                snap: Callable[[str], None]) -> Installed:
        """Install the asset as a user would, recording checks. `signed` is Release.signed.
        `snap(caption)` takes a VM screenshot."""
        ...


def new_build(platform: Platform, cfg: Config, *, force: bool) -> tuple[Vm, Path]:
    """Start a golden image build: the VM with an empty build directory on the host, and an empty
    local directory for the build's screens and logs. The image there is now stays in use until
    the new one is sealed."""
    vm = platform.vm(cfg)
    if vm.golden_or_none() is not None and not force:
        raise FileExistsError(f"{platform.name} has a golden image; pass --force to replace it")
    vm.build_new()
    d = PATHS.build_dir(platform.name)
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    return vm, d
