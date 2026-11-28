"""Where a target runs: the platform's VMware Fusion VM, reset to its golden
snapshot (Linux, Windows), or a dedicated account on the host (macOS). Either
way the runner gets a Guest to ssh into."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import stop
from .config import Config
from .fusion import GOLDEN, one_vm, write_vmx
from .guest import Guest


@dataclass
class Session:
    guest: Guest
    alive: Callable[[], bool]
    # Host-side capture of the whole display, or None where the host can't see it.
    screendump: Callable[[Path], None] | None


@contextmanager
def vm_session(cfg: Config, platform, logs: Path) -> Iterator[Session]:
    """Boot the platform's VM from its golden snapshot; revert to it again afterwards."""
    vm = platform.vm(cfg)
    if not vm.vmx.exists() or GOLDEN not in vm.snapshots():
        raise FileNotFoundError(f"no golden image for {platform.name}; run `qa vm build {platform.name}`")
    with one_vm(on_wait=stop.check):
        # Also undoes whatever a run that died without cleaning up left behind.
        vm.revert(GOLDEN)
        # The session's memory and vCPU count come from the config, whatever the .vmx
        # saved with the snapshot says. (write_vmx keeps the snapshot's child disk.)
        write_vmx(cfg, vm.spec, vm.vmdir)
        # Fusion appends the guest's serial console to serial.log across boots, and the
        # revert leaves it alone, so start each session's log afresh. (vmware.log is per boot.)
        (vm.vmdir / "serial.log").unlink(missing_ok=True)
        try:
            vm.start()
            guest = Guest(platform.name, vm.wait_ip(platform.boot_timeout_s), powershell=platform.powershell)
            guest.wait_ssh(platform.boot_timeout_s, alive=vm.running)
            yield Session(guest=guest, alive=vm.running, screendump=vm.screendump)
        finally:
            if vm.running():
                vm.stop()
            for name in ("vmware.log", "serial.log"):
                if (vm.vmdir / name).exists():
                    shutil.copyfile(vm.vmdir / name, logs / name)
            vm.revert(GOLDEN)
