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
from ..download import download, sha256_file
from ..guest import Guest
from ..vmhost import DistinctScreens, Vm
from . import Installed, new_build

REPO_ROOT = Path(__file__).resolve().parents[3]
GUEST_FILES = REPO_ROOT / "guest" / "windows"
STAGE = "qa-run"
HOME = r"C:\Users\qa"
APP_DIR = r"C:\Program Files\EspoTek Labrador"
START_MENU_SHORTCUT = (r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs"
                       r"\EspoTek Labrador*\EspoTek Labrador*.lnk")
# Every ssh command starts a PowerShell, which a busy Windows guest can take minutes to answer.
SLOW = 300

# Win32-OpenSSH for the guest's architecture; sha256 from GitHub's release digests.
OPENSSH_RELEASE = "https://github.com/PowerShell/Win32-OpenSSH/releases/download/10.0.0.0p2-Preview/"
OPENSSH_MSI = {
    "x64": ("OpenSSH-Win64-v10.0.0.0.msi", "ddec9c53864280759cf9f74791cefd387100e3946aa849a1c138a4ed1b96b7d9"),
    "x86": ("OpenSSH-Win32-v10.0.0.0.msi", "da3791ec28d1ab480466cf45b9983a747f8f046c86f4ffb99d9f7a6055982c04"),
}
# Windows alone has the Basic Display Adapter, with GL 1.1; the app needs 3.2. Mesa's llvmpipe, an
# OpenGL driver that draws on the CPU, goes next to labrador.exe when it is installed.
MESA_7Z = ("https://github.com/pal1000/mesa-dist-win/releases/download/26.3.1/mesa3d-26.3.1-release-msvc.7z",
           "64e84cf13d67dd354640bf443ed0445e6a83afd06a5729f0750b3744d633b3f1")
MESA_DLLS = ("opengl32.dll", "libgallium_wgl.dll")
# A fresh Windows 7 SP1 can't verify SHA-256 signatures, which the app's driver packages need: the
# servicing stack update KB4490628 and the SHA-2 update KB4474419. Mesa needs the Universal C
# Runtime, KB3118401 (which replaced KB2999226 in the catalog). All from the Microsoft Update
# Catalog, whose file names carry their SHA-1.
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
# The machine field of each exe's PE header, as the guest prints it
PE_MACHINE = {"x64": "8664", "x86": "14c"}


