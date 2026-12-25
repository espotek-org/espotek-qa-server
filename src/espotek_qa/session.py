"""Where a target runs: the platform's VM on the KVM host, booted from its golden image. The
runner gets a Guest to ssh into."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import stop
from .config import Config
from .guest import Guest
from .vmhost import one_vm, status


@dataclass
class Session:
    guest: Guest
    alive: Callable[[], bool]
    screendump: Callable[[Path], None]  # the VM's whole display, captured on the host
    # cuts the board's power: ms off, ms on after it, how many times; None: the host has no relay
    unplug: Callable[[int, int, int], None] | None


@contextmanager
def vm_session(cfg: Config, platform, logs: Path) -> Iterator[Session]:
    """Boot the platform's VM on a fresh overlay of its golden image, and power it off afterwards."""
    vm = platform.vm(cfg)
    if vm.golden_or_none() is None:
        raise FileNotFoundError(f"no golden image for {platform.name}; run `qa vm build {platform.name}`")
    with one_vm(cfg, on_wait=stop.check):
        vm.start()
        try:
            guest = platform.guest(vm)
            guest.wait_ssh(platform.boot_timeout_s, alive=vm.running)
            platform.wait_ready(guest)
            yield Session(guest=guest, alive=vm.running, screendump=vm.screendump,
                          unplug=vm.unplug if status(cfg)["relay"] else None)
        finally:
            if vm.running():
                vm.stop()
            vm.save_logs(logs)
