#!/usr/bin/python3 -I
"""Switches the USB relay on the KVM host (marked LCUS_HID_X1, USB ID 5131:2007): `relay.py on` or `relay.py off`.

It is there to cut the Labrador's USB power. Wire the 5 V line through COM and NC, so that the board
has power while the relay is off or the host restarts; `on` then cuts it, and it stays cut until `off`.
Never cut it while the board's firmware is being written, or during a QA run that didn't ask for it.

The relay can't say whether it is on. It sends back the first bytes of whatever it is sent, which
proves that a command arrived, not that the contacts moved.

Standard library only: the host has no Python environment of ours."""

from __future__ import annotations

import os
import select
import sys
from pathlib import Path

HIDRAW = Path("/sys/class/hidraw")
HID_ID = "HID_ID=0003:00005131:00002007"  # bus (USB), vendor, product, as the kernel writes them
CHANNEL = 1
REPORT_SIZE = 64
ECHO_TIMEOUT_S = 1


def find() -> Path:
    relays = [d.name for d in HIDRAW.iterdir() if HID_ID in (d / "device" / "uevent").read_text().splitlines()]
    if len(relays) != 1:
        raise RuntimeError(f"expected one USB relay (5131:2007) in {HIDRAW}, found {len(relays)}")
    return Path("/dev", relays[0])


def send(fd: int, on: bool) -> None:
    command = bytes([0xA0, CHANNEL, on, 0xA0 + CHANNEL + on])  # the last byte is the sum of the others
    # hidraw takes the report's ID first. The relay's reports have none, which is written as 0.
    os.write(fd, b"\0" + command.ljust(REPORT_SIZE, b"\0"))
    if not select.select([fd], [], [], ECHO_TIMEOUT_S)[0]:
        raise RuntimeError(f"the relay didn't answer {command.hex(' ')} within {ECHO_TIMEOUT_S} s")
    echo = os.read(fd, REPORT_SIZE)[:len(command)]
    if echo != command:
        raise RuntimeError(f"the relay answered {command.hex(' ')} with {echo.hex(' ')}")


def switch(on: bool) -> None:
    fd = os.open(find(), os.O_RDWR | os.O_CLOEXEC)
    try:
        send(fd, on)
    finally:
        os.close(fd)


def main() -> None:
    if len(sys.argv) != 2 or sys.argv[1] not in ("on", "off"):
        sys.exit("usage: relay.py on|off")
    try:
        switch(sys.argv[1] == "on")
    except (RuntimeError, OSError) as e:
        sys.exit(f"relay: {e}")
    print(f"relay: received '{sys.argv[1]}'")


if __name__ == "__main__":
    main()
