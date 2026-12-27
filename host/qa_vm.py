#!/usr/bin/python3 -I
"""The test VMs on the KVM host, and the only way to control them.

Installed by host/setup.sh as /usr/local/lib/espotek-qa/qa_vm.py. It has two callers:

- The QA controller (a VM of its own, which holds the queue, the results site and the secrets)
  over ssh. Its key is limited to a forced command that runs `qa_vm.py ctl "$SSH_ORIGINAL_COMMAND"`
  as root through sudo, so what the controller can do on the host is the list of verbs in CTL
  below, on the VMs named in VMS, and nothing else. No verb takes a path or a QEMU option.
- systemd: `prepare` and `launch` from qa-vm@.service, as the VM's own unprivileged user, and `cut`
  from qa-unplug.service, as root.

Every VM has a directory /var/lib/qa-vms/<name>:

  golden.qcow2, golden-vars.fd, golden.json   root's, read-only to the VM's user
  run/                                        the VM user's: a session's throwaway overlay on the
                                              golden disk, its serial log and its sockets
  build/                                      the VM user's: the disk of a golden image being built
                                              and the CDs it installs from

While it runs, /run/qa-vm-<name> is the VM user's too: memory, for what QEMU's main thread writes.

Starting a VM prints a session number, and stopping it takes that number, so nobody can stop a VM that
somebody else started: whoever was refused a start has no number.

A session therefore can't change the image the next one starts from, even if the build under test
broke out of its VM: QEMU itself can't write the golden files.

Standard library only: the host has no Python environment of ours."""

from __future__ import annotations

import fcntl
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

ROOT = Path("/var/lib/qa-vms")
# The mode ("run" or "build") a VM was last started in, which systemd passes to `launch`.
RUNTIME = Path("/run/qa-vm")
OVMF_CODE = Path("/usr/share/OVMF/OVMF_CODE_4M.fd")
OVMF_VARS = Path("/usr/share/OVMF/OVMF_VARS_4M.fd")
# The guest's sshd, on the host's loopback. One port for every VM, because only one runs at a time.
SSH_PORT = 2240
LOCK = Path("/run/qa-vm.lock")
# Where qa-board.service (labrador_board.py) lends the board to the VM that connects.
BOARD_SOCKET = Path("/run/qa-board/board.sock")
# Made by hand on a host whose relay can cut the board's power (README.md). relay.py switches it.
RELAY_FITTED = Path("/etc/espotek-qa/relay")
UNPLUG_UNIT = "qa-unplug.service"
UNPLUG_LIMITS = {"off_ms": (50, 10_000), "on_ms": (0, 10_000), "times": (1, 10)}
UNPLUG_TOTAL_MS = 30_000
USB_DEVICES = Path("/sys/bus/usb/devices")
BOARD_APP, BOARD_DFU = ("03eb", "ba94"), ("03eb", "2fe4")
BOARD_BACK_S = 5.0  # it enumerates within a second or so of getting its power
TURN_NS = 200_000  # the kernel's own is 2.8 ms on this host
QMP_UP_S = 15
SCREEN_SLICE = 128 << 10  # bytes of the screen read from QEMU at a time
BUILD_FILES = ("source.img", "cd0.iso", "cd1.iso", "cd2.iso")

# What Windows expects of a hypervisor it runs well under (Hyper-V's enlightenments): without
# them it falls back to emulated timers and spins on locks a descheduled vCPU holds.
HYPERV = ("hv_relaxed,hv_vapic,hv_spinlocks=0x1fff,hv_vpindex,hv_runtime,hv_synic,hv_stimer,hv_time,"
          "hv_frequencies,hv_tlbflush,hv_ipi,hv_reset")