def ps_quote(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def win_join(*parts: str) -> str:
    return "\\".join(parts)


# --- installation media -----------------------------------------------------------

@dataclass(frozen=True)
class WindowsVersion:
    """A Windows release under test: its platform and target name, where its ISO comes from, its
    architecture ("x64" or "x86") and its family. The VM each one runs in is in the host's table
    (host/qa_vm.py).

    Family "win7" is Windows 7 SP1, whose VM is built differently (FINDINGS.md, Windows 7): an IDE
    disk (no inbox NVMe driver), e1000 and UHCI (no inbox e1000e or xHCI drivers), its own answer
    file, and the SHA-2 updates. Family "win10" is Windows 10 and 11."""
    name: str
    label: str
    iso_source: str
    arch: str
    family: str

    @property
    def unattend_arch(self) -> str:
        """processorArchitecture in autounattend.xml."""
        return {"x64": "amd64", "x86": "x86"}[self.arch]

    @property
    def uefi(self) -> bool:
        """Whether its VM boots by UEFI: not Windows 7's, nor a 32-bit one's (the host has no
        32-bit UEFI firmware)."""
        return self.family == "win10" and self.arch == "x64"


WIN10_ISO_PAGE = "https://www.microsoft.com/software-download/windows10ISO"
# Microsoft no longer offers Windows 7; the owner's copies are Microsoft's retail Home Premium
# SP1 ISOs (Win7_HomePrem_SP1_English_x32.iso / _x64.iso), checked against MSDN's SHA-1s.
WIN7_ISO_SOURCE = "the owner (Microsoft no longer offers Windows 7)"
WINDOWS_7 = WindowsVersion("windows7", "Windows 7", WIN7_ISO_SOURCE, "x64", "win7")
WINDOWS_7_X86 = WindowsVersion("windows7-x86", "Windows 7 (32-bit)", WIN7_ISO_SOURCE, "x86", "win7")
WINDOWS_10 = WindowsVersion("windows10", "Windows 10", WIN10_ISO_PAGE, "x64", "win10")
WINDOWS_10_X86 = WindowsVersion("windows10-x86", "Windows 10 (32-bit)", WIN10_ISO_PAGE, "x86", "win10")
WINDOWS_11 = WindowsVersion("windows11", "Windows 11",
                            "https://www.microsoft.com/software-download/windows11", "x64", "win10")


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
    if version.family == "win7":
        xml = (GUEST_FILES / "autounattend-win7.xml").read_text()
    else:
        disk, windows_partition = ("disk-uefi.xml", "3") if version.uefi else ("disk-bios.xml", "2")
        xml = ((GUEST_FILES / "autounattend.xml").read_text()
               .replace("{{DISK}}", (GUEST_FILES / disk).read_text())
               .replace("{{WINDOWS_PARTITION}}", windows_partition))
    return xml.replace("{{ARCH}}", version.unattend_arch).replace("{{PASSWORD}}", password)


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
    image = subprocess.run(["7z", "e", "-so", "-bd", str(iso), "efi/microsoft/boot/efisys_noprompt.bin"],
                           check=True, stdout=subprocess.PIPE).stdout
    if not image:
        raise ValueError(f"{iso.name}: no efi/microsoft/boot/efisys_noprompt.bin on it")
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
    shutil.copyfile(iso, part)
    with part.open("r+b") as f:
        f.seek(catalog_lba * SECTOR + efi_entry + 8)
        f.write(found.to_bytes(4, "little"))
    part.rename(dest)
    return dest


def mesa_dlls(version: WindowsVersion) -> list[Path]:
    """Mesa's OpenGL for the guest's architecture, from the pinned release."""
    d = PATHS.cache / "mesa" / version.arch
    if not all((d / n).exists() for n in MESA_DLLS):
        archive = download(MESA_7Z[0], PATHS.cache / "images" / MESA_7Z[0].rsplit("/", 1)[1], sha256=MESA_7Z[1])
        d.mkdir(parents=True, exist_ok=True)
        subprocess.run(["7z", "e", "-y", "-bso0", f"-o{d}", str(archive), *[f"{version.arch}/{n}" for n in MESA_DLLS]],
                       check=True)
    return [d / n for n in MESA_DLLS]


def display_adapters(guest: Guest) -> str:
    """The guest's display adapters and their driver versions, one per line."""
    r = guest.run("Get-WmiObject Win32_VideoController | ForEach-Object { $_.Name + ' ' + $_.DriverVersion }",
                  timeout=SLOW)
    return r.stdout.strip()


# --- the platform ----------------------------------------------------------------

class WindowsPlatform:
    command_timeout_s = SLOW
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

    def mkdir_cmd(self, path: str) -> str:
        return f"New-Item -ItemType Directory -Force {ps_quote(path)} | Out-Null"

    def write_line_cmd(self, path: str, line: str) -> str:
        return f"[IO.File]::WriteAllText({ps_quote(path)}, {ps_quote(line)} + [char]10)"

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

    def vm(self, cfg: Config) -> Vm:
        return Vm(cfg, self.name)

    def guest(self, vm: Vm) -> Guest:
        return vm.guest(powershell=True)

    def wait_ready(self, guest: Guest) -> None:
        pass  # qa is logged on by the time sshd answers, and its jobs wait for the desktop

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
            subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-o", str(dest), "-V", "QACONFIG",
                            "-J", "-joliet-long", "-r", str(t)], check=True)

    def build_base(self, cfg: Config, *, force: bool, resume: bool = False) -> None:
        """Install Windows unattended into a new golden VM and provision it. With resume, the
        install is already on the build's disk (an earlier build stopped after it): boot it and
        carry on from waiting for sshd."""
        iso, iso_sha = windows_iso(self.version)
        mesa = mesa_dlls(self.version)
        if resume:
            vm, d = self.vm(cfg), PATHS.build_dir(self.name)
        else:
            vm, d = new_build(self, cfg, force=force)
            # Under BIOS, Setup's "Press any key to boot from CD" waits only when the disk is
            # bootable, and a new disk isn't; under UEFI it always does (noprompt_iso).
            vm.build_put("cd0.iso", noprompt_iso(iso, iso_sha) if self.version.uefi else iso)
            config_iso = d / "config.iso"
            self._config_iso(cfg, config_iso)
            vm.build_put("cd1.iso", config_iso)
            config_iso.unlink()  # it holds the qa account's password
            vm.build_disk()
        vm.build_start()
        try:
            log(f"{self.name}: " + ("resuming: booting the installed disk and waiting for sshd" if resume
                                    else "unattended install running"))
            g = self._watch_install(vm, d)
            log(f"{self.name}: ssh up; provisioning")
            g.run(r"New-Item -ItemType Directory -Force C:\qa\mesa | Out-Null", timeout=SLOW)
            for f in ("provision.ps1", "qa-job.ps1"):
                g.put(GUEST_FILES / f, f"/C:/qa/{f}")
            for dll in mesa:
                g.put(dll, f"/C:/qa/mesa/{dll.name}")
            r = g.run(rf"powershell -NoProfile -ExecutionPolicy Bypass -File C:\qa\provision.ps1 "
                      rf"-Password {ps_quote(cfg.windows_password)}",
                      timeout=3600, check=False, log_to=d / "provision.log")
            if r.returncode != 0 or "provisioned" not in r.stdout:
                raise RuntimeError(f"{self.name}: provisioning failed (exit {r.returncode}); see {d / 'provision.log'}")
            if self.version.family == "win7":
                self._install_sha2_updates(g, vm, d)
            self._reboot(g, vm, "provisioning")  # the desktop picks up the machine's environment
            self._settle(g, vm, d)
            self._verify_desktop_jobs(g, vm, d)
            log(f"{self.name}: shutting down the golden image")
            g.run("Stop-Computer -Force", timeout=SLOW, check=False)
            if not vm.wait_exit(300):
                raise TimeoutError(f"{self.name}: guest did not power off after Stop-Computer")
        finally:
            if vm.running():
                vm.stop()
        vm.build_seal({
            "platform": self.name, "iso": iso.name, "iso_sha256": iso_sha,
            "openssh_msi": OPENSSH_MSI[self.version.arch][0], "mesa": MESA_7Z[0],
            "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        })

    def _watch_install(self, vm: Vm, workdir: Path) -> Guest:
        """Wait for sshd, keeping every distinct screen (sampled every 5 s) so a blue
        screen that is up for seconds before an automatic restart is captured."""
        g = self.guest(vm)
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
                if g.responds():
                    log(f"{self.name}: ssh up after {elapsed / 60:.0f} min")
                    return g
            if elapsed - last_log >= 60:
                last_log = elapsed
                log(f"{self.name}: installing, {elapsed / 60:.0f} min, {screens.count} distinct screens in {workdir}")
            if elapsed > 3 * 3600:
                raise TimeoutError(f"{self.name}: no ssh 3 h into the install")
            time.sleep(5)

    def _reboot(self, g: Guest, vm: Vm, after: str) -> None:
        """Restart the guest and wait for sshd. That it restarted is read from Windows' boot time:
        QEMU holds a connection to the guest's port open until the guest is back, so a quick
        restart never shows as an sshd that doesn't answer."""
        boot_time = "(Get-WmiObject Win32_OperatingSystem).LastBootUpTime"
        before = g.run(boot_time, timeout=SLOW).stdout.strip()
        r = g.run("Restart-Computer -Force", timeout=SLOW, check=False)
        # The connection can drop as the guest goes down, so the exit code says little, but
        # whatever the command printed is why a restart that never happens didn't start.
        said = (r.stdout + r.stderr).strip()
        if said:
            log(f"{self.name}: Restart-Computer (exit {r.returncode}) said: {said[-600:]}")
        deadline = time.monotonic() + 900
        while True:
            if not vm.running():
                raise RuntimeError(f"{self.name}: VM exited during the reboot after {after}")
            try:
                now = g.run(boot_time, timeout=60, check=False)
            except subprocess.TimeoutExpired:  # going down, or not up yet
                now = None
            if now is not None and now.returncode == 0 and now.stdout.strip() != before:
                log(f"{self.name}: restarted after {after}")
                return
            if time.monotonic() > deadline:
                raise TimeoutError(f"{self.name}: no restart within 15 min after {after}")
            time.sleep(5)

    def _install_sha2_updates(self, g: Guest, vm: Vm, workdir: Path) -> None:
        """Windows 7: the servicing stack update, the SHA-2 code signing update and the
        Universal C Runtime, each followed by a reboot (Microsoft asks for one before any
        further update), so the app's SHA-256-signed driver packages are accepted."""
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

    def install(self, guest: Guest, asset: Path, signed: bool, checks: Checks, log_to: Path, snap) -> Installed:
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
        # Named by the installer: "EspoTek Labrador", with "Unified App" after it in builds before Labrador #546.
        r = guest.run(f"Get-ChildItem {ps_quote(START_MENU_SHORTCUT)} | ForEach-Object {{ $_.FullName }}", timeout=SLOW)
        shortcuts = r.stdout.splitlines()
        checks.record("start_menu", "One Start menu group created, with the app's shortcut in it", len(shortcuts) == 1,
                      "\n".join(shortcuts))
        for dll in MESA_DLLS:
            guest.run(f"Copy-Item {ps_quote(win_join(r'C:\qa\mesa', dll))} {ps_quote(win_join(APP_DIR, dll))}",
                      timeout=SLOW)
        checks.record("env.software_gl", "Test environment: Mesa's llvmpipe opengl32.dll placed next to labrador.exe "
                      "(the VM has no GPU; a user's PC has its own OpenGL driver)", True, display_adapters(guest))
        cli = win_join(APP_DIR, "labrador-cli.exe")
        r = guest.run(f"& {ps_quote(cli)} --help; exit $LASTEXITCODE", timeout=SLOW, check=False, log_to=log_to)
        checks.require("cli_runs", "labrador-cli.exe --help runs", r.returncode == 0, r.stderr.strip()[-300:])
        return Installed(labrador=win_join(APP_DIR, "labrador.exe"), labrador_cli=cli)
