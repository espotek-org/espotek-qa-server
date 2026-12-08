"""macOS target, run natively on the host in a dedicated standard account
(`qamac`), which is the console (auto-login) user so the app has a real
desktop, GPU and USB stack. A macOS VM on an Intel host would cost half the
RAM and still be capped at the host's macOS version, so the account, wiped of
the app and its data before every run, takes the VM's place.

The runner reaches the account over ssh to 127.0.0.1 with the same key it uses
for the VMs. Everything a release's own code does on the host happens in this
account, including the board firmware check before and after every target, and
never in the runner's: the runner's account holds the tester's secrets and can
sudo."""

from __future__ import annotations

import shlex
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ..checks import Checks
from ..config import Config, log
from ..guest import Guest
from ..session import Session
from . import Installed

USER = "qamac"
HOME = f"/Users/{USER}"
# The run's directory in qamac's home. It ends in .noindex so that Spotlight doesn't index the
# captures, plots and screenshots the app writes there while it streams from the board on this
# same machine (FINDINGS.md, 2026-11-29: Spotlight indexing a run's output cost VMs USB frames).
STAGE = "qa-run.noindex"
APP = f"{HOME}/Applications/Labrador.app"
# Where the board firmware check unpacks the release's labrador-cli.
BOARD_STAGE = "qa-board.noindex"

# Everything a previous run (or a user) could have left behind. The first line is best effort.
# The rest clears what a build could leave to run again, and fails the session if either launch
# agent qamac should have, bootstrap.sh's two (one opens Tailscale at login, the other keeps the
# virtual display up), isn't root's any more: a build that rewrote one would run at every login.
# Other launch agents are unloaded and deleted. A leftover process is one whose program, as the
# kernel has it (the first txt in lsof; ps shows argv[0], which a program sets for itself), is
# outside macOS, Tailscale.app and the root-owned virtual display helper: qamac's desktop session
# runs nothing else, so this takes the app, its helpers and any shell or script interpreter (in
# /bin and /usr/bin) a run left running. It is a sweep for what a run leaves behind, not a
# sandbox: a build that sets out to hide in qamac can outlast it.
RESET = (
    "pkill -x labrador; pkill -x labrador-cli; "
    "for v in /Volumes/Labrador*; do [ -d \"$v\" ] && hdiutil detach -force \"$v\" >/dev/null; done; "
    f"rm -rf {APP} ~/{STAGE} ~/{BOARD_STAGE} \"$HOME/Library/Application Support/EspoTek\" "
    "\"$HOME/Library/Saved Application State/\"com.espotek.* $HOME/Library/Preferences/com.espotek.* "
    "$HOME/Library/Caches/com.espotek.*; true\n"
    r"""la=$HOME/Library/LaunchAgents
keep="$la/com.espotek.qa.tailscale.plist $la/com.espotek.qa.display.plist"
for k in $keep; do
  if [ -e "$k" ] && [ "$(stat -f %u "$k")" != 0 ]; then
    echo "$k is no longer owned by root: something running as $USER replaced it" >&2
    exit 1
  fi
done
for p in "$la"/*; do
  [ -e "$p" ] || [ -L "$p" ] || continue
  case " $keep " in *" $p "*) continue ;; esac
  label=$(plutil -extract Label raw "$p" 2>/dev/null) && launchctl print "gui/$(id -u)/$label" >/dev/null 2>&1 &&
    launchctl bootout "gui/$(id -u)/$label"
  rm -rf "$p"
  echo "removed launch agent $p"
done
leftovers=$(lsof -nP -u "$USER" -a -d txt -Fpn | awk -v me=$$ '
  /^p/ { pid = substr($0, 2); first = 1; next }
  /^n/ && first {
    first = 0; exe = substr($0, 2)
    if (pid == me || exe ~ /^\/(System|usr\/libexec|usr\/sbin|Library\/Apple)\// ||
        index(exe, "/Applications/Tailscale.app/") == 1 || exe == "/usr/local/libexec/espotek-qa-display") next
    print pid, exe
  }')
while read -r pid exe; do
  [ -n "$pid" ] || continue
  kill -KILL "$pid" 2>/dev/null && echo "killed leftover process $pid $exe"
done <<EOF
$leftovers
EOF
true"""
)