@dataclass(frozen=True)
class Vm:
    family: str  # "linux", "windows" or "macos"
    memory_mb: int
    cpus: int
    disk_gb: int
    disk: str  # "virtio", "nvme" or "ide" (on the SATA controller)
    nic: str
    usb: str = "xhci"  # or "uhci": Windows 7 has no driver for xHCI
    firmware: str = "efi"  # or "bios", for 32-bit guests: Ubuntu packages no 32-bit UEFI firmware
    # A 32-bit guest gets a 32-bit CPU: SeaBIOS puts a 64-bit one's PCI devices above 4 GB, where a
    # 32-bit Linux can't read their registers and finds no disk (FINDINGS.md, 2026-12-23).
    long_mode: bool = True


VMS = {
    "linux": Vm("linux", 4096, 4, 40, "virtio", "virtio-net-pci"),
    "linux-i386": Vm("linux", 4096, 4, 40, "virtio", "virtio-net-pci", firmware="bios", long_mode=False),
    "windows10": Vm("windows", 4096, 4, 80, "nvme", "e1000e"),
    "windows10-x86": Vm("windows", 4096, 4, 80, "ide", "e1000e", firmware="bios", long_mode=False),
    "windows11": Vm("windows", 4096, 4, 80, "nvme", "e1000e"),
    "windows7": Vm("windows", 4096, 4, 80, "ide", "e1000", usb="uhci", firmware="bios"),
    "windows7-x86": Vm("windows", 4096, 4, 80, "ide", "e1000", usb="uhci", firmware="bios", long_mode=False),
    # Built by hand from OSX-KVM, not by `qa vm build` (README.md). Beside its golden disk it also has
    # OSX-KVM's firmware (code.fd), opencore.qcow2 and osk (the SMC key string, which isn't ours to
    # publish).
    "macos": Vm("macos", 8192, 4, 128, "ide", "virtio-net-pci"),
}


class Refused(Exception):
    """A request this script doesn't carry out: said on stderr, exit 2."""


def unit(name: str) -> str:
    return f"qa-vm@{name}.service"


def user(name: str) -> str:
    return f"qavm-{name}"


def vm_dir(name: str) -> Path:
    return ROOT / name


# --- as the VM's user, from qa-vm@.service --------------------------------------------------

def prepare(name: str, mode: str) -> None:
    """A session's disk and firmware variables, fresh from the golden ones."""
    if mode == "build":
        return
    run = vm_dir(name) / "run"
    for f in run.iterdir():
        f.unlink()
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2",
                    "-b", str(vm_dir(name) / "golden.qcow2"), str(run / "disk.qcow2")], check=True)
    shutil.copyfile(vm_dir(name) / "golden-vars.fd", run / "vars.fd")


def cpu_args(vm: Vm) -> list[str]:
    # vmx=off: no guest needs to run VMs of its own.
    host = "host,vmx=off" if vm.long_mode else "host,vmx=off,lm=off"
    if vm.family == "windows":
        return ["-cpu", f"{host},{HYPERV}", "-smp", f"{vm.cpus},sockets=1,cores={vm.cpus // 2},threads=2"]
    if vm.family == "macos":
        return ["-cpu", "Skylake-Client,-hle,-rtm,kvm=on,vendor=GenuineIntel,+invtsc,vmware-cpuid-freq=on,"
                        "+ssse3,+sse4.2,+popcnt,+avx,+aes,+xsave,+xsaveopt,vmx=off,check",
                "-smp", f"{vm.cpus},sockets=1,cores={vm.cpus // 2},threads=2"]
    return ["-cpu", host, "-smp", str(vm.cpus)]


