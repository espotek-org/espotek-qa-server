"""`qa pause` and `qa resume`: the tester to yourself, for work by hand.

While it is paused nothing starts from the queue and no new release is tested; both wait, and carry
on after `qa resume`. A `qa run` by hand needs --while-paused. Holding the locks from a shell instead
is not enough: they are free for a moment between one command and the next, and on 25 December 2026 a
queued run started in such a moment, on a tester that was half way through an update.

Every pause has a time limit, which `qa extend` moves. On 26 December 2026 an agent was cut off while
it held one, and the tester stood idle for seven hours. A pause that has run out holds nothing up, but
its file stays: whoever left may have left trial firmware on the board, perhaps under the release's own
version number, so the next run flashes the release's firmware whatever version the board reports, and
then removes the file (runner.py)."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

from . import locks
from .config import Paths, log
from .dispatch import POLL_S
from .runner import now_iso, write_json

MAX_MINUTES = 240


def in_force(paused: dict) -> bool:
    return datetime.now(UTC) < datetime.fromisoformat(paused["until"])


def _file_or_none(paths: Paths) -> dict | None:
    return json.loads(paths.paused.read_text()) if paths.paused.exists() else None


def paused_or_none(paths: Paths) -> dict | None:
    """The pause in force; None too when the last one has run out."""
    paused = _file_or_none(paths)
    return paused if paused is not None and in_force(paused) else None


def ran_out_or_none(paths: Paths) -> dict | None:
    """A pause that ran out, until a run has put the release's firmware back on the board."""
    paused = _file_or_none(paths)
    return paused if paused is not None and not in_force(paused) else None


def describe(paused: dict) -> str:
    return (f"the tester has been paused since {paused['since']}, until {paused['until']} at the latest: "
            f"{paused['reason']}")


def describe_ran_out(paused: dict) -> str:
    return f"the pause of {paused['since']} ran out at {paused['until']}: {paused['reason']}"


def _until(minutes: int) -> str:
    if not 1 <= minutes <= MAX_MINUTES:
        raise ValueError(f"a pause lasts 1 to {MAX_MINUTES} minutes, not {minutes}; `qa extend` gives it more")
    return (datetime.now(UTC) + timedelta(minutes=minutes)).isoformat(timespec="seconds")


def pause(paths: Paths, reason: str, minutes: int, *, settle_s: float = 2 * POLL_S) -> None:
    """Returns once nothing is running; the minutes count from then. Raises if it is paused already:
    somebody else has it."""
    already = paused_or_none(paths)
    if already is not None:
        raise RuntimeError(describe(already))
    left = ran_out_or_none(paths)
    if left is not None:
        raise RuntimeError(f"{describe_ran_out(left)}. No run has put the release's firmware back on the board since. "
                           "Flash it (`labrador-cli update-firmware --force`), `qa resume`, and pause again.")
    since = now_iso()
    write_json(paths.paused, {"reason": reason, "since": since, "until": _until(minutes)})
    log("paused; nothing new starts until `qa resume`")
    # A run the dispatcher decided on just before may not hold its lock yet, but is in the queue's
    # record by the dispatcher's next step.
    time.sleep(settle_s)
    said = 0.0
    while True:
        queue = json.loads(paths.queue_state.read_text()) if paths.queue_state.exists() else {"items": []}
        waiting = (any(i["status"] == "running" for i in queue["items"]) or locks.is_held(paths.run_lock)
                   or locks.is_held(paths.hold))
        if not paths.paused.exists():
            raise RuntimeError("somebody ran `qa resume` while this waited, so the tester isn't yours")
        # Moved on while this waits, so that the wait costs none of the minutes, and a wait that is
        # killed leaves a pause that runs out.
        until = _until(minutes)
        write_json(paths.paused, {"reason": reason, "since": since, "until": until})
        if not waiting:
            break
        if time.monotonic() - said >= 60:
            said = time.monotonic()
            log("waiting for what is running to end (`qa stop` ends it early)")
        time.sleep(settle_s / 2)
    log(f"nothing is running: the tester is yours until {until}. `qa extend <minutes>` gives you longer")


def extend(paths: Paths, minutes: int) -> None:
    """The pause in force now ends `minutes` from now. One that ran out can't be extended: a run may
    be starting."""
    paused = paused_or_none(paths)
    if paused is None:
        left = ran_out_or_none(paths)
        raise RuntimeError("the tester isn't paused" if left is None else
                           f"{describe_ran_out(left)}. `qa resume`, and pause again.")
    until = _until(minutes)
    write_json(paths.paused, paused | {"until": until})
    log(f"the tester is yours until {until}")


def resume(paths: Paths) -> None:
    if not paths.paused.exists():
        raise RuntimeError("the tester isn't paused")
    paths.paused.unlink()
    log("resumed; the queue carries on")
