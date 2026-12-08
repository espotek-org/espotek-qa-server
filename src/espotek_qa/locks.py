"""Cross-process locks (flock(2) on shared files, which macOS's fcntl locks also respect).

Always take them in this order to stay deadlock-free: hold, run, board, VM. A lock taken
without waiting (flock_if_free, is_held) can't deadlock and may be taken at any point."""

from __future__ import annotations

import fcntl
import time
from collections.abc import Callable, Generator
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


@contextmanager
def flock_if_free(path: Path) -> Generator[bool]:
    """Take the lock only if nobody holds it, without waiting: yields whether it was taken,
    and holds it for the block when it was."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def is_held(path: Path) -> bool:
    """Whether another process holds the lock right now (taking it for a moment to find out)."""
    with flock_if_free(path) as taken:
        return not taken