def argv(name: str, mode: str) -> list[str]:
    """QEMU's command line, in the VM's run/ or build/ directory."""
    vm = VMS[name]
    here = vm_dir(name) / mode
    firmware = vm_dir(name) / "code.fd" if vm.family == "macos" else OVMF_CODE
    args = [
        "qemu-system-x86_64", "-name", f"qa-{name}", "-no-user-config", "-nodefaults",
        "-machine", "q35,accel=kvm,vmport=off", *cpu_args(vm), "-m", str(vm.memory_mb),
        # What QEMU has touched stays in memory. Beside builds the host swapped it out, and the main
        # thread waited up to 98 ms for it to come back; past 32 ms a Windows guest loses 2 s of stream.
        "-overcommit", "mem-lock=on-fault",
        "-sandbox", "on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
        *([] if vm.firmware == "bios" else
          ["-drive", f"if=pflash,format=raw,readonly=on,file={firmware}",
           "-drive", f"if=pflash,format=raw,file={here / 'vars.fd'}"]),
        "-netdev", f"user,id=net0,ipv6=off,hostfwd=tcp:127.0.0.1:{SSH_PORT}-:22",
        "-device", f"{vm.nic},netdev=net0,mac=52:54:00:51:41:01",
        # The app's GUI tests need a 1920x1080 screen (at 1280x800 its windows don't fit).
        "-device", "VGA,id=vga,vgamem_mb=64,edid=on,xres=1920,yres=1080",
        "-display", "none", "-vnc", f"unix:{here / 'vnc.sock'}",
        "-qmp", f"unix:{here / 'qmp.sock'},server=on,wait=off",
        "-serial", f"file:{here / 'serial.log'}",
        "-rtc", "base=utc,driftfix=slew" if vm.family == "windows" else "base=utc",
        # Eight ports of each speed, so that nothing lands behind QEMU's emulated hub.
        "-device", {"xhci": "qemu-xhci,id=usb,p2=8,p3=8", "uhci": "piix3-usb-uhci,id=usb"}[vm.usb],
        "-device", "usb-kbd,bus=usb.0", "-device", "usb-tablet,bus=usb.0",
        "-device", "ich9-ahci,id=sata",
        "-drive", f"file={here / 'disk.qcow2'},if=none,id=disk0,format=qcow2,discard=unmap,detect-zeroes=unmap,cache=writeback",
    ]
    if vm.family == "macos":
        osk = (vm_dir(name) / "osk").read_text().strip()
        args += ["-device", f"isa-applesmc,osk={osk}", "-smbios", "type=2",
                 "-drive", f"file={vm_dir(name) / 'opencore.qcow2'},if=none,id=opencore,format=qcow2,snapshot=on",
                 "-device", "ide-hd,bus=sata.2,drive=opencore"]
    # The disk boots first and the CDs after it: an empty disk falls through to the install CD, and
    # once Setup has written its boot files the disk wins.
    # The NVMe disk takes 15 requests at a time on each of two queues (the firmware needs two), not 2047 on
    # 64: QEMU's main thread compares every queued write with every other, and a burst of them held the
    # USB clock up for 40 ms, which costs a Windows guest 2 s of stream (FINDINGS.md, 2026-12-27).
    args += ["-device", {"virtio": "virtio-blk-pci,drive=disk0,bootindex=1",
                         "nvme": "nvme,drive=disk0,serial=qa0,bootindex=1,max_ioqpairs=2,mqes=15",
                         "ide": "ide-hd,bus=sata.4,drive=disk0" + ("" if vm.family == "macos" else ",bootindex=1"),
                         }[vm.disk]]
    if mode == "build":
        for i, cd in enumerate(sorted(here.glob("cd?.iso"))):
            args += ["-drive", f"file={cd},if=none,id=cd{i},media=cdrom,readonly=on,format=raw",
                     "-device", f"ide-cd,drive=cd{i},bus=sata.{i},bootindex={i + 2}"]
    else:
        args += ["-chardev", f"socket,id=board,path={BOARD_SOCKET},reconnect-ms=1000",
                 "-device", "usb-redir,chardev=board,bus=usb.0"]
    return args


# --- as root, for the controller ------------------------------------------------------------

def systemctl(*args: str) -> str:
    return subprocess.run(["systemctl", *args], check=True, capture_output=True, text=True).stdout


def running() -> list[str]:
    """The VMs whose unit is up or on its way up or down, every one of which has QEMU's memory."""
    return [n for n in VMS if systemctl("show", "-P", "ActiveState", unit(n)).strip()
            not in ("inactive", "failed")]


def as_vm_user(name: str, *args: str) -> None:
    """qemu-img on a disk a guest has written, as the VM's user rather than root."""
    subprocess.run(["setpriv", f"--reuid={user(name)}", "--regid=qavm", "--clear-groups", "--no-new-privs", *args],
                   check=True)


