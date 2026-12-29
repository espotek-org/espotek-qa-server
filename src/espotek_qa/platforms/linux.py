"""Linux guests, each provisioned once by cloud-init into a golden image with an auto-login
X session (openbox) and OpenGL from Mesa's llvmpipe, which draws on the CPU:

- linux: Ubuntu 24.04 LTS (x86_64), from its cloud image.
- linux-i386: Debian 12 (32-bit x86), installed from its netinst ISO by a preseeded run of
  the Debian installer. No current distribution publishes i386 cloud images, Ubuntu's last
  i386 release (18.04) has an older glibc than the app's floor (2.31), and Debian 13 dropped
  its i386 installer, so Debian 12 is the newest mainstream 32-bit x86 distribution."""

from __future__ import annotations

import json
import secrets
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx

from ..checks import Checks
from ..config import PATHS, Config, log
from ..download import download
from ..guest import Guest
from ..vmhost import DistinctScreens, Vm
from . import Installed, new_build

REPO_ROOT = Path(__file__).resolve().parents[3]
STAGE = "qa-run"


@dataclass(frozen=True)
class LinuxImage:
    """A Linux distribution under test: its platform name, the release
    assets' architecture (Labrador-for-Linux-<arch>.deb), where its image and the image's
    SHA256SUMS are (a qcow2 .img cloud image, or a .iso the Debian installer runs from), and the
    names that differ between distributions in guest/linux/user-data."""
    name: str
    arch: str
    image_dir_url: str
    image_name: str
    fuse2_package: str
    auto_upgrade_units: str


UBUNTU_X86_64 = LinuxImage("linux", "x86_64", "https://cloud-images.ubuntu.com/noble/current",
                           "noble-server-cloudimg-amd64.img", "libfuse2t64",
                           "unattended-upgrades.service apt-daily.timer apt-daily-upgrade.timer")
DEBIAN_I386 = LinuxImage("linux-i386", "i386",
                         "https://cdimage.debian.org/cdimage/archive/12.15.0/i386/iso-cd",
                         "debian-12.15.0-i386-netinst.iso", "libfuse2", "apt-daily.timer apt-daily-upgrade.timer")


def _image_sha256(image: LinuxImage) -> str:
    sums = httpx.get(f"{image.image_dir_url}/SHA256SUMS", timeout=30, follow_redirects=True)
    sums.raise_for_status()
    for line in sums.text.splitlines():
        digest, name = line.split(maxsplit=1)
        if name.lstrip("*") == image.image_name:
            return digest
    raise ValueError(f"{image.image_name} not listed in {image.image_dir_url}/SHA256SUMS")


def user_data(image: LinuxImage, pubkey: str) -> str:
    return ((REPO_ROOT / "guest" / "linux" / "user-data").read_text()
            .replace("{{SSH_PUBKEY}}", pubkey)
            .replace("{{FUSE2_PACKAGE}}", image.fuse2_package)
            .replace("{{AUTO_UPGRADE_UNITS}}", image.auto_upgrade_units))


def _install_iso(netinst: Path, dest: Path) -> None:
    """The Debian netinst ISO with guest/linux-i386's preseed.cfg added and its BIOS boot menu
    replaced by one that starts the installer on it. The root password is random and kept
    nowhere: cloud-init creates the qa account and nothing logs in as root."""
    files = REPO_ROOT / "guest" / "linux-i386"
    preseed = (files / "preseed.cfg").read_text().replace("{{ROOT_PASSWORD}}", secrets.token_urlsafe(24))
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        (t / "preseed.cfg").write_text(preseed)
        shutil.copyfile(files / "isolinux.cfg", t / "isolinux.cfg")
        dest.unlink(missing_ok=True)
        subprocess.run(["xorriso", "-indev", str(netinst), "-outdev", str(dest),
                        "-map", str(t / "preseed.cfg"), "/preseed.cfg",
                        "-map", str(t / "isolinux.cfg"), "/isolinux/isolinux.cfg",
                        "-boot_image", "any", "replay"], check=True, capture_output=True)


