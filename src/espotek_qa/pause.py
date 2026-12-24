"""`qa pause` and `qa resume`: the tester to yourself, for work by hand.

While it is paused nothing starts from the queue and no new release is tested; both wait, and carry
on after `qa resume`. A `qa run` by hand needs --while-paused. Holding the locks from a shell instead
is not enough: they are free for a moment between one command and the next, and on 25 December 2026 a
queued run started in such a moment, on a tester that was half way through an update."""

from __future__ import annotations

import json
import time

from . import locks
from .config import Paths, log
from .dispatch import POLL_S
from .runner import now_iso, write_json


def paused_or_none(paths: Paths) -> dict | None:
    return json.loads(paths.paused.read_text()) if paths.paused.exists() else None


def describe(paused: dict) -> str:
    return f"the tester has been paused since {paused['since']}: {paused['reason']}"


def pause(paths: Paths, reason: str, *, settle_s: float = 2 * POLL_S) -> None:
    """Returns once nothing is running. Raises if it is paused already: somebody else has it."""
    already = paused_or_none(paths)
    if already is not None:
        raise RuntimeError(describe(already))
    write_json(paths.paused, {"reason": reason, "since": now_iso()})
    log("paused; nothing new starts until `qa resume`")
    # A run the dispatcher decided on just before may not hold its lock yet, but is in the queue's
    # record by the dispatcher's next step.
    time.sleep(settle_s)
    said = 0.0
    while True:
        queue = json.loads(paths.queue_state.read_text()) if paths.queue_state.exists() else {"items": []}
        if not (any(i["status"] == "running" for i in queue["items"]) or locks.is_held(paths.run_lock)
                or locks.is_held(paths.hold)):
            break
        if time.monotonic() - said >= 60:
            said = time.monotonic()
            log("waiting for what is running to end (`qa stop` ends it early)")
        time.sleep(settle_s / 2)
    log("nothing is running: the tester is yours")


def resume(paths: Paths) -> None:
    if paused_or_none(paths) is None:
        raise RuntimeError("the tester isn't paused")
    paths.paused.unlink()
    log("resumed; the queue carries on")