def give(name: str, path: Path) -> None:
    pw = pwd.getpwnam(user(name))
    os.chown(path, pw.pw_uid, pw.pw_gid)


def idle(name: str) -> None:
    if name in running():
        raise Refused(f"{name} is running")


def start(name: str, mode: str) -> str:
    """Boot the VM; returns the session number that ctl_stop asks for."""
    up = running()
    if up:
        raise Refused(f"{', '.join(up)} is running, and there is memory for one test VM at a time")
    here = vm_dir(name)
    needed = here / ("golden.qcow2" if mode == "run" else "build/disk.qcow2")
    if not needed.exists():
        raise Refused(f"{name} has no {needed.relative_to(here)}")
    RUNTIME.mkdir(exist_ok=True)
    session = secrets.token_hex(8)
    (RUNTIME / f"{name}.env").write_text(f"MODE={mode}\nSESSION={session}\n")
    systemctl("start", unit(name))
    short_turns(vm_dir(name) / mode / "qmp.sock")
    return session


def short_turns(qmp_socket: Path) -> None:
    """Give the guest's CPUs short turns on the host's: they get theirs sooner, and no more time in all.
    Beside builds they waited over 4 ms for one 2,000 times a minute, and a third as often like this."""
    deadline = time.monotonic() + QMP_UP_S
    while True:
        try:
            qmp = Qmp(qmp_socket)
            break
        except (FileNotFoundError, ConnectionRefusedError):  # QEMU hasn't opened it yet
            if time.monotonic() > deadline:
                raise
            time.sleep(0.05)
    for cpu in qmp.execute("query-cpus-fast"):
        subprocess.run(["chrt", "--other", "--sched-runtime", str(TURN_NS), "--pid", "0", str(cpu["thread-id"])], check=True)


def started_with(name: str) -> dict[str, str]:
    """MODE and SESSION, as the VM was last started."""
    f = RUNTIME / f"{name}.env"
    if not f.exists():
        raise Refused(f"{name} hasn't been started since the host booted")
    return dict(line.split("=", 1) for line in f.read_text().splitlines())


def scratch(name: str) -> Path:
    """In memory: QEMU's main thread runs the guest's USB clock, and waited up to 78 ms for the SSD when
    it wrote here beside other work. A Windows guest loses 2 s of its streams past 32 ms (FINDINGS.md,
    2026-12-25). systemd makes it with the VM's unit and removes it with it."""
    return Path(f"/run/qa-vm-{name}")


def mode_of(name: str) -> str:
    return started_with(name)["MODE"]


def ctl_status() -> None:
    print(json.dumps({"running": {n: started_with(n)["SESSION"] for n in running()},
                      "golden": {n: json.loads((vm_dir(n) / "golden.json").read_text())
                                 for n in VMS if (vm_dir(n) / "golden.json").exists()},
                      "relay": RELAY_FITTED.exists()}))


def ctl_start(name: str) -> None:
    print(start(name, "run"))


def ctl_stop(name: str, session: str) -> None:
    """Power off at once: a session's disk is thrown away whatever the guest was doing."""
    if started_with(name)["SESSION"] != session:
        raise Refused(f"{name} is running for somebody else (session {session!r} isn't the one that started it)")
    systemctl("stop", unit(name))


# --- the board's power -----------------------------------------------------------------------

def board_devnum_or_none() -> int | None:
    """The number the kernel gave the board when it last enumerated, new each time; None while it isn't on
    the bus. Refuses while the board is in its bootloader: without power then, it is left with no firmware."""
    found = []
    for d in USB_DEVICES.iterdir():
        try:
            ids = ((d / "idVendor").read_text().strip(), (d / "idProduct").read_text().strip())
            devnum = int((d / "devnum").read_text())
        except OSError:  # an interface, or a device that has just left
            continue
        if ids == BOARD_DFU:
            raise Refused("the board is in its bootloader, so its firmware may be being written")
        if ids == BOARD_APP:
            found.append(devnum)
    if len(found) > 1:
        raise Refused(f"there are {len(found)} boards, and the relay is on one of them")
    return found[0] if found else None


