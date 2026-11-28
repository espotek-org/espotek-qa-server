"""VMware Fusion: one VM per platform, reset to its snapshot "golden" before and
after every session, so a run never changes the golden image.

Fusion's vmrun has no clone command (that is Workstation's), so a session
reverts the platform's own VM instead of booting a throwaway copy. The guest's
address comes from the NAT network's DHCP leases (the VM has a fixed MAC), and
host-side screenshots come from Fusion's VNC server on 127.0.0.1, so neither
needs VMware Tools in the guest.
"""

from __future__ import annotations

import calendar
import hashlib
import re
import socket
import struct
import subprocess
import time
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from . import stop
from .config import PATHS, Config, log
from .locks import flock

FUSION_LIB = Path("/Applications/VMware Fusion.app/Contents/Library")
VMRUN = FUSION_LIB / "vmrun"
VDISKMANAGER = FUSION_LIB / "vmware-vdiskmanager"
LEASES = Path("/var/db/vmware/vmnet-dhcpd-vmnet8.leases")
GOLDEN = "golden"
DISK = "disk.vmdk"


@dataclass(frozen=True)
class VmSpec:
    name: str
    guest_os: str  # Fusion's guestOS id, e.g. "ubuntu-64", "windows11-64"
    nic: str  # "vmxnet3" or "e1000e"
    mac: str  # fixed, from VMware's static range 00:50:56:00:00:00-3f:ff:ff; finds the DHCP lease
    vnc_port: int  # on 127.0.0.1
    # The one USB controller the VM has, so the (full-speed) board attaches to it: "uhci" or "xhci".
    usb_controller: str
    cds: list[Path] = field(default_factory=list)
    usb_passthrough: bool = True
    # "efi" (32- or 64-bit to match guest_os) or "bios": Windows 7 boots from BIOS alone.
    firmware: str = "efi"
    # Where the disk is: "nvme" (nvme0:0), or "ide" (ide0:0) for Windows 7, which has no
    # inbox NVMe driver. CDs are on SATA either way.
    disk_bus: str = "nvme"

    @property
    def disk_device(self) -> str:
        return {"nvme": "nvme0:0", "ide": "ide0:0"}[self.disk_bus]


def vmx_path(spec: VmSpec, vmdir: Path) -> Path:
    return vmdir / f"{spec.name}.vmx"


