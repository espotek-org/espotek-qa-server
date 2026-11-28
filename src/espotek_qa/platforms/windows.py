"""Windows guests: Windows 7 SP1, Windows 10 (each 64- and 32-bit) and Windows 11, unactivated,
each from Microsoft's ISO, installed unattended into a golden image of its own. Every
command the host runs in them, and every script in guest/windows, works in Windows 7's
PowerShell 2.0 and without the modules Windows 8 added. GUI work runs inside the
auto-logged-on desktop session through scheduled tasks (see qa-job.ps1),
because programs started from an ssh session have no visible desktop."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

from ..checks import Checks
from ..config import PATHS, Config, log
from ..diskimage import attached
from ..download import download, sha256_file
from ..guest import Guest
from ..fusion import DISK, FUSION_LIB, GOLDEN, DistinctScreens, Vm, VmSpec, vdiskmanager, vmx_path, write_vmx
from ..session import vm_session
from . import Installed, prepare_vm_dir

REPO_ROOT = Path(__file__).resolve().parents[3]
GUEST_FILES = REPO_ROOT / "guest" / "windows"
STAGE = "qa-run"
HOME = r"C:\Users\qa"
APP_DIR = r"C:\Program Files\EspoTek Labrador"
DISK_SIZE = "80GB"
# Both Windows VMs use this MAC and VNC port: only one VM runs at a time (the VM lock), and
# the Windows 11 image was built with them.
MAC = "00:50:56:3a:00:02"
VNC_PORT = 5912
# Every ssh command starts a PowerShell, which a busy Windows guest on two host cores can
# take minutes to answer.
SLOW = 300

# Win32-OpenSSH for the guest's architecture; sha256 from GitHub's release digests.
OPENSSH_RELEASE = "https://github.com/PowerShell/Win32-OpenSSH/releases/download/10.0.0.0p2-Preview/"
OPENSSH_MSI = {
    "x64": ("OpenSSH-Win64-v10.0.0.0.msi", "ddec9c53864280759cf9f74791cefd387100e3946aa849a1c138a4ed1b96b7d9"),
    "x86": ("OpenSSH-Win32-v10.0.0.0.msi", "da3791ec28d1ab480466cf45b9983a747f8f046c86f4ffb99d9f7a6055982c04"),
}
# VMware Tools, for the SVGA 3D display driver and its OpenGL: Windows alone has the Basic
# Display Adapter, with GL 1.1. For 64-bit Windows 10 and 11 it comes from Fusion's own
# bundle (covered by its code signature). Fusion bundles no tools for 32-bit Windows or for
# Windows 7, and VMware Tools 12.5 dropped 32-bit Windows, so those guests use 12.4.5's ISO
# (setup.exe for 32-bit, setup64.exe for 64-bit), put in the cache by hand: its sectors are
# hashed in VMware's .sha file, which VMware's .sig signs, and install-vmtools.ps1 also checks
# its setup's Authenticode signature.
VMWARE_TOOLS_BUNDLED = FUSION_LIB / "isoimages" / "x86_x64"
VMWARE_TOOLS_1245_URL = "https://packages.vmware.com/tools/releases/12.4.5/windows/VMware-tools-windows-12.4.5-23787635.iso"
# A fresh Windows 7 SP1 can't verify SHA-256 signatures, which VMware Tools 12.4.5 and the
# app's driver packages need: the servicing stack update KB4490628 and the SHA-2 update
# KB4474419. VMware Tools' VGAuthService also needs the Universal C Runtime, KB3118401 (which
# replaced KB2999226 in the catalog); without it the service never starts and the whole Tools
# install rolls back (Error 1920). All from the Microsoft Update Catalog, whose file names
# carry their SHA-1.
WINDOWS7_UPDATE_URL = "https://catalog.s.download.windowsupdate.com/"
WINDOWS7_UPDATES = {
    "x64": [("c/msdownload/update/software/secu/2019/03/windows6.1-kb4490628-x64_d3de52d6987f7c8bdc2c015dca69eac96047c76e.msu",
             "8075f6d889bcb27be6f52ed47081675e5bb8a5390f2f5bfe4ec27a2bb70cbf5e"),
            ("c/msdownload/update/software/secu/2019/09/windows6.1-kb4474419-v3-x64_b5614c6cea5cb4e198717789633dca16308ef79c.msu",
             "99312df792b376f02e25607d2eb3355725c47d124d8da253193195515fe90213"),
            ("d/msdownload/update/software/updt/2016/02/windows6.1-kb3118401-x64_99153d75ee4d103a429464cdd9c63ef4e4957140.msu",
             "145623e0b85037b90e1ef5c45aee1aaa4120c4d12a388d94c48cfbb083e914e4")],
    "x86": [("c/msdownload/update/software/secu/2019/03/windows6.1-kb4490628-x86_3cdb3df55b9cd7ef7fcb24fc4e237ea287ad0992.msu",
             "b86849fda570f906012992a033f6342373c00a3b3ec0089780eabb084a9a0182"),
            ("c/msdownload/update/software/secu/2019/09/windows6.1-kb4474419-v3-x86_0f687d50402790f340087c576886501b3223bec6.msu",
             "8cf49fc7ac61e0b217859313a96337b149ab41b3307eb0d9529615142ea34c6c"),
            ("c/msdownload/update/software/updt/2016/02/windows6.1-kb3118401-x86_db0267a39805ae9e98f037a5f6ada5b34fa7bdb2.msu",
             "46af0fb4eb4452b03790887950add4590f0754657760940f6daefdf7eee1003f")],
}
# Windows 7 has no driver for an xHCI controller, and on Fusion's UHCI controller the board's
# stream lost most of its frames (FINDINGS.md). To a Windows 7 guest, Fusion's USB 3 controller
# presents itself as an Intel 8 Series one (PCI\VEN_8086&DEV_8C31), which Intel's own Windows 7
# driver 5.0.4.43 takes (VMware's KB 344598). Intel no longer distributes that driver; this is
# HP's SoftPaq of it (HP publishes its MD5, 056b354d0f85f0d05b30c8c165010f3c), a program with
# a cabinet inside that holds Drivers/Win7/<x64|x86>/iusb3xhc.* and iusb3hub.*.
INTEL_XHCI_URL = "https://ftp.hp.com/pub/softpaq/sp95001-95500/sp95228.exe"
INTEL_XHCI_SHA256 = "83b68ff94a3290d1da52c068684eb797b2b253cbf62d26a2ce474adc9f575378"
INTEL_XHCI_FILES = ("iusb3xhc.inf", "iusb3xhc.sys", "iusb3xhc.cat", "iusb3xhc.man",
                    "iusb3hub.inf", "iusb3hub.sys", "iusb3hub.cat", "IUsb3Hub.man")
VMWARE_GPU = "VMware SVGA 3D"
# The machine field of each exe's PE header, as the guest prints it
PE_MACHINE = {"x64": "8664", "x86": "14c"}


def ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def win_join(*parts: str) -> str:
    return "\\".join(parts)


# --- installation media -----------------------------------------------------------

@dataclass(frozen=True)
class WindowsVersion:
    """A Windows release under test: its platform and target name, VMware's guest OS id for
    it, where its ISO comes from, its architecture ("x64" or "x86") and its family. A 32-bit
    Windows 10 boots the same way as a 64-bit one: Fusion gives it 32-bit UEFI firmware
    (EFI32.ROM) and the x86 ISO carries bootia32.efi and efisys_noprompt.bin.

    Family "win7" is Windows 7 SP1, whose VM is built differently (FINDINGS.md, Windows 7):
    BIOS (32-bit Windows 7 has no UEFI support), an IDE disk (no inbox NVMe driver), e1000 and
    xHCI with Intel's driver (no inbox e1000e or xHCI drivers; the build installs Intel's xHCI
    one), its own answer file, and the SHA-2 updates before VMware Tools. Family "win10" is
    Windows 10 and 11."""
    name: str
    label: str
    guest_os: str
    iso_source: str
    arch: str
    family: str

    @property
    def unattend_arch(self) -> str:
        """processorArchitecture in autounattend.xml."""
        return {"x64": "amd64", "x86": "x86"}[self.arch]


WIN10_ISO_PAGE = "https://www.microsoft.com/software-download/windows10ISO"
# Microsoft no longer offers Windows 7; the owner's copies are Microsoft's retail Home Premium
# SP1 ISOs (Win7_HomePrem_SP1_English_x32.iso / _x64.iso), checked against MSDN's SHA-1s.
WIN7_ISO_SOURCE = "the owner (Microsoft no longer offers Windows 7)"
WINDOWS_7 = WindowsVersion("windows7", "Windows 7", "windows7-64", WIN7_ISO_SOURCE, "x64", "win7")
WINDOWS_7_X86 = WindowsVersion("windows7-x86", "Windows 7 (32-bit)", "windows7", WIN7_ISO_SOURCE, "x86", "win7")
WINDOWS_10 = WindowsVersion("windows10", "Windows 10", "windows9-64", WIN10_ISO_PAGE, "x64", "win10")
WINDOWS_10_X86 = WindowsVersion("windows10-x86", "Windows 10 (32-bit)", "windows9", WIN10_ISO_PAGE, "x86", "win10")
WINDOWS_11 = WindowsVersion("windows11", "Windows 11", "windows11-64",
                            "https://www.microsoft.com/software-download/windows11", "x64", "win10")


def embedded_cabinet(data: bytes, name: str) -> bytes:
    """The one cabinet inside a program's bytes. A cabinet starts "MSCF", four zero bytes and
    its own size; the same bytes can turn up elsewhere in a program by chance, with a size
    that runs past the end of the file, so only a header whose cabinet fits counts."""
    cabinets = []
    at = data.find(b"MSCF\0\0\0\0")
    while at != -1:
        size = int.from_bytes(data[at + 8:at + 12], "little")
        if 12 <= size <= len(data) - at:
            cabinets.append(data[at:at + size])
        at = data.find(b"MSCF\0\0\0\0", at + 4)
    if len(cabinets) != 1:
        raise ValueError(f"{name}: expected one embedded cabinet, found {len(cabinets)}")
    return cabinets[0]


def extract_intel_xhci_driver(softpaq: Path, arch: str, dest: Path) -> None:
    """Unpack the Windows 7 xHCI driver for `arch` ("x64" or "x86") from HP's SoftPaq into
    dest. The SoftPaq is a Windows program with one cabinet embedded in it; the cabinet is cut
    out at its MSCF header (the one whose recorded size fits inside the file) and unpacked
    with macOS's bsdtar, so nothing from it runs on the host."""
    with tempfile.TemporaryDirectory() as tmp:
        cab = Path(tmp) / "softpaq.cab"
        cab.write_bytes(embedded_cabinet(softpaq.read_bytes(), softpaq.name))
        subprocess.run(["/usr/bin/bsdtar", "-xf", str(cab), "-C", tmp], check=True, capture_output=True)
        dest.mkdir(parents=True)
        for name in INTEL_XHCI_FILES:
            shutil.copyfile(Path(tmp) / "Drivers" / "Win7" / arch / name, dest / name)