def _seed_iso(image: LinuxImage, dest: Path) -> None:
    pubkey = PATHS.ssh_key.with_suffix(".pub").read_text().strip()
    user_data_text = user_data(image, pubkey)
    with tempfile.TemporaryDirectory() as tmp:
        t = Path(tmp)
        (t / "user-data").write_text(user_data_text)
        (t / "meta-data").write_text(f"instance-id: qa-linux-{int(time.time())}\nlocal-hostname: qa-linux\n")
        if dest.exists():
            dest.unlink()
        subprocess.run(["xorriso", "-as", "mkisofs", "-quiet", "-o", str(dest), "-V", "cidata", "-J", "-r", str(t)],
                       check=True)


class LinuxPlatform:
    command_timeout_s = 60.0
    powershell = False
    boot_timeout_s = 300.0

    def __init__(self, image: LinuxImage):
        self.image = image
        self.name = image.name

    def stage_dir(self) -> str:
        return STAGE

    def abs_path(self, *parts: str) -> str:
        return "/".join([f"/home/qa/{STAGE}", *parts])

    def mkdir_stage_cmd(self) -> str:
        return f"rm -rf ~/{STAGE} && mkdir -p ~/{STAGE}"

    def mkdir_cmd(self, path: str) -> str:
        return f"mkdir -p {shlex.quote(path)}"

    def write_line_cmd(self, path: str, line: str) -> str:
        return f"printf '%s\\n' {shlex.quote(line)} > {shlex.quote(path)}"

    def file_exists_cmd(self, path: str) -> str:
        return f"test -f {shlex.quote(path)}"

    def snapshot_out_cmd(self) -> str:
        return (f"rsync -a --delete --exclude='*.tmp' ~/{STAGE}/out/ ~/{STAGE}/out-pull/ && "
                f"cd ~/{STAGE}/out-pull && find . -type f -printf '%s %T@ %P\\n'")

    def vm(self, cfg: Config) -> Vm:
        return Vm(cfg, self.name)

    def guest(self, vm: Vm) -> Guest:
        return vm.guest()

    def wait_ready(self, guest: Guest) -> None:
        self._wait_desktop(guest)

    def build_base(self, cfg: Config, *, force: bool, resume: bool = False) -> None:
        if resume:
            raise ValueError("linux builds take minutes; there is nothing to resume, just rebuild")
        sha = _image_sha256(self.image)
        image = download(f"{self.image.image_dir_url}/{self.image.image_name}",
                         PATHS.cache / "images" / self.image.image_name, sha256=sha)
        vm, d = new_build(self, cfg, force=force)
        if image.suffix == ".img":
            vm.build_put("source.img", image)
            vm.build_disk()
        elif image.suffix == ".iso":
            vm.build_disk()
            self._install_from_netinst(vm, image, d)
        else:
            raise ValueError(f"{self.name}: no way to make a disk from {image.name}")
        seed = d / "seed.iso"
        _seed_iso(self.image, seed)
        vm.build_put("cd0.iso", seed)
        vm.build_start()
        try:
            g = self.guest(vm)
            g.wait_ssh(1800, alive=vm.running)
            log(f"{self.name}: waiting for cloud-init to finish provisioning (package installs take a while)")
            status = g.run("cloud-init status --wait --long", timeout=5400, check=False, log_to=d / "provision.log")
            if status.returncode != 0:
                g.run("sudo cat /var/log/cloud-init-output.log", timeout=60, check=False, log_to=d / "provision.log")
                raise RuntimeError(f"{self.name}: cloud-init failed (exit {status.returncode}); "
                                   f"see {d / 'provision.log'}")
            # Later boots have no seed; stop cloud-init looking for one.
            g.run("sudo touch /etc/cloud/cloud-init.disabled", timeout=60)
            self._verify_desktop(g, vm, d)
            log(f"{self.name}: shutting down the golden image")
            g.run("sudo systemctl poweroff", timeout=60, check=False)
            if not vm.wait_exit(300):
                raise TimeoutError(f"{self.name}: guest did not power off")
        finally:
            if vm.running():
                vm.stop()
        vm.build_seal({
            "platform": self.name,
            "image": self.image.image_name,
            "image_sha256": sha,
            "built_at": datetime.now(UTC).isoformat(timespec="seconds"),
        })

    def _install_from_netinst(self, vm: Vm, netinst: Path, d: Path) -> None:
        """Run the Debian installer, preseeded, onto the build's empty disk. The installer powers
        the VM off when it has finished; every distinct screen on the way is kept in d/install."""
        install_iso = d / "install.iso"
        _install_iso(netinst, install_iso)
        vm.build_put("cd0.iso", install_iso)
        install_iso.unlink()
        (d / "install").mkdir()
        screens = DistinctScreens(vm, d / "install")
        vm.build_start()
        log(f"{self.name}: unattended Debian install running")
        t0 = time.monotonic()
        last_log = 0.0
        try:
            while vm.running():
                elapsed = time.monotonic() - t0
                screens.take(elapsed)
                if elapsed - last_log >= 60:
                    last_log = elapsed
                    log(f"{self.name}: installing, {elapsed / 60:.0f} min, {screens.count} distinct screens "
                        f"in {d / 'install'}")
                if elapsed > 2 * 3600:
                    raise TimeoutError(f"{self.name}: the installer was still running after 2 h; "
                                       f"screens in {d / 'install'}")
                time.sleep(5)
        finally:
            if vm.running():
                vm.stop()
        log(f"{self.name}: installer finished after {(time.monotonic() - t0) / 60:.0f} min")
        vm.build_drop("cd0.iso")

    def _wait_desktop(self, g: Guest) -> str:
        """Wait for the auto-logged-in X session; returns what glxinfo says of its OpenGL."""
        deadline = time.monotonic() + 120
        while True:
            probe = g.run("DISPLAY=:0 XAUTHORITY=$HOME/.Xauthority glxinfo -B", timeout=60, check=False)
            if probe.returncode == 0:
                return probe.stdout
            if time.monotonic() > deadline:
                raise RuntimeError(f"{self.name}: auto-login X session never came up: {probe.stderr[-500:]}")
            time.sleep(2)

    def _verify_desktop(self, g: Guest, vm: Vm, workdir: Path) -> None:
        g.run("sudo systemctl restart lightdm", timeout=60)
        gl = self._wait_desktop(g)
        (workdir / "glxinfo.txt").write_text(gl)
        if "OpenGL core profile version string: 4." not in gl:
            raise RuntimeError(f"{self.name}: expected a GL 4.x core profile, got:\n{gl}")
        vm.screendump(workdir / "desktop.png")

    # --- running --auto-qa ----------------------------------------------------

    def start_auto_qa(self, guest: Guest, argv: list[str]) -> None:
        # The app runs in a session (and process group) of its own, whose id is its pid, written
        # to app.pid: stop_auto_qa kills that group (the AppImage's runtime and AppRun with it)
        # and leaves this wrapper alive to record the exit code. A non-interactive sh starts
        # background jobs in its own process group, so setsid needs no fork and $! is the app.
        cmd = " ".join(shlex.quote(a) for a in argv)
        inner = (
            f"cd ~/{STAGE} || exit 1; "
            f"DISPLAY=:0 XAUTHORITY=$HOME/.Xauthority LP_NUM_THREADS=1 setsid {cmd} > ~/{STAGE}/auto-qa.log 2>&1 & "
            f"echo $! > ~/{STAGE}/app.pid; wait $!; "
            f"echo $? > ~/{STAGE}/exit_code.tmp && mv ~/{STAGE}/exit_code.tmp ~/{STAGE}/exit_code"
        )
        guest.run(f"nohup sh -c {shlex.quote(inner)} > /dev/null 2>&1 &", timeout=60)

    def exit_code_or_none(self, guest: Guest) -> int | None:
        text = guest.run(f"cat ~/{STAGE}/exit_code 2>/dev/null || true", timeout=60).stdout.strip()
        return int(text) if text else None

    def last_line(self, guest: Guest, path: str) -> str:
        return guest.run(f"tail -n 1 {shlex.quote(path)} 2>/dev/null || true", timeout=60).stdout.strip()

    def stop_auto_qa(self, guest: Guest) -> None:
        # SIGKILL, because SDL turns SIGTERM into a quit event that a hung app never reads. The
        # group may have exited on its own since the last poll; that's the only failure allowed.
        guest.run(f"pgid=$(cat ~/{STAGE}/app.pid) && "
                  f"{{ kill -KILL -- -$pgid 2>/dev/null || ! kill -0 -- -$pgid 2>/dev/null; }}", timeout=60)