def write_vmx(cfg: Config, spec: VmSpec, vmdir: Path) -> Path:
    """Write the VM's configuration for `spec`. Fusion adds keys of its own on first boot
    (UUIDs, PCI slots); rewriting an existing .vmx keeps those, replaces every key set here,
    and drops CD and USB entries that `spec` no longer has."""
    if spec.usb_controller not in ("uhci", "xhci"):
        raise ValueError(f"{spec.name}: unknown USB controller {spec.usb_controller!r}")
    if spec.firmware not in ("efi", "bios"):
        raise ValueError(f"{spec.name}: unknown firmware {spec.firmware!r}")
    vmx = vmx_path(spec, vmdir)
    keep: dict[str, str] = {}
    if vmx.exists():
        for line in vmx.read_text().splitlines():
            m = re.fullmatch(r'(\S+) = "(.*)"', line)
            if m is None:
                raise ValueError(f"{vmx}: unexpected line {line!r}")
            if not m.group(1).startswith(("sata0", "usb.autoConnect.")):
                keep[m.group(1)] = m.group(2)
    lines = {
        ".encoding": "UTF-8",
        "config.version": "8",
        "virtualHW.version": "21",
        "displayName": spec.name,
        "guestOS": spec.guest_os,
        # A VM folder that has moved (or a renamed platform) would otherwise make Fusion ask
        # whether it was moved or copied, and nobody answers under `vmrun start ... nogui`.
        "uuid.action": "keep",
        "firmware": spec.firmware,
        "memsize": str(cfg.vm_memory_mb),
        "numvcpus": str(cfg.vm_cpus),
        # The IDE controller is part of the virtual chipset; NVMe's has to be added.
        **({"nvme0.present": "TRUE"} if spec.disk_bus == "nvme" else {}),
        f"{spec.disk_device}.present": "TRUE",
        "ethernet0.present": "TRUE",
        "ethernet0.connectionType": "nat",
        "ethernet0.virtualDev": spec.nic,
        "ethernet0.addressType": "static",
        "ethernet0.address": spec.mac,
        # Without PCIe root ports Fusion finds no slot for the NIC ("No PCIe slot available").
        "pciBridge0.present": "TRUE",
        **{k: v for n in range(4, 8) for k, v in (
            (f"pciBridge{n}.present", "TRUE"),
            (f"pciBridge{n}.virtualDev", "pcieRootPort"),
            (f"pciBridge{n}.functions", "8"),
        )},
        # One USB controller, so the full-speed board can only attach to that one (with UHCI
        # present as well, Fusion puts it there, not on xHCI). No EHCI: the board isn't high speed.
        "usb.present": "TRUE" if spec.usb_controller == "uhci" else "FALSE",
        "ehci.present": "FALSE",
        "usb_xhci.present": "TRUE" if spec.usb_controller == "xhci" else "FALSE",
        "svga.present": "TRUE",
        "mks.enable3d": "TRUE",
        "svga.vramSize": "268435456",
        "serial0.present": "TRUE",
        "serial0.fileType": "file",
        "serial0.fileName": "serial.log",
        "floppy0.present": "FALSE",
        "RemoteDisplay.vnc.enabled": "TRUE",
        "RemoteDisplay.vnc.ip": "127.0.0.1",
        "RemoteDisplay.vnc.port": str(spec.vnc_port),
    }
    if spec.cds:
        lines["sata0.present"] = "TRUE"
        for i, cd in enumerate(spec.cds):
            lines[f"sata0:{i}.present"] = "TRUE"
            lines[f"sata0:{i}.deviceType"] = "cdrom-image"
            lines[f"sata0:{i}.fileName"] = str(cd)
    if spec.usb_passthrough:
        # One entry per identity: the board re-enumerates as the DFU bootloader while
        # firmware is flashed, and Fusion follows it into the guest.
        for i, (vid, pid) in enumerate(cfg.usb_ids):
            lines[f"usb.autoConnect.device{i}"] = f"{vid:#06x}:{pid:#06x}"
    # Once the VM has a snapshot it runs on a child disk (disk-000001.vmdk, ...) that Fusion
    # records here. Pointing it back at the base disk would write into the snapshot itself:
    # a session did that once, and the golden image had to be rebuilt.
    if f"{spec.disk_device}.fileName" not in keep:
        lines[f"{spec.disk_device}.fileName"] = DISK
    keep.update(lines)
    vmx.write_text("".join(f'{k} = "{v}"\n' for k, v in keep.items()))
    return vmx


def _vmrun(vmdir: Path, *args: str, timeout: float = 300) -> str:
    """vmrun with its output in a file: `vmrun start` hands its stdout to the VM process,
    so reading it through a pipe never sees EOF."""
    out = vmdir / "vmrun.out"
    with out.open("w") as f:
        r = subprocess.run([str(VMRUN), "-T", "fusion", *args], stdout=f, stderr=subprocess.STDOUT, timeout=timeout)
    text = out.read_text()
    if r.returncode != 0:
        raise RuntimeError(f"vmrun {' '.join(args)} exited {r.returncode}: {text.strip()[-1000:]}")
    return text


class DistinctScreens:
    """Every distinct screen of a VM among those take() samples, saved as
    install-<n>-<seconds>s.png, so a screen that is up for seconds (a blue screen before an
    automatic restart, an installer's error) is kept."""

    def __init__(self, vm: "Vm", d: Path):
        self.vm = vm
        self.dir = d
        self.count = 0
        self._last = ""

    def take(self, elapsed: float) -> None:
        tmp = self.dir / "screen.tmp.png"
        self.vm.screendump(tmp)
        digest = hashlib.sha256(tmp.read_bytes()).hexdigest()
        if digest != self._last:
            tmp.rename(self.dir / f"install-{self.count:04d}-{elapsed:05.0f}s.png")
            self.count += 1
            self._last = digest


