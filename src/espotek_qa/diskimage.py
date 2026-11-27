"""Disk images (a release's DMG, a Windows ISO) mounted read-only on the host."""

from __future__ import annotations

import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import log

# hdiutil exits with the errno; 16 is EBUSY ("Resource busy").
DETACH_BUSY = 16
DETACH_TRIES = 10
DETACH_WAIT_S = 3


@contextmanager
def attached(image: Path) -> Iterator[Path]:
    """Mount `image` read-only where Finder doesn't show it, and yield the mount point."""
    with tempfile.TemporaryDirectory() as tmp:
        mnt = Path(tmp) / "mnt"
        mnt.mkdir()
        subprocess.run(["hdiutil", "attach", "-quiet", "-readonly", "-nobrowse", "-mountpoint", str(mnt), str(image)],
                       check=True)
        try:
            yield mnt
        finally:
            detach(mnt)


def detach(mnt: Path) -> None:
    """Unmount an image. Right after a program run from it exits, macOS can hold the volume
    for a moment (a run on 2026-11-25 failed there with "Resource busy" after the DMG's
    labrador-cli), so a busy volume is retried for up to 30 s; any other failure raises."""
    for attempt in range(1, DETACH_TRIES + 1):
        r = subprocess.run(["hdiutil", "detach", "-quiet", str(mnt)], capture_output=True, text=True)
        if r.returncode == 0:
            return
        if r.returncode != DETACH_BUSY:
            raise subprocess.CalledProcessError(r.returncode, r.args, r.stdout, r.stderr)
        log(f"hdiutil detach {mnt}: busy (attempt {attempt} of {DETACH_TRIES}); waiting {DETACH_WAIT_S}s")
        time.sleep(DETACH_WAIT_S)
    raise TimeoutError(f"hdiutil detach {mnt}: still busy after {DETACH_TRIES * DETACH_WAIT_S}s")