def update_board_firmware(dmg: Path) -> subprocess.CompletedProcess:
    """Run the DMG's `labrador-cli update-firmware` in the qamac account and return what it
    did. The caller holds the board lock. The CLI runs from a copy of the app, not from the
    mounted DMG, because macOS can hold a volume busy for a while after a program run from it
    exits (diskimage.detach)."""
    g = MacPlatform().guest()
    stage = f"{HOME}/{BOARD_STAGE}"
    g.run(f"rm -rf {stage} && mkdir -p {stage}/mnt", timeout=60)
    g.put(dmg, f"{BOARD_STAGE}/{dmg.name}")
    g.run(f"hdiutil attach -quiet -readonly -nobrowse -mountpoint {stage}/mnt {stage}/{dmg.name} && "
          f"ditto {stage}/mnt/Labrador.app {stage}/Labrador.app && hdiutil detach -quiet {stage}/mnt", timeout=300)
    try:
        return g.run(f"{stage}/Labrador.app/Contents/MacOS/labrador-cli update-firmware", timeout=600, check=False)
    finally:
        # A CLI still running after the timeout is ended with its copy (pkill finds none otherwise).
        g.run(f"pkill -x labrador-cli; rm -rf {stage}", timeout=60)


class MacPlatform:
    name = "macos"
    command_timeout_s = 60.0
    has_image = False  # runs natively in the qamac account
    powershell = False
    boot_timeout_s = 30.0

    def guest(self) -> Guest:
        return Guest(self.name, "127.0.0.1", user=USER)

    def stage_dir(self) -> str:
        return STAGE

    def abs_path(self, *parts: str) -> str:
        return "/".join([f"{HOME}/{STAGE}", *parts])

    def mkdir_stage_cmd(self) -> str:
        return f"rm -rf ~/{STAGE} && mkdir -p ~/{STAGE}"

    def file_exists_cmd(self, path: str) -> str:
        return f"test -f {shlex.quote(path)}"

    def snapshot_out_cmd(self) -> str:
        # BSD find has no -printf; stat's %Fm is the modification time with its fraction.
        return (f"rsync -a --delete --exclude='*.tmp' ~/{STAGE}/out/ ~/{STAGE}/out-pull/ && "
                f"cd ~/{STAGE}/out-pull && find . -type f -exec stat -f '%z %Fm %N' {{}} +")

    def build_base(self, cfg: Config, *, force: bool, resume: bool = False) -> None:
        raise NotImplementedError("macOS runs natively in the qamac account, which bootstrap.sh sets up; "
                                  "there is no image to build")

    @contextmanager
    def session(self, cfg: Config, logs: Path) -> Iterator[Session]:
        g = self.guest()
        g.wait_ssh(self.boot_timeout_s)
        console = g.run("stat -f %Su /dev/console", timeout=30).stdout.strip()
        if console != USER:
            raise RuntimeError(f"macos: the console user is {console!r}, not {USER!r}, so the app would have no "
                               f"desktop; set {USER} as the auto-login user (bootstrap.sh does) and reboot")
        g.run(RESET, timeout=120)
        try:
            yield Session(guest=g, alive=lambda: True, screendump=None)
        finally:
            g.run(RESET, timeout=120, check=False)

    def start_auto_qa(self, guest: Guest, argv: list[str]) -> None:
        cmd = " ".join(shlex.quote(a) for a in argv)
        inner = (f"cd ~/{STAGE} && {cmd} > ~/{STAGE}/auto-qa.log 2>&1; "
                 f"echo $? > ~/{STAGE}/exit_code.tmp && mv ~/{STAGE}/exit_code.tmp ~/{STAGE}/exit_code")
        guest.run(f"nohup sh -c {shlex.quote(inner)} > /dev/null 2>&1 &", timeout=60)

    def exit_code_or_none(self, guest: Guest) -> int | None:
        text = guest.run(f"cat ~/{STAGE}/exit_code 2>/dev/null || true", timeout=60).stdout.strip()
        return int(text) if text else None

    def last_line(self, guest: Guest, path: str) -> str:
        return guest.run(f"tail -n 1 {shlex.quote(path)} 2>/dev/null || true", timeout=60).stdout.strip()

    def stop_auto_qa(self, guest: Guest) -> None:
        guest.run("pkill -x labrador; true", timeout=60, check=False)