@contextmanager
def one_vm(*, on_wait: Callable[[], None] | None = None) -> Iterator[None]:
    """Hold the VM lock (one VM at a time: there is RAM for one guest) with no VM running.
    A VM still running once the lock is held was left by a process that died without
    stopping it (a killed `qa run` leaves its VM up, holding the board and half the RAM),
    so it is powered off."""
    with flock(PATHS.vm_lock, "VM", on_wait=on_wait):
        out = subprocess.run([str(VMRUN), "list"], capture_output=True, text=True, timeout=60, check=True).stdout
        for vmx in out.splitlines()[1:]:  # after "Total running VMs: N"
            log(f"powering off {vmx}, left running by a process that died")
            _vmrun(Path(vmx).parent, "stop", vmx, "hard")
        yield


def vdiskmanager(*args: str) -> None:
    subprocess.run([str(VDISKMANAGER), *args], check=True)


def _lease_ip(mac: str, since: float) -> str | None:
    """The address the NAT network's DHCP server handed `mac` at or after `since` (epoch
    seconds), or None if it hasn't yet. Lease times are UTC."""
    newest = None
    for m in re.finditer(r"lease ([\d.]+) \{(.*?)\}", LEASES.read_text(), re.S):
        body = m.group(2)
        if f"hardware ethernet {mac.lower()};" not in body.lower():
            continue
        starts = re.search(r"starts \d (\d+/\d+/\d+ \d+:\d+:\d+);", body)
        if starts is None:
            raise ValueError(f"{LEASES}: lease for {mac} has no start time: {body!r}")
        t = calendar.timegm(time.strptime(starts.group(1), "%Y/%m/%d %H:%M:%S"))
        if t >= since:
            newest = m.group(1)
    return newest