def _lsusb_has_board(guest: Guest) -> tuple[bool, str]:
    r = guest.run("lsusb -d 03eb:", timeout=60, check=False)
    return r.returncode == 0 and "03eb:" in r.stdout, r.stdout.strip()


def update_board_firmware(guest: Guest, appimage: Path, *, force: bool) -> subprocess.CompletedProcess:
    """Run the AppImage's `labrador-cli update-firmware` and return what it did. It leaves a board that
    reports the release's version alone, unless `force`. As root, so that it needn't wait for udev to
    let a user open the bootloader (FINDINGS.md, 2026-11-29)."""
    guest.put(appimage, appimage.name)
    return guest.run(f"chmod +x ~/{appimage.name} && sudo ~/{appimage.name} cli update-firmware{' --force' if force else ''}",
                     timeout=600, check=False)


def _target_id(kind: str, platform: LinuxPlatform) -> str:
    # The x86_64 targets keep the ids they had before there was another architecture.
    arch = platform.image.arch
    return f"linux-{kind}" if arch == "x86_64" else f"linux-{kind}-{arch}"


class LinuxDebTarget:
    def __init__(self, platform: LinuxPlatform):
        self.platform = platform
        self.id = _target_id("deb", platform)
        self.asset_name = f"Labrador-for-Linux-{platform.image.arch}.deb"

    def install(self, guest: Guest, asset: Path, signed: bool, checks: Checks, log_to: Path, snap) -> Installed:
        ok, usb = _lsusb_has_board(guest)
        checks.require("board_visible", "Board visible to the guest over USB passthrough", ok, usb)
        guest.put(asset, f"{STAGE}/{asset.name}")
        pkg = guest.run(f"dpkg-deb -f ~/{STAGE}/{asset.name} Package Version", timeout=60).stdout.strip()
        r = guest.run(f"sudo DEBIAN_FRONTEND=noninteractive apt-get install -y ~/{STAGE}/{asset.name}",
                      timeout=900, check=False, log_to=log_to)
        checks.require("apt_install", f"apt installs the .deb ({pkg.replace(chr(10), ' ')})", r.returncode == 0,
                       f"apt-get exit {r.returncode}: {r.stderr.strip()[-400:]}")
        for path in ("/usr/bin/labrador", "/usr/bin/labrador-cli"):
            r = guest.run(f"test -x {path}", timeout=60, check=False)
            checks.require(f"file{path.replace('/', '.')}", f"{path} installed and executable", r.returncode == 0)
        r = guest.run("ls /usr/lib/udev/rules.d/69-labrador.rules /lib/udev/rules.d/69-labrador.rules "
                      "/etc/udev/rules.d/69-labrador.rules 2>/dev/null", timeout=60, check=False)
        checks.record("udev_rule", "udev rule 69-labrador.rules installed", bool(r.stdout.strip()), r.stdout.strip())
        r = guest.run("grep -l -i labrador /usr/share/applications/*.desktop", timeout=60, check=False)
        checks.record("desktop_entry", "Desktop menu entry installed", r.returncode == 0, r.stdout.strip())
        # The rule must make the board usable without root.
        r = guest.run("for d in $(lsusb -d 03eb: | awk '{print \"/dev/bus/usb/\"$2\"/\"substr($4,1,3)}'); do "
                      "test -r $d -a -w $d && echo \"$d rw\" || echo \"$d NOT rw for $(id -un)\"; done",
                      timeout=60, check=False)
        checks.record("usb_permissions", "Board's device node is read/write for a normal user",
                      "NOT" not in r.stdout and "rw" in r.stdout, r.stdout.strip())
        package = guest.run(f"dpkg-deb -f ~/{STAGE}/{asset.name} Package", timeout=60).stdout.strip()
        self._check_dependency_closure(guest, package, checks, log_to)
        r = guest.run("labrador-cli --help", timeout=60, check=False, log_to=log_to)
        checks.require("cli_runs", "labrador-cli --help runs", r.returncode == 0, r.stderr.strip()[-300:])
        return Installed(labrador="/usr/bin/labrador", labrador_cli="/usr/bin/labrador-cli")

    def _check_dependency_closure(self, guest: Guest, package: str, checks: Checks, log_to: Path) -> None:
        """Every shared library the installed binaries load must come from a package the .deb
        depends on (directly or transitively). Otherwise the app only works on machines that
        happen to have that package, whatever this image contains."""
        closure = guest.run(
            f"apt-cache depends --recurse --no-recommends --no-suggests --no-conflicts --no-breaks "
            f"--no-replaces --no-enhances {shlex.quote(package)} | grep -v '^ ' | sed 's/:any$//' | sort -u",
            timeout=120, log_to=log_to).stdout.split()
        if package not in closure:
            raise RuntimeError(f"apt-cache knows no installed package {package!r}; got {closure[:10]}")
        owners = guest.run(
            "for b in /usr/bin/labrador /usr/bin/labrador-cli; do ldd \"$(readlink -f $b)\"; done "
            "| awk '/=>/ {print $1, $3}' | sort -u | while read name path; do "
            "if [ \"$path\" = not ]; then echo \"$name NOT-FOUND\"; continue; fi; "
            "real=$(readlink -f \"$path\"); "
            "owner=$(dpkg -S \"$real\" 2>/dev/null || dpkg -S \"$path\" 2>/dev/null || dpkg -S \"${real#/usr}\" 2>/dev/null); "
            "echo \"$name ${owner%%:*}\"; done",
            timeout=120, log_to=log_to).stdout.strip().splitlines()
        problems = []
        for line in owners:
            lib, owner = (line.split(maxsplit=1) + [""])[:2]
            if owner == "NOT-FOUND":
                problems.append(f"{lib} is not on the system at all")
            elif owner == "":
                problems.append(f"{lib} belongs to no installed package")
            elif owner != package and owner not in closure:
                problems.append(f"{lib} comes from {owner}, which {package} does not depend on")
        checks.record("dependency_closure",
                      "Every shared library labrador and labrador-cli load comes from a declared dependency",
                      not problems and bool(owners),
                      "; ".join(problems) if problems else f"{len(owners)} libraries, all covered")