def ctl_unplug(name: str, session: str, off_ms: str, on_ms: str, times: str) -> None:
    """Cut the board's power `times` times, for off_ms each, with on_ms after each but the last."""
    if started_with(name)["SESSION"] != session or name not in running():
        raise Refused(f"{name} isn't running for you (session {session!r})")
    values = dict(zip(UNPLUG_LIMITS, (off_ms, on_ms, times)))
    for what, (low, high) in UNPLUG_LIMITS.items():
        if not values[what].isdecimal() or not low <= int(values[what]) <= high:
            raise Refused(f"{what} is a whole number from {low} to {high}, not {values[what]!r}")
    if (int(off_ms) + int(on_ms)) * int(times) > UNPLUG_TOTAL_MS:
        raise Refused(f"that is over {UNPLUG_TOTAL_MS // 1000} s in all")
    if not RELAY_FITTED.exists():
        raise Refused("this host has no relay")
    if board_devnum_or_none() is None:
        raise Refused("the board isn't on the bus")
    (RUNTIME / "unplug.env").write_text("".join(f"{k.upper()}={v}\n" for k, v in values.items()))
    # In a unit of its own, because systemd gives the board its power back whatever becomes of the
    # script that took it: the relay stays as it was last switched.
    r = subprocess.run(["systemctl", "start", UNPLUG_UNIT], capture_output=True, text=True)
    if r.returncode != 0:
        said = subprocess.run(["journalctl", "-u", UNPLUG_UNIT, "-n", "5", "-o", "cat", "--no-pager"],
                              check=True, capture_output=True, text=True).stdout
        raise Refused(f"the unplug failed: {said.strip()}")


def cut(off_ms: int, on_ms: int, times: int) -> None:
    """As root, from qa-unplug.service, whose ExecStopPost switches the relay off again after this."""
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I leaves the script's directory out
    from relay import switch

    before = board_devnum_or_none()
    for i in range(times):
        board_devnum_or_none()  # refuses if a flash has begun meanwhile
        switch(True)
        try:
            time.sleep(off_ms / 1000)
        finally:
            switch(False)
        if i < times - 1:
            time.sleep(on_ms / 1000)
    deadline = time.monotonic() + BOARD_BACK_S
    while (now := board_devnum_or_none()) is None or now == before:
        if time.monotonic() > deadline:
            raise RuntimeError("the board didn't come back on the bus" if now is None else
                               "the relay was switched, but the board never left the bus")
        time.sleep(0.02)
    print(f"cut the board's power {times} x {off_ms} ms; it was device {before} and is {now}")


class Qmp:
    def __init__(self, path: Path):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(30)
        self.sock.connect(str(path))
        self.file = self.sock.makefile("rwb")
        self.reply()  # the greeting
        self.execute("qmp_capabilities")

    def reply(self) -> dict:
        while True:
            line = self.file.readline()
            if not line:
                raise ConnectionError("QEMU closed its QMP socket")
            message = json.loads(line)
            if "event" not in message:
                return message

    def execute(self, command: str, **arguments: object) -> object:
        self.file.write(json.dumps({"execute": command, "arguments": arguments}).encode() + b"\n")
        self.file.flush()
        reply = self.reply()
        if "error" in reply:
            raise RuntimeError(f"QMP {command}: {reply['error']}")
        return reply["return"]


def send_file(path: Path) -> None:
    # The VM's user owns the directory, so the path could be a link to anything root can read.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        shutil.copyfileobj(f, sys.stdout.buffer)


def vga_registers(qmp: Qmp, mmio: int) -> list[int]:
    """The VGA device's Bochs display registers: id, width, height, bits a pixel, enable, bank,
    virtual width, virtual height, x offset, y offset."""
    text = qmp.execute("human-monitor-command", **{"command-line": f"xp /10hx {mmio + 0x500:#x}"})
    return [int(word, 16) for line in str(text).splitlines() for word in line.split(":")[1].split()]