class MacTarget:
    id = "macos"
    asset_name = "Labrador-for-macOS.dmg"

    def __init__(self, platform: MacPlatform):
        self.platform = platform

    def install(self, guest: Guest, asset: Path, checks: Checks, log_to: Path, snap) -> Installed:
        r = guest.run("system_profiler SPUSBDataType | grep -A4 -i labrador", timeout=120, check=False)
        checks.require("board_visible", "Board visible on the host's USB bus", "0xba94" in r.stdout.lower()
                       or "0x2fe4" in r.stdout.lower(), r.stdout.strip())
        dmg = f"{HOME}/{STAGE}/{asset.name}"
        guest.put(asset, f"{STAGE}/{asset.name}")
        # Mark it as a browser download so Gatekeeper treats it the way it treats a user's.
        guest.run(f"xattr -w com.apple.quarantine \"0081;$(printf %x $(date +%s));Safari;\" {dmg}", timeout=60)
        # The ticket is stapled to the outermost container, the DMG (Apple's guidance), so a user's
        # Mac can verify it offline; the app copied out of it carries none of its own.
        r = guest.run(f"xcrun stapler validate {dmg}", timeout=300, check=False, log_to=log_to)
        checks.record("stapled", "Notarization ticket is stapled to the DMG", r.returncode == 0,
                      (r.stdout + r.stderr).strip()[-300:])
        mnt = f"{HOME}/{STAGE}/mnt"
        r = guest.run(f"mkdir -p {mnt} && hdiutil attach -nobrowse -readonly -mountpoint {mnt} {dmg}",
                      timeout=300, check=False, log_to=log_to)
        checks.require("dmg_mounts", "DMG mounts", r.returncode == 0, r.stderr.strip()[-300:])
        r = guest.run(f"mkdir -p ~/Applications && ditto {mnt}/Labrador.app {APP} && hdiutil detach {mnt}",
                      timeout=300, check=False, log_to=log_to)
        checks.require("app_copied", "Labrador.app copies out of the DMG into ~/Applications", r.returncode == 0,
                       r.stderr.strip()[-300:])
        r = guest.run(f"codesign --verify --deep --strict --verbose=2 {APP}", timeout=300, check=False, log_to=log_to)
        checks.record("codesign", "Code signature verifies (deep, strict)", r.returncode == 0, r.stderr.strip()[-400:])
        r = guest.run(f"spctl --assess --type execute -vv {APP}", timeout=300, check=False, log_to=log_to)
        checks.record("gatekeeper", "Gatekeeper accepts the downloaded app as notarized", r.returncode == 0
                      and "Notarized Developer ID" in r.stderr, r.stderr.strip()[-400:])
        r = guest.run(f"lipo -archs {APP}/Contents/MacOS/labrador", timeout=60, check=False)
        archs = r.stdout.split()
        checks.record("universal", "labrador is a universal binary (x86_64 and arm64)",
                      "x86_64" in archs and "arm64" in archs, r.stdout.strip())
        r = guest.run(f"test -f {APP}/Contents/MacOS/labrador-cli", timeout=60, check=False)
        checks.require("file.labrador-cli", "Contents/MacOS/labrador-cli present in the bundle", r.returncode == 0)
        # The app flashes the image its own DESIRED_FW_VERSION names; any variant-3 image shows
        # the bundle carries firmware, and the --auto-qa firmware test checks it is the right one.
        r = guest.run(f"cd {APP}/Contents/Resources/assets/firmware && ls labrafirm_*_03.hex", timeout=60, check=False)
        checks.require("file.firmware", "AIO firmware (labrafirm_*_03.hex) present in the bundle",
                       r.returncode == 0 and bool(r.stdout.split()), r.stdout.strip())
        # The user would now click "Open" in Gatekeeper's first-launch dialog; this is the same approval.
        guest.run(f"xattr -dr com.apple.quarantine {APP}", timeout=120)
        cli = f"{APP}/Contents/MacOS/labrador-cli"
        r = guest.run(f"{cli} --help", timeout=60, check=False, log_to=log_to)
        checks.require("cli_runs", "labrador-cli --help runs", r.returncode == 0, r.stderr.strip()[-300:])
        log("macos: installed into ~/Applications")
        return Installed(labrador=f"{APP}/Contents/MacOS/labrador", labrador_cli=cli)