def iso_help(version: WindowsVersion) -> str:
    return (f"Get the {version.label} {version.arch} ISO (English) from {version.iso_source}, then run "
            f"`qa vm build {version.name} --iso <file>`. Microsoft refuses automated ISO requests.")


def windows_iso_dir(version: WindowsVersion) -> Path:
    return PATHS.cache / f"{version.name}-iso"


def windows_iso(version: WindowsVersion) -> tuple[Path, str]:
    """The one ISO in the Windows ISO directory (Microsoft's file names change, e.g.
    Win10_22H2_English_x64v1.iso or Windows11_Client_x64_en-us_26300_9457.iso), and its
    sha256. It is downloaded by hand from Microsoft's page (HTTPS from Microsoft is the
    integrity check; Microsoft publishes no machine-readable hash), so the hash is recorded."""
    isos = sorted(windows_iso_dir(version).glob("*.iso"))
    if len(isos) != 1:
        raise FileNotFoundError(f"expected exactly one .iso in {windows_iso_dir(version)}, found "
                                f"{[i.name for i in isos]}. {iso_help(version)}")
    log(f"{version.name}: hashing {isos[0].name}")
    return isos[0], sha256_file(isos[0])


def autounattend(version: WindowsVersion, password: str) -> str:
    name = "autounattend-win7.xml" if version.family == "win7" else "autounattend.xml"
    return ((GUEST_FILES / name).read_text()
            .replace("{{ARCH}}", version.unattend_arch).replace("{{PASSWORD}}", password))