def ctl_screendump(name: str) -> None:
    """The VM's display on stdout, as a raw PPM image.

    QEMU's main thread also runs the guest's emulated USB clock, which skips ahead when it is more
    than 4 ms late and takes the board's streams out of step with each other. Its own screendump
    holds that thread for 11 ms, or 2 s as a PNG (FINDINGS.md, 2026-12-21). So the frame is read
    from the VGA device's memory in slices of a fraction of a millisecond. The text modes before a
    guest's firmware or driver sets a graphics mode have no such frame, and QEMU draws those."""
    here = vm_dir(name) / mode_of(name)
    dump = scratch(name) / "screen.dump"
    qmp = Qmp(here / "qmp.sock")
    vga = next(d for bus in qmp.execute("query-pci") for d in bus["devices"] if d["qdev_id"] == "vga")
    bars = {r["bar"]: r["address"] for r in vga["regions"]}
    _, width, height, bpp, enabled, _, virtual_width, _, x, y = vga_registers(qmp, bars[2])
    if not (enabled & 1 and bpp == 32):
        qmp.execute("screendump", filename=str(dump), format="ppm")
        send_file(dump)
        return
    stride = virtual_width * 4
    start, size = bars[0] + y * stride + x * 4, stride * height
    frame = bytearray()
    while len(frame) < size:
        n = min(SCREEN_SLICE, size - len(frame))
        qmp.execute("pmemsave", val=start + len(frame), size=n, filename=str(dump))
        with os.fdopen(os.open(dump, os.O_RDONLY | os.O_NOFOLLOW), "rb") as f:
            piece = f.read(n)
        if len(piece) != n:
            raise RuntimeError(f"QEMU saved {len(piece)} bytes of {n}")
        frame += piece
        time.sleep(0.001)  # lets the guest's devices run between two slices
    pixels = b"".join(frame[row * stride:row * stride + width * 4] for row in range(height))
    rgb = bytearray(width * height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = pixels[2::4], pixels[1::4], pixels[0::4]
    sys.stdout.buffer.write(b"P6\n%d %d\n255\n" % (width, height) + rgb)


def ctl_log(name: str, which: str) -> None:
    if which not in ("serial", "qemu"):
        raise Refused(f"no log called {which!r}")
    here = vm_dir(name) / mode_of(name)
    if which == "serial":
        send_file(here / "serial.log")
    else:
        sys.stdout.write(subprocess.run(["journalctl", "-u", unit(name), "-n", "200", "-o", "short-iso", "--no-pager"],
                                        check=True, capture_output=True, text=True).stdout)


def ctl_build_new(name: str) -> None:
    """An empty build directory; what an earlier build left is deleted. The golden image stays
    until build-seal replaces it."""
    idle(name)
    build = vm_dir(name) / "build"
    shutil.rmtree(build)
    build.mkdir(mode=0o700)
    give(name, build)
    shutil.copyfile(OVMF_VARS, build / "vars.fd")
    give(name, build / "vars.fd")


def ctl_build_put(name: str, filename: str) -> None:
    """Store stdin as one of the build's input files."""
    idle(name)
    if filename not in BUILD_FILES:
        raise Refused(f"a build has no file {filename!r}, only {', '.join(BUILD_FILES)}")
    path = vm_dir(name) / "build" / filename
    path.unlink(missing_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb") as f:
        shutil.copyfileobj(sys.stdin.buffer, f, 1 << 20)
    give(name, path)


def ctl_build_disk(name: str) -> None:
    """The build's disk: source.img (a qcow2 cloud image) grown to size, or empty without one."""
    idle(name)
    build = vm_dir(name) / "build"
    disk, source, size = build / "disk.qcow2", build / "source.img", f"{VMS[name].disk_gb}G"
    if disk.exists():
        raise Refused(f"{name}'s build already has a disk")
    if source.exists():
        as_vm_user(name, "qemu-img", "convert", "-f", "qcow2", "-O", "qcow2", str(source), str(disk))
        as_vm_user(name, "qemu-img", "resize", "-q", str(disk), size)
        source.unlink()
    else:
        as_vm_user(name, "qemu-img", "create", "-q", "-f", "qcow2", str(disk), size)


def ctl_build_drop_cd(name: str, filename: str) -> None:
    idle(name)
    if filename not in BUILD_FILES:
        raise Refused(f"a build has no file {filename!r}")
    (vm_dir(name) / "build" / filename).unlink()


def ctl_build_start(name: str) -> None:
    print(start(name, "build"))


def ctl_build_seal(name: str) -> None:
    """Make the build's disk the golden image, described by the JSON on stdin."""
    idle(name)
    info = json.loads(sys.stdin.read(65536))
    here = vm_dir(name)
    build = here / "build"
    # Converting drops the clusters the guest has trimmed and checks the whole disk is readable.
    as_vm_user(name, "qemu-img", "convert", "-O", "qcow2", "-f", "qcow2",
               str(build / "disk.qcow2"), str(build / "sealed.qcow2"))
    gid = pwd.getpwnam(user(name)).pw_gid
    for src, dest in ((build / "sealed.qcow2", here / "golden.qcow2"), (build / "vars.fd", here / "golden-vars.fd")):
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
        os.fchown(fd, 0, gid)
        os.fchmod(fd, 0o440)
        os.close(fd)
        src.rename(dest)
    tmp = here / "golden.json.tmp"
    tmp.write_text(json.dumps(info, indent=2) + "\n")
    tmp.rename(here / "golden.json")
    ctl_build_new(name)


# verb: (function, how many arguments; the first is always a VM)
CTL = {
    "status": (ctl_status, 0),
    "start": (ctl_start, 1),
    "stop": (ctl_stop, 2),
    "unplug": (ctl_unplug, 5),
    "screendump": (ctl_screendump, 1),
    "log": (ctl_log, 2),
    "build-new": (ctl_build_new, 1),
    "build-put": (ctl_build_put, 2),
    "build-disk": (ctl_build_disk, 1),
    "build-drop": (ctl_build_drop_cd, 2),
    "build-start": (ctl_build_start, 1),
    "build-seal": (ctl_build_seal, 1),
}
# These change which VMs run, what they start from or the board, so one at a time. The others only read.
EXCLUSIVE = {"start", "stop", "unplug", "build-new", "build-put", "build-disk", "build-drop", "build-start", "build-seal"}


def ctl(request: str) -> None:
    if not re.fullmatch(r"[a-z0-9. -]{1,100}", request):
        raise Refused("requests are lower-case words separated by spaces")
    verb, *args = request.split()
    if verb not in CTL:
        raise Refused(f"unknown request {verb!r}; known: {', '.join(CTL)}")
    function, count = CTL[verb]
    if len(args) != count:
        raise Refused(f"{verb} takes {count} arguments")
    if args and args[0] not in VMS:
        raise Refused(f"unknown VM {args[0]!r}; known: {', '.join(VMS)}")
    if verb not in EXCLUSIVE:
        function(*args)
        return
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        function(*args)


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "ctl":
        try:
            ctl(sys.argv[2])
        except Refused as e:
            print(f"qa-vm: refused: {e}", file=sys.stderr)
            sys.exit(2)
    elif len(sys.argv) == 4 and sys.argv[1] in ("prepare", "launch") and sys.argv[2] in VMS \
            and sys.argv[3] in ("run", "build"):
        name, mode = sys.argv[2:]
        if sys.argv[1] == "prepare":
            prepare(name, mode)
        else:
            args = argv(name, mode)
            os.execvp(args[0], args)
    elif len(sys.argv) == 5 and sys.argv[1] == "cut":
        cut(*map(int, sys.argv[2:]))
    else:
        sys.exit("usage: qa_vm.py ctl '<request>' | prepare <vm> <mode> | launch <vm> <mode> | "
                 "cut <off ms> <on ms> <times>")


if __name__ == "__main__":
    main()