class Vm:
    def __init__(self, vmx: Path, spec: VmSpec):
        self.vmx = vmx
        self.vmdir = vmx.parent
        self.spec = spec
        self.started_at = 0.0

    def start(self) -> None:
        log(f"{self.spec.name}: starting")
        # DHCP lease times have one-second resolution; a lease from this boot starts no earlier.
        self.started_at = float(int(time.time()))
        _vmrun(self.vmdir, "start", str(self.vmx), "nogui")

    def running(self) -> bool:
        out = subprocess.run([str(VMRUN), "list"], capture_output=True, text=True, timeout=60, check=True).stdout
        return str(self.vmx) in out.splitlines()

    def ip_or_none(self) -> str | None:
        """The address DHCP last gave the VM during this boot, or None if it hasn't asked yet."""
        return _lease_ip(self.spec.mac, self.started_at)

    def wait_ip(self, timeout: float) -> str:
        t0 = time.monotonic()
        last_report = t0
        while True:
            ip = self.ip_or_none()
            if ip is not None:
                log(f"{self.spec.name}: DHCP gave it {ip} after {time.monotonic() - t0:.0f}s")
                return ip
            if not self.running():
                raise RuntimeError(f"{self.spec.name}: VM stopped before it got an address")
            stop.check()  # a safe point: the session that booted the VM powers it off
            now = time.monotonic()
            if now - t0 > timeout:
                raise TimeoutError(f"{self.spec.name}: no DHCP lease for {self.spec.mac} after {timeout:.0f}s")
            if now - last_report > 60:
                log(f"{self.spec.name}: waiting for its DHCP lease ({now - t0:.0f}s)")
                last_report = now
            time.sleep(2)

    def screendump(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        vnc_capture_png(self.spec.vnc_port, path)

    def stop(self) -> None:
        """Power off at once. Sessions revert to the golden snapshot afterwards, so the
        guest's state is thrown away whatever it was doing."""
        log(f"{self.spec.name}: powering off")
        _vmrun(self.vmdir, "stop", str(self.vmx), "hard")

    def wait_exit(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while self.running():
            if time.monotonic() > deadline:
                return False
            time.sleep(3)
        return True

    def snapshots(self) -> list[str]:
        out = _vmrun(self.vmdir, "listSnapshots", str(self.vmx))
        return [line.strip() for line in out.splitlines()[1:] if line.strip()]

    def snapshot(self, name: str) -> None:
        _vmrun(self.vmdir, "snapshot", str(self.vmx), name)

    def revert(self, name: str) -> None:
        _vmrun(self.vmdir, "revertToSnapshot", str(self.vmx), name)


# --- VNC (RFB 3.8, no authentication, raw encoding) --------------------------------

def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError(f"VNC server closed the connection with {n - len(buf)} bytes outstanding")
        buf += chunk
    return bytes(buf)


def _png(width: int, height: int, rgb: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    stride = width * 3
    rows = b"".join(b"\0" + rgb[y * stride:(y + 1) * stride] for y in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def vnc_capture_png(port: int, dest: Path) -> None:
    """One full frame from Fusion's VNC server (which offers only security type None when no
    password is set), written as a PNG. Each capture is a new connection: Fusion's server
    answers only a connection's first framebuffer request with a whole frame, and with a
    Windows guest it then sends only changed regions, and none at all for a 3D-rendered app
    (FINDINGS.md), so a kept connection can't take screendumps."""
    with socket.create_connection(("127.0.0.1", port), timeout=30) as s:
        version = _recv_exact(s, 12)
        if not version.startswith(b"RFB 003."):
            raise ConnectionError(f"not a VNC server on port {port}: {version!r}")
        s.sendall(b"RFB 003.008\n")
        n = _recv_exact(s, 1)[0]
        if n == 0:
            reason = _recv_exact(s, struct.unpack(">I", _recv_exact(s, 4))[0])
            raise ConnectionError(f"VNC server refused the connection: {reason!r}")
        types = _recv_exact(s, n)
        if 1 not in types:
            raise ConnectionError(f"VNC server wants authentication (security types {list(types)})")
        s.sendall(b"\x01")
        if struct.unpack(">I", _recv_exact(s, 4))[0] != 0:
            raise ConnectionError("VNC security handshake failed")
        s.sendall(b"\x01")  # ClientInit: shared
        width, height = struct.unpack(">HH", _recv_exact(s, 4))
        _recv_exact(s, 16)  # server pixel format; ours is set below
        _recv_exact(s, struct.unpack(">I", _recv_exact(s, 4))[0])  # desktop name
        # SetPixelFormat: 32 bpp, depth 24, little-endian true colour, red at bit 16.
        s.sendall(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
        s.sendall(struct.pack(">BxHi", 2, 1, 0))  # SetEncodings: raw only
        s.sendall(struct.pack(">BBHHHH", 3, 0, 0, 0, width, height))  # full FramebufferUpdateRequest
        frame = bytearray(width * height * 4)
        while True:
            kind = _recv_exact(s, 1)[0]
            if kind == 2:  # Bell
                continue
            if kind == 3:  # ServerCutText
                _recv_exact(s, 3)
                _recv_exact(s, struct.unpack(">I", _recv_exact(s, 4))[0])
                continue
            if kind != 0:
                raise ConnectionError(f"unexpected VNC server message type {kind}")
            _recv_exact(s, 1)
            (rects,) = struct.unpack(">H", _recv_exact(s, 2))
            for _ in range(rects):
                x, y, w, h, encoding = struct.unpack(">HHHHi", _recv_exact(s, 12))
                if encoding != 0:
                    raise ConnectionError(f"VNC server sent encoding {encoding}, not raw")
                data = _recv_exact(s, w * h * 4)
                for row in range(h):
                    start = ((y + row) * width + x) * 4
                    frame[start:start + w * 4] = data[row * w * 4:(row + 1) * w * 4]
            break
    rgb = bytearray(width * height * 3)
    rgb[0::3] = frame[2::4]
    rgb[1::3] = frame[1::4]
    rgb[2::3] = frame[0::4]
    dest.write_bytes(_png(width, height, bytes(rgb)))
