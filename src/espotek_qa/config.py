"""Host configuration and the on-disk layout of a QA tester.

Everything lives under QA_HOME (/Users/Shared/espotek-qa by default; the
ESPOTEK_QA_HOME override exists for developing this repo on a machine that is
not the tester). bootstrap.sh writes config.toml; every key in it is required.
"""

from __future__ import annotations

import os
import sys
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

QA_HOME = Path(os.environ.get("ESPOTEK_QA_HOME", "/Users/Shared/espotek-qa"))

_T0 = time.monotonic()


def log(msg: str) -> None:
    """Progress line with elapsed time since the process started."""
    elapsed = time.monotonic() - _T0
    print(f"[{elapsed:7.1f}s] {msg}", file=sys.stderr, flush=True)


@dataclass(frozen=True)
class Paths:
    home: Path

    @property
    def config(self) -> Path:
        return self.home / "config.toml"

    @property
    def ssh_key(self) -> Path:
        return self.home / "ssh" / "id_ed25519"

    @property
    def vms(self) -> Path:
        return self.home / "vms"

    def vm_dir(self, platform: str) -> Path:
        return self.vms / platform

    @property
    def cache(self) -> Path:
        return self.home / "cache"

    @property
    def results(self) -> Path:
        """Everything a run records, and what the results site serves. The name ends in
        .noindex so that Spotlight leaves the directory alone: under a plain name it indexed
        every file a run wrote (14,424 screenshots by 2026-11-29), at up to 200% of this
        two-core host's CPU for seconds at a time, and a guest's USB stream lost frames in
        those seconds (FINDINGS.md)."""
        return self.home / "results.noindex"

    @property
    def state(self) -> Path:
        return self.home / "state"

    @property
    def vm_lock(self) -> Path:
        """Held while a VM exists (run session, image build, shell): RAM for one VM at a time."""
        return self.state / "vm.lock"

    @property
    def run_lock(self) -> Path:
        """One QA run at a time."""
        return self.state / "run.lock"

    @property
    def hold(self) -> Path:
        """Held by whatever goes before the queue, and the dispatcher starts nothing from the
        queue while it is held: `qa poll` from the moment it finds a new release until that
        release's run has ended, a `qa run` started by hand, and a deploy (bootstrap.sh) while
        it waits for the run in progress to end and replaces the app. A lock rather than a file
        naming a pid, because a lock goes with its process however that ends (a kill, a
        reboot), so it can't be left behind naming a pid that is reused."""
        return self.state / "hold.lock"

    @property
    def running(self) -> Path:
        """{"run_id", "pid"} of the run holding the run lock, while it holds it."""
        return self.state / "running.json"

    @property
    def requests(self) -> Path:
        """The spool the results site (account qaweb) and `qa queue`/`qa stop` write requests into."""
        return self.home / "requests"

    @property
    def queue_state(self) -> Path:
        """The dispatcher's queue."""
        return self.state / "queue.json"

    @property
    def queue_view(self) -> Path:
        """The queue as the results site shows it (the site reads only the results directory)."""
        return self.results / "queue.json"

    @property
    def dispatch_lock(self) -> Path:
        """One dispatcher at a time."""
        return self.state / "dispatch.lock"

    @property
    def queue_logs(self) -> Path:
        """The output of each `qa run` the dispatcher starts, by request id."""
        return self.home / "logs" / "queue"


PATHS = Paths(QA_HOME)


@dataclass(frozen=True)
class Config:
    release_repo: str
    release_tag: str
    board_lock: Path
    usb_ids: list[tuple[int, int]]
    platforms: list[str]
    vm_memory_mb: int
    vm_cpus: int
    windows_password: str


def _parse_usb_id(text: str) -> tuple[int, int]:
    vid, pid = text.split(":")
    return int(vid, 16), int(pid, 16)


def load_config() -> Config:
    with PATHS.config.open("rb") as f:
        raw = tomllib.load(f)
    return Config(
        release_repo=raw["release"]["repo"],
        release_tag=raw["release"]["tag"],
        board_lock=Path(raw["board"]["lock"]),
        usb_ids=[_parse_usb_id(u) for u in raw["board"]["usb_ids"]],
        platforms=list(raw["run"]["platforms"]),
        vm_memory_mb=int(raw["vm"]["memory_mb"]),
        vm_cpus=int(raw["vm"]["cpus"]),
        windows_password=raw["vm"]["windows_password"],
    )
