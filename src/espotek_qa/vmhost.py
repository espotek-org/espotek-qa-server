"""The test VMs, which run on the KVM host beside this machine (the controller, a VM itself).

The controller doesn't run QEMU. It asks the host over ssh, with a key whose one forced command
is host/qa_vm.py: start, stop or screenshot a VM from a fixed list, or build its golden image.
The hardware each VM has (memory, disk, USB controller, the board) is in that script's table.
Every session boots a throwaway overlay on the golden disk, so a run never changes the image.
"""

from __future__ import annotations

import hashlib
import json
import re
import struct
import subprocess
import time
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from .config import PATHS, Config, log
from .guest import Guest
from .locks import flock


def _ssh(cfg: Config, *request: str, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
         timeout: float = 300) -> bytes:
    """One request to the host's qa_vm.py. Returns what it printed; raises with what it said."""
    r = subprocess.run(
        ["ssh", "-i", str(PATHS.host_key), "-o", "BatchMode=yes", "-o", "LogLevel=ERROR",
         "-o", f"UserKnownHostsFile={PATHS.host_known_hosts}", "-o", "StrictHostKeyChecking=yes",
         "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=15", cfg.host_ssh, " ".join(request)],
        stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=timeout)
    if r.returncode != 0:
        raise RuntimeError(f"the VM host refused or failed `{' '.join(request)}` (exit {r.returncode}): "
                           f"{r.stderr.decode(errors='replace').strip()[-1000:]}")
    return r.stdout


def status(cfg: Config) -> dict:
    """{"running": {VM name: its session number}, "golden": {VM name: what its golden image was made from},
    "relay": whether the host can unplug the board}"""
    return json.loads(_ssh(cfg, "status"))


@contextmanager
def one_vm(cfg: Config, *, on_wait: Callable[[], None] | None = None) -> Iterator[None]:
    """Hold the VM lock (one test VM at a time: the host has the memory for one) with none running.
    A VM still running once the lock is held was left by a process that died without stopping it
    (a killed `qa run` leaves its VM up, holding the board), so it is powered off."""
    with flock(PATHS.vm_lock, "VM", on_wait=on_wait):
        for name, session in status(cfg)["running"].items():
            log(f"powering off {name}, left running by a process that died")
            _ssh(cfg, "stop", name, session)
        yield


class Vm:
    def __init__(self, cfg: Config, name: str):
        self.cfg = cfg
        self.name = name
        self.session_or_none: str | None = None  # from the host, once start() or build_start() worked

    def guest(self, *, user: str = "qa", powershell: bool = False) -> Guest:
        """Its sshd, which the host forwards to the same address and port for every VM."""
        return Guest(self.name, self.cfg.guest_host, self.cfg.guest_port, user=user, powershell=powershell)

    def golden_or_none(self) -> dict | None:
        """What the golden image was made from, or None if there is none."""
        golden = status(self.cfg)["golden"]
        return golden[self.name] if self.name in golden else None

    def start(self) -> None:
        log(f"{self.name}: starting")
        self.session_or_none = _ssh(self.cfg, "start", self.name).decode().strip()

    def running(self) -> bool:
        return self.name in status(self.cfg)["running"]

    def stop(self) -> None:
        """Power off at once: the session's disk is thrown away whatever the guest was doing."""
        if self.session_or_none is None:
            raise RuntimeError(f"{self.name} wasn't started here, so it isn't ours to stop")
        log(f"{self.name}: powering off")
        _ssh(self.cfg, "stop", self.name, self.session_or_none)

    def unplug(self, off_ms: int, on_ms: int, times: int) -> None:
        """Cut the board's power. Returns once it has it back; the host sees to that whatever happens here."""
        if self.session_or_none is None:
            raise RuntimeError(f"{self.name} wasn't started here, so the board isn't ours to unplug")
        _ssh(self.cfg, "unplug", self.name, self.session_or_none, str(off_ms), str(on_ms), str(times))

    def wait_exit(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while self.running():
            if time.monotonic() > deadline:
                return False
            time.sleep(3)
        return True

    def screendump(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(png_from_ppm(_ssh(self.cfg, "screendump", self.name)))

    def save_logs(self, d: Path) -> None:
        """The guest's serial console and QEMU's own messages, as serial.log and qemu.log."""
        for which in ("serial", "qemu"):
            (d / f"{which}.log").write_bytes(_ssh(self.cfg, "log", self.name, which))

    # --- building a golden image ---------------------------------------------------------

    def build_new(self) -> None:
        _ssh(self.cfg, "build-new", self.name)

    def build_put(self, filename: str, local: Path) -> None:
        """Send one of the build's input files: source.img (a cloud image to start the disk
        from) or cd0.iso to cd2.iso."""
        log(f"{self.name}: sending {local.name} to the host as {filename} ({local.stat().st_size / 1e6:.0f} MB)")
        with local.open("rb") as f:
            _ssh(self.cfg, "build-put", self.name, filename, stdin=f, timeout=3600)

    def build_drop(self, filename: str) -> None:
        _ssh(self.cfg, "build-drop", self.name, filename)

    def build_disk(self) -> None:
        _ssh(self.cfg, "build-disk", self.name, timeout=1800)

    def build_start(self) -> None:
        log(f"{self.name}: starting the build")
        self.session_or_none = _ssh(self.cfg, "build-start", self.name).decode().strip()

    def build_seal(self, info: dict) -> None:
        """Make the disk just built the golden image; `info` says what it was made from."""
        log(f"{self.name}: sealing the golden image")
        with (PATHS.state / f"{self.name}-golden.json").open("w+") as f:
            json.dump(info, f)
            f.flush()
            f.seek(0)
            _ssh(self.cfg, "build-seal", self.name, stdin=f, timeout=3600)
        log(f"{self.name}: golden image ready")


def png_from_ppm(ppm: bytes) -> bytes:
    """QEMU's screendump (PPM, 8 bits a channel) as a PNG."""
    header = re.match(rb"P6\n(\d+) (\d+)\n255\n", ppm)
    if header is None:
        raise ValueError(f"not a PPM screendump: it starts {ppm[:20]!r}")
    width, height = int(header[1]), int(header[2])
    rgb, stride = memoryview(ppm)[header.end():], width * 3
    if len(rgb) != stride * height:
        raise ValueError(f"a {width}x{height} screendump has {len(rgb)} bytes of pixels, not {stride * height}")

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    rows = b"".join(b"\0" + bytes(rgb[y * stride:(y + 1) * stride]) for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


class DistinctScreens:
    """Every distinct screen of a VM among those take() samples, saved as
    install-<n>-<seconds>s.png, so a screen that is up for seconds (a blue screen before an
    automatic restart, an installer's error) is kept."""

    def __init__(self, vm: Vm, d: Path):
        self.vm = vm
        self.dir = d
        self.count = 0
        self._last = ""

    def take(self, elapsed: float) -> None:
        tmp = self.dir / "screen.tmp.png"
        try:
            self.vm.screendump(tmp)
        except RuntimeError:
            # An installer ends by powering the VM off, which can happen while its screen is read.
            if not self.vm.wait_exit(20):
                raise
            return
        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
        if digest != self._last:
            tmp.rename(self.dir / f"install-{self.count:04d}-{elapsed:05.0f}s.png")
            self.count += 1
            self._last = digest
