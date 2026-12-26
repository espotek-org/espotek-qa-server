"""Host configuration and the on-disk layout of a QA tester.

Everything lives under QA_HOME (/srv/espotek-qa by default, on the controller VM; the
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

QA_HOME = Path(os.environ.get("ESPOTEK_QA_HOME", "/srv/espotek-qa"))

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
    def host_key(self) -> Path:
        """The key the VM host lets run host/qa_vm.py's requests, and nothing else."""
        return self.home / "ssh" / "host_ed25519"

    @property
    def host_known_hosts(self) -> Path:
        return self.home / "ssh" / "host_known_hosts"

    def build_dir(self, platform: str) -> Path:
        """What building a platform's golden image leaves to look at: screens and logs."""
        return self.home / "builds" / platform

    @property
    def cache(self) -> Path:
        return self.home / "cache"

    @property
    def results(self) -> Path:
        """Everything a run records, and what the results site serves. The name is from when the
        tester was a Mac: .noindex kept Spotlight out of it (FINDINGS.md, 2026-11-29)."""
        return self.home / "results.noindex"

    @property
    def state(self) -> Path:
        return self.home / "state"

    @property
    def vm_lock(self) -> Path:
        """Held while a test VM exists (run session, image build, shell): the host runs one at a time."""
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
    def paused(self) -> Path:
        """{"reason", "since", "until"} while somebody works on the tester by hand (`qa pause`).
        Unlike a lock it stays between their commands and across a reboot, until `qa resume`. Past
        its `until` it holds nothing up, and the next run removes it (pause.py). It is in the
        results directory so that the site can say why nothing starts."""
        return self.results / "paused.json"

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
    platforms: list[str]
    host_ssh: str  # user@address of the VM host, as this machine reaches it
    guest_host: str  # where the host forwards the running test VM's sshd
    guest_port: int
    windows_password: str


def load_config() -> Config:
    with PATHS.config.open("rb") as f:
        raw = tomllib.load(f)
    return Config(
        release_repo=raw["release"]["repo"],
        release_tag=raw["release"]["tag"],
        board_lock=Path(raw["board"]["lock"]),
        platforms=list(raw["run"]["platforms"]),
        host_ssh=raw["host"]["ssh"],
        guest_host=raw["host"]["guest_address"],
        guest_port=int(raw["host"]["guest_port"]),
        windows_password=raw["guests"]["windows_password"],
    )
