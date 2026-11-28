"""Cross-process locks (flock(2) on shared files, which macOS's fcntl locks also respect).

Always take them in this order to stay deadlock-free: run, board, VM."""

from __future__ import annotations

import fcntl
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

from .config import log


@contextmanager
def flock(path: Path, what: str, *, on_wait: Callable[[], None] | None = None):
    """Exclusive flock(2) on a shared lock file, waiting with progress. `on_wait` is called
    every time round the wait, before the lock is held (stop.check, so that a run asked to
    stop stops waiting)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        t0 = time.monotonic()
        last = 0.0
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if on_wait is not None:
                    on_wait()
                waited = time.monotonic() - t0
                if waited - last >= 30:
                    log(f"waiting for the {what} lock ({path}), {waited:.0f}s so far")
                    last = waited
                time.sleep(2)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def is_held(path: Path) -> bool:
    """Whether another process holds the lock right now (taking it for a moment to find out)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False