SECTOR = 2048


def noprompt_iso(iso: Path, sha: str) -> Path:
    """A clone of the ISO whose UEFI El Torito entry boots efisys_noprompt.bin (also on the
    disc) instead of efisys.bin, so the firmware starts Setup without waiting for "Press any
    key to boot from CD or DVD", a prompt a VM misses whenever its keypresses land early or
    late. Windows ISOs keep their files only in UDF, so instead of re-mastering (which would
    drop UDF) the clone has one 4-byte field changed: the EFI boot entry's load address."""
    dest = PATHS.cache / "windows-noprompt" / f"{sha[:16]}.iso"
    if dest.exists():
        return dest
    with attached(iso) as mnt:
        image = (mnt / "efi" / "microsoft" / "boot" / "efisys_noprompt.bin").read_bytes()
    with iso.open("rb") as f:
        f.seek(17 * SECTOR)
        brvd = f.read(SECTOR)
        if brvd[1:6] != b"CD001" or brvd[7:30].rstrip(b"\0") != b"EL TORITO SPECIFICATION":
            raise ValueError(f"{iso.name}: no El Torito boot record at sector 17")
        catalog_lba = int.from_bytes(brvd[0x47:0x4B], "little")
        f.seek(catalog_lba * SECTOR)
        catalog = f.read(SECTOR)
        # Entries are 32 bytes: validation, default (BIOS), then section headers (0x90/0x91)
        # each followed by their section entries. Find the entry under the EFI (0xEF) header.
        efi_entry = None
        platform = None
        for off in range(64, SECTOR, 32):
            kind = catalog[off]
            if kind in (0x90, 0x91):
                platform = catalog[off + 1]
            elif kind in (0x88, 0x00) and platform == 0xEF and catalog[off + 8:off + 12] != b"\0\0\0\0":
                efi_entry = off
                break
        if efi_entry is None:
            raise ValueError(f"{iso.name}: no UEFI entry in the El Torito catalog at LBA {catalog_lba}")
        current = int.from_bytes(catalog[efi_entry + 8:efi_entry + 12], "little")
        # The no-prompt image sits near the prompting one; scan outwards from there.
        first = image[:SECTOR]
        total = iso.stat().st_size // SECTOR
        found = None
        log(f"windows: looking for efisys_noprompt.bin in {iso.name} (UEFI image now at LBA {current})")
        for lba in list(range(max(0, current - 4096), min(total, current + 65536))) + list(range(0, total)):
            f.seek(lba * SECTOR)
            if f.read(SECTOR) == first:
                f.seek(lba * SECTOR)
                if f.read(len(image)) == image:
                    found = lba
                    break
    if found is None:
        raise ValueError(f"{iso.name}: efisys_noprompt.bin's contents aren't stored contiguously in the image")
    log(f"windows: efisys_noprompt.bin is at LBA {found}; patching a clone of the ISO")
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    subprocess.run(["cp", "-c", str(iso), str(part)], check=True)  # APFS clone: no 9 GB copy
    with part.open("r+b") as f:
        f.seek(catalog_lba * SECTOR + efi_entry + 8)
        f.write(found.to_bytes(4, "little"))
    part.rename(dest)
    return dest


def vmware_tools_iso(version: WindowsVersion) -> Path:
    if version.family == "win10" and version.arch == "x64":
        return VMWARE_TOOLS_BUNDLED / "windows.iso"
    d = PATHS.cache / "vmware-tools-12.4.5"
    isos = sorted(d.glob("*.iso"))
    if len(isos) != 1:
        raise FileNotFoundError(f"{version.name} needs VMware Tools 12.4.5: expected exactly one .iso in {d}, "
                                f"found {[i.name for i in isos]}. Fetch {VMWARE_TOOLS_1245_URL} into {d}.")
    return isos[0]


def vmware_tools(version: WindowsVersion) -> dict:
    """The VMware Tools ISO a build installs from and its sha256 (for base.json)."""
    iso = vmware_tools_iso(version)
    return {"iso": str(iso), "sha256": sha256_file(iso)}


def xhci_devices(guest: Guest) -> str:
    """Windows 7: the xHCI controller and its root hub, one per line, each with the driver
    service it runs on, or its problem code where it has one."""
    r = guest.run("Get-WmiObject Win32_PnPEntity | Where-Object { $_.DeviceID -like 'PCI\\VEN_8086&DEV_8C31*' "
                  "-or $_.DeviceID -like 'IUSB3\\*' } | ForEach-Object { $_.DeviceID + ' ' + "
                  "$(if ($_.ConfigManagerErrorCode -eq 0) { $_.Service } else { 'problem ' + $_.ConfigManagerErrorCode }) }",
                  timeout=SLOW)
    return r.stdout.strip()


