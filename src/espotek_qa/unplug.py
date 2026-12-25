"""Unplugging the board when the app under test asks for it.

The app's replug tests (group replug of --auto-qa) need the board to lose its power while the app
uses it. A relay on the VM host can do that, and only the host switches it (host/qa_vm.py, `unplug`).
The app says what it wants in a file, because a test VM can't reach anything outside itself:

    <out>/unplug/                 made before the app starts, where there is a relay; without it
                                  the app skips the tests
    <out>/unplug/request-<n>.json the app's: {"request": n, "off_ms": .., "on_ms": .., "times": ..}
    <out>/unplug/answer-<n>.txt   ours: "ok" once the board has its power back, or "refused: <why>"

What a build writes there is data from a test VM, so it is checked here and again on the host."""

from __future__ import annotations

import json
from collections.abc import Callable

from .config import log
from .guest import Guest

FIELDS = ("request", "off_ms", "on_ms", "times")


def parse_request(text: str, number: int) -> tuple[int, int, int]:
    """(off_ms, on_ms, times) of request `number`. The host has the limits."""
    request = json.loads(text)
    if not isinstance(request, dict) or sorted(request) != sorted(FIELDS) \
            or any(type(request[k]) is not int for k in FIELDS):
        raise ValueError(f"an unplug request has the whole numbers {', '.join(FIELDS)}, not {text[:200]!r}")
    if request["request"] != number:
        raise ValueError(f"unplug request {number} calls itself {request['request']}")
    return request["off_ms"], request["on_ms"], request["times"]


def one_line(text: str) -> str:
    """Safe in every guest's shell, and one line, which is how the app reads an answer."""
    return "".join(c if c.isascii() and (c.isalnum() or c in " .,:;()/=_-") else " " for c in text)[:300]


class Unplugger:
    def __init__(self, guest: Guest, platform, unplug: Callable[[int, int, int], None]):
        self.guest, self.platform, self.unplug = guest, platform, unplug
        self.served = 0

    def path(self, *parts: str) -> str:
        return self.platform.abs_path("out", "unplug", *parts)

    def offer(self) -> None:
        """Tell the app, before it starts, that its requests will be answered."""
        self.guest.run(self.platform.mkdir_cmd(self.path()), timeout=self.platform.command_timeout_s)

    def serve(self) -> None:
        """Carry out the app's next request, if it has made one."""
        number = self.served + 1
        text = self.platform.last_line(self.guest, self.path(f"request-{number}.json"))
        if not text:
            return
        self.served = number
        try:
            off_ms, on_ms, times = parse_request(text, number)
            log(f"{self.guest.name}: unplugging the board {times} x {off_ms} ms, {on_ms} ms apart")
            self.unplug(off_ms, on_ms, times)
            answer = "ok"
        except (ValueError, RuntimeError) as e:  # the test that asked fails with this
            answer = one_line(f"refused: {e}")
            log(f"{self.guest.name}: unplug request {number} {answer}")
        self.guest.run(self.platform.write_line_cmd(self.path(f"answer-{number}.txt"), answer),
                       timeout=self.platform.command_timeout_s)