class LinuxAppImageTarget:
    def __init__(self, platform: LinuxPlatform):
        self.platform = platform
        self.id = _target_id("appimage", platform)
        self.asset_name = f"Labrador-for-Linux-{platform.image.arch}.AppImage"

    def install(self, guest: Guest, asset: Path, signed: bool, checks: Checks, log_to: Path, snap) -> Installed:
        ok, usb = _lsusb_has_board(guest)
        checks.require("board_visible", "Board visible to the guest over USB passthrough", ok, usb)
        app = f"/home/qa/{STAGE}/{asset.name}"
        cli = f"/home/qa/{STAGE}/bin/labrador-cli"
        guest.put(asset, f"{STAGE}/{asset.name}")
        guest.run(f"chmod +x {app} && mkdir -p ~/{STAGE}/bin && ln -sf {app} {cli}", timeout=60)
        # First run: the AppRun hook installs the udev rule into /run/udev/rules.d.
        r = guest.run(f"{app} cli --help", timeout=120, check=False, log_to=log_to)
        checks.require("cli_runs", "AppImage `cli --help` runs", r.returncode == 0, (r.stdout + r.stderr).strip()[-400:])
        r = guest.run(f"{cli} --help", timeout=120, check=False, log_to=log_to)
        checks.require("cli_symlink_runs", "labrador-cli symlink to the AppImage runs", r.returncode == 0,
                       (r.stdout + r.stderr).strip()[-400:])
        r = guest.run("test -f /run/udev/rules.d/69-labrador.rules", timeout=60, check=False)
        checks.record("udev_rule_first_run", "First run installed the udev rule in /run/udev/rules.d",
                      r.returncode == 0)
        return Installed(labrador=app, labrador_cli=cli)