def display_adapters(guest: Guest) -> str:
    """The guest's display adapters and their driver versions, one per line."""
    r = guest.run("Get-WmiObject Win32_VideoController | ForEach-Object { $_.Name + ' ' + $_.DriverVersion }",
                  timeout=SLOW)
    return r.stdout.strip()


# --- the platform ----------------------------------------------------------------

class WindowsPlatform:
    command_timeout_s = SLOW
    has_image = True  # a golden VM image built by `qa vm build`
    powershell = True
    boot_timeout_s = 600.0

    def __init__(self, version: WindowsVersion):
        self.version = version
        self.name = version.name

    def stage_dir(self) -> str:
        return STAGE

    def abs_path(self, *parts: str) -> str:
        return win_join(HOME, STAGE, *parts)

    def mkdir_stage_cmd(self) -> str:
        p = ps_quote(self.abs_path())
        return f"if (Test-Path {p}) {{ Remove-Item -Recurse -Force {p} }}; New-Item -ItemType Directory {p} | Out-Null"

    def file_exists_cmd(self, path: str) -> str:
        return f"if (Test-Path -PathType Leaf {ps_quote(path)}) {{ exit 0 }} else {{ exit 1 }}"

    def snapshot_out_cmd(self) -> str:
        # robocopy's exit codes below 8 all mean success (1: files copied, 2: extras removed...).
        # /MIR keeps each file's modification time, so the listing changes when the app's file does.
        # The lines go through [Console]::Out: PowerShell 2.0 (Windows 7) wraps what the pipeline
        # prints at 79 characters when its output is redirected, which cut long paths in two.
        pull = ps_quote(self.abs_path("out-pull"))
        # Errors stop the script (exit 1): a listing that failed must not read as an empty directory.
        return ("$ErrorActionPreference = 'Stop'; "
                f"robocopy {ps_quote(self.abs_path('out'))} {pull} /MIR /XF *.tmp "
                "/NFL /NDL /NJH /NJS /NP /R:3 /W:1 | Out-Null; if ($LASTEXITCODE -ge 8) { exit $LASTEXITCODE }; "
                f"$root = (Get-Item {pull}).FullName; "
                "Get-ChildItem -Recurse $root | Where-Object { -not $_.PSIsContainer } | ForEach-Object { "
                "[Console]::Out.WriteLine(('{0} {1} {2}' -f $_.Length, $_.LastWriteTimeUtc.Ticks, "
                "$_.FullName.Substring($root.Length + 1).Replace('\\', '/'))) }; exit 0")

    def _spec(self, *, cds: list[Path], usb: bool) -> VmSpec:
        # The NIC, disk and USB controller have drivers in Windows itself, so they work before
        # VMware Tools (installed for its display driver) is. Windows 7 has none for e1000e or
        # NVMe, and 32-bit Windows 7 can't boot from UEFI. It has none for xHCI either, but
        # its board must not be on UHCI, so the build installs Intel's (_install_xhci_driver).
        if self.version.family == "win7":
            return VmSpec(name="qa-windows", guest_os=self.version.guest_os, nic="e1000", mac=MAC,
                          vnc_port=VNC_PORT, usb_controller="xhci", cds=cds, usb_passthrough=usb,
                          firmware="bios", disk_bus="ide")
        # 32-bit Windows 10's stornvme.sys crashes on Fusion's NVMe controller as Setup starts
        # (KMODE_EXCEPTION_NOT_HANDLED, then a reboot loop, 2026-11-28), so its disk is IDE.
        return VmSpec(name="qa-windows", guest_os=self.version.guest_os, nic="e1000e", mac=MAC, vnc_port=VNC_PORT,
                      usb_controller="xhci", cds=cds, usb_passthrough=usb,
                      disk_bus="ide" if self.version.arch == "x86" else "nvme")

    def vm(self, cfg: Config) -> Vm:
        """The golden VM, in its run configuration (the board passed through, no CDs)."""
        spec = self._spec(cds=[], usb=True)
        return Vm(vmx_path(spec, PATHS.vm_dir(self.name)), spec)

    def session(self, cfg: Config, logs: Path):
        return vm_session(cfg, self, logs)

    # --- jobs in the desktop session ----------------------------------------------

    def start_job(self, guest: Guest, task: str, argv: list[str], log_path: str, exit_file: str) -> None:
        job_file = r"C:\qa\job-user.json" if task == "QA-User" else r"C:\qa\job-elevated.json"
        job = {"argv": argv, "cwd": self.abs_path(), "log": log_path, "exit_file": exit_file}
        b64 = base64.b64encode(json.dumps(job).encode()).decode()
        guest.run(
            f"Remove-Item -Force -ErrorAction SilentlyContinue {ps_quote(exit_file)}; "
            f"[IO.File]::WriteAllText({ps_quote(job_file)}, "
            f"[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{b64}'))); "
            f"schtasks.exe /run /tn {task} | Out-Null; exit $LASTEXITCODE",
            timeout=SLOW,
        )

    def job_exit_code_or_none(self, guest: Guest, exit_file: str) -> int | None:
        """The job's exit code, or None while it runs (or while the guest is too busy to say:
        every ssh command starts a PowerShell, which can take minutes on a freshly
        installed Windows sharing two host cores; the caller's deadline still applies)."""
        try:
            r = guest.run(f"if (Test-Path {ps_quote(exit_file)}) {{ Get-Content {ps_quote(exit_file)} }}",
                          timeout=SLOW)
        except subprocess.TimeoutExpired:
            log(f"{self.name}: guest too busy to answer a status poll in {SLOW} s; polling again")
            return None
        text = r.stdout.strip()
        return int(text) if text else None

    def run_job(self, guest: Guest, task: str, argv: list[str], log_path: str, *, timeout: float,
                snap=None) -> int:
        exit_file = log_path + ".exit"
        name = PureWindowsPath(argv[0]).name
        log(f"{self.name}: starting {name} through {task}")
        self.start_job(guest, task, argv, log_path, exit_file)
        t0 = time.monotonic()
        last_snap = 0.0
        last_log = t0
        while True:
            code = self.job_exit_code_or_none(guest, exit_file)
            now = time.monotonic()
            if code is not None:
                log(f"{self.name}: {name} through {task} exited {code} after {now - t0:.0f} s")
                return code
            if now - t0 > timeout:
                raise TimeoutError(f"{self.name}: job {argv[0]} still running after {timeout:.0f}s")
            if now - last_log >= 60:
                log(f"{self.name}: {name} through {task} still running, {now - t0:.0f} s of {timeout:.0f} s")
                last_log = now
            if snap is not None and now - last_snap > 20:
                snap(f"waiting for {name}")
                last_snap = now
            time.sleep(5)

    def start_auto_qa(self, guest: Guest, argv: list[str]) -> None:
        # In the desktop session, non-elevated: how a user runs the app.
        self.start_job(guest, "QA-User", argv, self.abs_path("auto-qa.log"), self.abs_path("exit_code"))

    def exit_code_or_none(self, guest: Guest) -> int | None:
        return self.job_exit_code_or_none(guest, self.abs_path("exit_code"))

    def last_line(self, guest: Guest, path: str) -> str:
        p = ps_quote(path)
        try:
            # [Console]::Out, so that PowerShell 2.0 doesn't wrap a long line at 79 characters.
            return guest.run(f"if (Test-Path {p}) {{ [Console]::Out.WriteLine([string](Get-Content {p} | "
                             "Select-Object -Last 1)) }", timeout=SLOW).stdout.strip()
        except subprocess.TimeoutExpired:  # busy guest, as in job_exit_code_or_none
            return ""

    def stop_auto_qa(self, guest: Guest) -> None:
        guest.run("Get-Process labrador -ErrorAction SilentlyContinue | Stop-Process -Force", timeout=SLOW,
                  check=False)

    # --- golden image ----------------------------------------------------------------

    def _config_iso(self, cfg: Config, dest: Path) -> None:
        name, sha = OPENSSH_MSI[self.version.arch]
        msi = download(OPENSSH_RELEASE + name, PATHS.cache / "images" / name, sha256=sha)
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            (t / "autounattend.xml").write_text(autounattend(self.version, cfg.windows_password))
            shutil.copyfile(GUEST_FILES / "qa-firstlogon.ps1", t / "qa-firstlogon.ps1")
            shutil.copyfile(PATHS.ssh_key.with_suffix(".pub"), t / "authorized_keys")
            shutil.copyfile(msi, t / msi.name)
            if dest.exists():
                dest.unlink()
            subprocess.run(["hdiutil", "makehybrid", "-quiet", "-o", str(dest), "-iso", "-joliet",
                            "-default-volume-name", "QACONFIG", str(t)], check=True)

    def build_base(self, cfg: Config, *, force: bool, resume: bool = False) -> None:
        """Install Windows unattended into a new golden VM and provision it. With resume, the
        install is already on the VM's disk (an earlier build stopped after it): boot it and
        carry on from waiting for sshd."""
        iso, iso_sha = windows_iso(self.version)
        tools = vmware_tools(self.version)
        tools_iso = Path(tools["iso"])
        if resume:
            d = PATHS.vm_dir(self.name)
            config_iso = d / "config.iso"
            for f in (d / DISK, config_iso):
                if not f.exists():
                    raise FileNotFoundError(f"--resume needs {f} from an earlier build")
            spec = self._spec(cds=[config_iso, tools_iso], usb=False)
            if vmx_path(spec, d).exists() and GOLDEN in Vm(vmx_path(spec, d), spec).snapshots():
                raise FileExistsError(f"{d} is already a finished golden image; pass --force to rebuild it")
        else:
            d = prepare_vm_dir(self, cfg, force=force)
            # Under BIOS, Setup's "Press any key to boot from CD" waits only when the disk is
            # bootable, and a new disk isn't; under UEFI it always does (noprompt_iso).
            boot_iso = noprompt_iso(iso, iso_sha) if self._spec(cds=[], usb=False).firmware == "efi" else iso
            config_iso = d / "config.iso"
            self._config_iso(cfg, config_iso)
            vdiskmanager("-c", "-s", DISK_SIZE, "-a", "lsilogic", "-t", "0", str(d / DISK))
            spec = self._spec(cds=[boot_iso, config_iso, tools_iso], usb=False)
        workdir = d / "build"
        workdir.mkdir(exist_ok=True)
        vm = Vm(write_vmx(cfg, spec, d), spec)
        vm.start()
        try:
            log(f"{self.name}: VNC on 127.0.0.1:{VNC_PORT} to watch")
            if resume:
                log(f"{self.name}: resuming: booting the installed disk and waiting for sshd")
            else:
                log(f"{self.name}: unattended install running")
            g = self._watch_install(vm, workdir)
            log(f"{self.name}: ssh up; provisioning")
            for f in ("provision.ps1", "qa-job.ps1", "install-vmtools.ps1"):
                g.put(GUEST_FILES / f, f"/C:/qa/{f}")
            r = g.run(rf"powershell -NoProfile -ExecutionPolicy Bypass -File C:\qa\provision.ps1 "
                      rf"-Password {ps_quote(cfg.windows_password)}",
                      timeout=3600, check=False, log_to=workdir / "provision.log")
            if r.returncode != 0 or "provisioned" not in r.stdout:
                raise RuntimeError(f"{self.name}: provisioning failed (exit {r.returncode}); see {workdir / 'provision.log'}")
            if self.version.family == "win7":
                self._install_sha2_updates(g, vm, workdir)
            self._install_vmware_tools(g, vm, workdir)
            if self.version.family == "win7":
                self._install_xhci_driver(g, vm, workdir)
            self._settle(g, vm, workdir)
            self._verify_desktop_jobs(g, vm, workdir)
            log(f"{self.name}: shutting down the golden image")
            g.run("Stop-Computer -Force", timeout=SLOW, check=False)
            if not vm.wait_exit(300):
                raise TimeoutError(f"{self.name}: guest did not power off after Stop-Computer")
        finally:
            if vm.running():
                vm.stop()
        config_iso.unlink()
        run_vm = self.vm(cfg)
        write_vmx(cfg, run_vm.spec, d)
        run_vm.snapshot(GOLDEN)
        (d / "base.json").write_text(json.dumps({
            "platform": self.name, "iso": iso.name, "iso_sha256": iso_sha,
            "openssh_msi": OPENSSH_MSI[self.version.arch][0], "vmware_tools": tools,
            # Windows 7 only: the xHCI driver the image carries
            "xhci_driver": {"url": INTEL_XHCI_URL, "sha256": INTEL_XHCI_SHA256} if self.version.family == "win7" else None,
            "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }, indent=2) + "\n")
        log(f"{self.name}: golden image ready in {d} (snapshot {GOLDEN!r})")

    def _watch_install(self, vm: Vm, workdir: Path) -> Guest:
        """Wait for sshd, keeping every distinct screen (sampled every 5 s) so a blue
        screen that is up for seconds before an automatic restart is captured. The guest's
        address is whatever DHCP last gave its MAC during this boot (Setup asks too)."""
        t0 = time.monotonic()
        last_probe = last_log = 0.0
        screens = DistinctScreens(vm, workdir)
        while True:
            if not vm.running():
                raise RuntimeError(f"{self.name}: VM stopped during install; screens in {workdir}")
            elapsed = time.monotonic() - t0
            screens.take(elapsed)
            if elapsed - last_probe >= 30:
                last_probe = elapsed
                ip = vm.ip_or_none()
                if ip is not None:
                    g = Guest(self.name, ip, powershell=True)
                    if g.responds():
                        log(f"{self.name}: ssh up at {ip} after {elapsed / 60:.0f} min")
                        return g
            if elapsed - last_log >= 60:
                last_log = elapsed
                log(f"{self.name}: installing, {elapsed / 60:.0f} min, {screens.count} distinct screens in {workdir}")
            if elapsed > 3 * 3600:
                raise TimeoutError(f"{self.name}: no ssh 3 h into the install")
            time.sleep(5)

    def _install_vmware_tools(self, g: Guest, vm: Vm, workdir: Path) -> None:
        """Install VMware Tools from its CD and reboot into its display driver. The guest
        comes back at the same address (DHCP keys its lease on the fixed MAC)."""
        log(f"{self.name}: installing VMware Tools")
        r = g.run(r"powershell -NoProfile -ExecutionPolicy Bypass -File C:\qa\install-vmtools.ps1",
                  timeout=1800, check=False, log_to=workdir / "vmtools.log")
        if r.returncode != 0 or "vmtools: installed" not in r.stdout:
            raise RuntimeError(f"{self.name}: VMware Tools install failed (exit {r.returncode}); see {workdir / 'vmtools.log'}")
        self._reboot(g, vm, "VMware Tools")
        adapters = display_adapters(g)
        (workdir / "display-adapters.txt").write_text(adapters + "\n")
        if VMWARE_GPU not in adapters:
            raise RuntimeError(f"{self.name}: no {VMWARE_GPU} adapter after installing VMware Tools: {adapters!r}")
        log(f"{self.name}: display adapter {adapters}")

    def _install_xhci_driver(self, g: Guest, vm: Vm, workdir: Path) -> None:
        """Windows 7: install Intel's xHCI driver on the VM's USB controller, then reboot and
        check the controller and its root hub come up on it by themselves, as they must in
        every session."""
        log(f"{self.name}: installing Intel's xHCI driver")
        softpaq = download(INTEL_XHCI_URL, PATHS.cache / "images" / "intel-xhci" / "sp95228.exe",
                           sha256=INTEL_XHCI_SHA256)
        with tempfile.TemporaryDirectory() as tmp:
            driver = Path(tmp) / "xhci"
            extract_intel_xhci_driver(softpaq, self.version.arch, driver)
            g.put(driver, "/C:/qa/xhci")
        g.put(GUEST_FILES / "install-xhci.ps1", "/C:/qa/install-xhci.ps1")
        r = g.run(r"powershell -NoProfile -ExecutionPolicy Bypass -File C:\qa\install-xhci.ps1 -Dir C:\qa\xhci",
                  timeout=1800, check=False, log_to=workdir / "xhci.log")
        if r.returncode != 0 or "xhci: installed" not in r.stdout:
            raise RuntimeError(f"{self.name}: the xHCI driver install failed (exit {r.returncode}); "
                               f"see {workdir / 'xhci.log'}")
        self._reboot(g, vm, "the xHCI driver")
        bound = xhci_devices(g)
        (workdir / "xhci-devices.txt").write_text(bound + "\n")
        if "iusb3xhc" not in bound or "iusb3hub" not in bound:
            raise RuntimeError(f"{self.name}: after a reboot the xHCI controller or its root hub isn't on "
                               f"Intel's driver: {bound!r}")
        log(f"{self.name}: xHCI controller and root hub on Intel's driver")

    def _reboot(self, g: Guest, vm: Vm, after: str) -> None:
        """Restart the guest and wait for sshd. It comes back at the same address (DHCP keys
        its lease on the fixed MAC)."""
        r = g.run("Restart-Computer -Force", timeout=SLOW, check=False)
        # The connection can drop as the guest goes down, so the exit code says little, but
        # whatever the command printed is why a restart that never happens didn't start.
        said = (r.stdout + r.stderr).strip()
        if said:
            log(f"{self.name}: Restart-Computer (exit {r.returncode}) said: {said[-600:]}")
        deadline = time.monotonic() + 600
        while g.responds():
            if time.monotonic() > deadline:
                raise TimeoutError(f"{self.name}: the guest never went down for the reboot after {after}")
            time.sleep(5)
        g.wait_ssh(900, alive=vm.running)

    def _install_sha2_updates(self, g: Guest, vm: Vm, workdir: Path) -> None:
        """Windows 7: the servicing stack update, the SHA-2 code signing update and the
        Universal C Runtime, each followed by a reboot (Microsoft asks for one before any
        further update), so SHA-256-signed installers and drivers (VMware Tools 12.4.5, the
        app's) are accepted and VMware Tools' services run."""
        g.put(GUEST_FILES / "install-updates.ps1", "/C:/qa/install-updates.ps1")
        for path, sha in WINDOWS7_UPDATES[self.version.arch]:
            name = path.rsplit("/", 1)[1]
            log(f"{self.name}: installing {name}")
            msu = download(WINDOWS7_UPDATE_URL + path, PATHS.cache / "images" / "windows7-updates" / name, sha256=sha)
            g.put(msu, f"/C:/qa/{name}")
            r = g.run(rf"powershell -NoProfile -ExecutionPolicy Bypass -File C:\qa\install-updates.ps1 "
                      rf"{ps_quote(win_join('C:', 'qa', name))}",
                      timeout=3600, check=False, log_to=workdir / "updates.log")
            if r.returncode != 0 or "updates: installed" not in r.stdout:
                raise RuntimeError(f"{self.name}: {name} failed (exit {r.returncode}); see {workdir / 'updates.log'}")
            self._reboot(g, vm, name)

    def _settle(self, g: Guest, vm: Vm, workdir: Path) -> None:
        """Have the just-installed Windows finish its post-install work in the golden image, with
        automatic updates turned off, so sessions start from the settled state instead of each
        redoing it: a Windows 10 image snapshotted as soon as ssh answered quickly spent its
        sessions' first half hour at 90 to 100% CPU (FINDINGS.md). settle.ps1 turns updates off,
        the guest is left until it is quiet (whatever it was installing finishes), then settle.ps1
        does the rest (Defender, .NET, Automatic Maintenance) and the guest is left until it is
        quiet again."""
        g.put(GUEST_FILES / "settle.ps1", "/C:/qa/settle.ps1")
        # The work step's Defender cmdlets and Automatic Maintenance are Windows 8 and later.
        for step in ("updates-off",) if self.version.family == "win7" else ("updates-off", "work"):
            r = g.run(rf"powershell -NoProfile -ExecutionPolicy Bypass -File C:\qa\settle.ps1 -Step {step}",
                      timeout=3600, check=False, log_to=workdir / "settle.log")
            for line in r.stdout.replace("\r", "").splitlines():
                if line.strip():
                    log(f"{self.name}: {line.strip()}")
            if r.returncode != 0 or f"settle: {step} done" not in r.stdout:
                raise RuntimeError(f"{self.name}: settle.ps1 -Step {step} failed (exit {r.returncode}); "
                                   f"see {workdir / 'settle.log'}")
            self._wait_quiet(g, vm)

    def _wait_quiet(self, g: Guest, vm: Vm) -> None:
        """Wait until the guest's CPU stays under 10% and its disk under 40 transfers/s for six
        30 s samples in a row."""
        counters = "'\\Processor(_Total)\\% Processor Time','\\PhysicalDisk(_Total)\\Disk Transfers/sec'"
        t0 = time.monotonic()
        quiet = 0
        while quiet < 6:
            if not vm.running():
                raise RuntimeError(f"{self.name}: VM exited while settling")
            # Each sample set's CounterSamples through ForEach-Object: PowerShell 2.0 (Windows 7)
            # has no member enumeration, so .CounterSamples on the array of sets is empty there.
            out = g.run(f"Get-Counter {counters} -SampleInterval 10 -MaxSamples 3 | ForEach-Object {{ $_.CounterSamples }} | "
                        "Group-Object Path | ForEach-Object { '{0}={1}' -f ($_.Name -replace '^.*\\\\', ''), "
                        "($_.Group | Measure-Object CookedValue -Average).Average }", timeout=SLOW).stdout
            values = dict(line.split("=", 1) for line in out.replace("\r", "").splitlines() if line.strip())
            cpu = float(values["% processor time"])
            disk = float(values["disk transfers/sec"])
            quiet = quiet + 1 if cpu < 10 and disk < 40 else 0
            elapsed = time.monotonic() - t0
            log(f"{self.name}: settling, {elapsed / 60:.0f} min: CPU {cpu:.0f}%, {disk:.0f} disk transfers/s "
                f"({quiet}/6 quiet in a row)")
            if elapsed > 120 * 60:
                raise TimeoutError(f"{self.name}: still busy after 2 h")

    def _verify_desktop_jobs(self, g: Guest, vm: Vm, workdir: Path) -> None:
        """Both scheduled tasks must run a program inside the desktop session."""
        g.run(self.mkdir_stage_cmd(), timeout=SLOW)
        for task in ("QA-User", "QA-Elevated"):
            out = self.abs_path(f"{task}.txt")
            code = self.run_job(g, task, [r"C:\Windows\System32\whoami.exe", "/groups"], out, timeout=900)
            text = g.run(f"Get-Content {ps_quote(out)}", timeout=SLOW).stdout
            (workdir / f"{task}.txt").write_text(text)
            if code != 0:
                raise RuntimeError(f"{self.name}: {task} job exited {code}: {text[-500:]}")
            if "S-1-5-4 " not in text and "INTERACTIVE" not in text:
                raise RuntimeError(f"{self.name}: {task} did not run in the interactive session:\n{text}")
            elevated = "S-1-16-12288" in text  # High Mandatory Level
            if elevated != (task == "QA-Elevated"):
                raise RuntimeError(f"{self.name}: {task} ran with the wrong elevation:\n{text}")
        vm.screendump(workdir / "desktop.png")


def pe_machine_cmd(exe: str) -> str:
    """Prints the machine field of an exe's PE header in hex: 8664 for x64, 14c for x86."""
    return (f"$f = [IO.File]::OpenRead({ps_quote(exe)}); $b = New-Object byte[] 4096; [void]$f.Read($b, 0, 4096); "
            "$f.Close(); '{0:x}' -f [BitConverter]::ToUInt16($b, [BitConverter]::ToInt32($b, 0x3c) + 4)")


def _device_status(guest: Guest) -> str:
    return guest.run(
        "Get-WmiObject Win32_PnPEntity | Where-Object { $_.DeviceID -like 'USB\\VID_03EB*' } | "
        "ForEach-Object { '{0} | {1} | {2} | {3}' -f $_.DeviceID, $_.Status, $_.Name, $_.Service }",
        timeout=SLOW, check=False).stdout.strip()


class WindowsTarget:
    asset_name = "Labrador-for-Windows.exe"

    def __init__(self, platform: WindowsPlatform):
        self.platform = platform
        self.id = platform.name

    def install(self, guest: Guest, asset: Path, checks: Checks, log_to: Path, snap) -> Installed:
        p = self.platform
        before = _device_status(guest)
        checks.require("board_visible", "Board visible to the guest over USB passthrough", "VID_03EB" in before, before)
        guest.put(asset, f"{STAGE}/{asset.name}")
        inno_log = p.abs_path("inno-install.log")
        # Run the installer in the desktop session, elevated, so any driver-trust
        # prompt appears on screen (and in the VM screenshots) as it would for a user.
        code = p.run_job(guest, "QA-Elevated",
                         [p.abs_path(asset.name), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", f"/LOG={inno_log}"],
                         p.abs_path("installer-output.log"), timeout=1200, snap=snap)
        guest.get(f"{STAGE}/inno-install.log", log_to.with_name("inno-install.log"))
        checks.require("installer_exit", "Installer finishes silently with exit code 0", code == 0, f"exit code {code}",
                       [{"path": "logs/inno-install.log", "kind": "log", "caption": "Inno Setup log"}])
        for f in ("labrador.exe", "labrador-cli.exe"):
            r = guest.run(p.file_exists_cmd(win_join(APP_DIR, f)), timeout=SLOW, check=False)
            checks.require(f"file.{f}", f"{f} installed", r.returncode == 0)
            # The installer carries an x64 and an x86 build of each and picks the host's.
            machine = guest.run(pe_machine_cmd(win_join(APP_DIR, f)), timeout=SLOW).stdout.strip()
            want = PE_MACHINE[p.version.arch]
            checks.record(f"arch.{f}", f"{f} is the {p.version.arch} build", machine == want,
                          f"PE machine {machine}, expected {want}")
        # As on macOS: any variant-3 image; the --auto-qa firmware test checks it is the right one.
        r = guest.run(f"(Get-ChildItem {ps_quote(win_join(APP_DIR, 'assets', 'firmware'))} "
                      f"-Filter 'labrafirm_*_03.hex') | ForEach-Object {{ $_.Name }}", timeout=SLOW, check=False)
        checks.require("file.firmware", r"AIO firmware (assets\firmware\labrafirm_*_03.hex) installed",
                       r.returncode == 0 and bool(r.stdout.split()), r.stdout.strip())
        # DISM lists each package's original .inf name on Windows 7 too (pnputil -e doesn't).
        drivers = guest.run("dism.exe /online /get-drivers /format:table", timeout=SLOW, log_to=log_to).stdout.lower()
        for inf in ("labrador.inf", "atxmega32a4u.inf", "usbgobindar_dummy_device.inf"):
            checks.record(f"driver_store.{inf}", f"Driver package {inf} staged in the driver store", inf in drivers)
        # Give PnP a moment to bind the newly staged driver to the attached board.
        deadline = time.monotonic() + 600
        while True:
            after = _device_status(guest)
            bound = any("BA94" in line.upper() and "| OK |" in line for line in after.splitlines())
            if bound or time.monotonic() > deadline:
                break
            time.sleep(5)
        checks.record("driver_bound", "Board (03eb:ba94) bound to a working driver after install", bound, after)
        r = guest.run(r"Test-Path 'C:\ProgramData\Microsoft\Windows\Start Menu\Programs\EspoTek Labrador Unified App (Beta)'",
                      timeout=SLOW)
        checks.record("start_menu", "Start menu group created", r.stdout.strip() == "True")
        adapters = display_adapters(guest)
        checks.record("env.gpu_driver", f"Test environment: the app draws with the {VMWARE_GPU} adapter's OpenGL "
                      "driver (VMware Tools in the golden image)", VMWARE_GPU in adapters, adapters)
        cli = win_join(APP_DIR, "labrador-cli.exe")
        r = guest.run(f"& {ps_quote(cli)} --help; exit $LASTEXITCODE", timeout=SLOW, check=False, log_to=log_to)
        checks.require("cli_runs", "labrador-cli.exe --help runs", r.returncode == 0, r.stderr.strip()[-300:])
        return Installed(labrador=win_join(APP_DIR, "labrador.exe"), labrador_cli=cli)
