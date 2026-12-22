"""Stopping a QA run cleanly when the process gets SIGTERM (`qa stop`, the results site's
stop control through the dispatcher, the poll's service being stopped, a shutdown).

An exception raised from a signal handler at an arbitrary point could abort a cleanup
halfway and leave a VM running or the board in its bootloader, so the handler only sets a
flag, and raises RunStopped only while the main thread is inside an explicitly
interruptible region: the body of a target's session (staging, the install, starting the
app and watching it), where the session's own teardown is still to come. Everything else
(finally blocks, the session's teardown, writing results, the board check) runs with
interruption off, and the safe points outside the region (between targets, waiting for a
lock, waiting for a VM to boot) call check(). Only the first SIGTERM raises; a second one
during the cleanup it started changes nothing."""

from __future__ import annotations

import os
import signal
from collections.abc import Iterator
from contextlib import contextmanager


# `qa run` and `qa poll` exit with this when a stop request stopped them, as a shell reports
# a process that SIGTERM ended.
EXIT_STOPPED = 128 + signal.SIGTERM


class RunStopped(BaseException):
    """The run was asked to stop. A BaseException, like KeyboardInterrupt, so that the
    runner's `except Exception` (one target broke, carry on with the next) doesn't take a
    stop for a broken target."""


_requested = False
_interruptible = False


def install() -> None:
    """Handle SIGTERM in this process (`qa run`, `qa poll`). Call from the main thread."""
    signal.signal(signal.SIGTERM, _on_sigterm)


def _on_sigterm(signum, frame) -> None:
    global _requested, _interruptible
    first = not _requested
    _requested = True
    # os.write, not log(): the main thread may be in the middle of writing to stderr, and a
    # buffered write from a signal handler there raises "reentrant call".
    os.write(2, b"SIGTERM: stopping the run\n" if first else b"SIGTERM again: already stopping the run\n")
    if first and _interruptible:
        _interruptible = False
        raise RunStopped("stopped by SIGTERM")


def requested() -> bool:
    return _requested


def check() -> None:
    """A safe point: raise RunStopped if a stop was asked for."""
    if _requested:
        raise RunStopped("stopped by SIGTERM")


@contextmanager
def interruptible() -> Iterator[None]:
    """A region a SIGTERM may interrupt at any point by raising RunStopped. Entering it after
    a stop was asked for raises at once."""
    global _interruptible
    if _interruptible:
        raise RuntimeError("interruptible regions don't nest")
    check()
    _interruptible = True
    try:
        yield
    finally:
        _interruptible = False
