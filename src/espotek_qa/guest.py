"""SSH/SCP into a guest: a VM on Fusion's NAT network, or the qamac account on 127.0.0.1."""

from __future__ import annotations

import base64
import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from . import stop
from .config import PATHS, log


def make_public(path: Path) -> None:
    """Directories 755 and files 644, for `path` and everything under it."""
    if path.is_dir():
        path.chmod(0o755)
        for root, dirs, files in os.walk(path):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o755)
            for f in files:
                os.chmod(os.path.join(root, f), 0o644)
    else:
        path.chmod(0o644)


def powershell_command(script: str) -> str:
    """A command line that runs a PowerShell script in a Windows guest, whatever sshd's default
    shell is. -EncodedCommand (base64 of UTF-16LE) needs no quoting through cmd.exe, and
    -InputFormat None stops PowerShell 2.0 (Windows 7) waiting for stdin to close. Progress
    records are off: with its output redirected, PowerShell 5 writes them to stderr as CLIXML."""
    script = "$ProgressPreference = 'SilentlyContinue'\n" + script
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    return ("powershell -NoProfile -NonInteractive -InputFormat None -ExecutionPolicy Bypass "
            f"-EncodedCommand {encoded}")


@dataclass(frozen=True)
class Guest:
    name: str
    host: str
    port: int = 22
    user: str = "qa"
    # Windows guests take PowerShell, which the host starts explicitly (powershell_command):
    # sshd's default shell there is cmd.exe, because with Windows 7's PowerShell 2.0 as the
    # default shell sshd's SFTP subsystem and legacy scp both hung (FINDINGS.md).
    powershell: bool = False

    def _opts(self) -> list[str]:
        return [
            "-i", str(PATHS.ssh_key),
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "LogLevel=ERROR",
            "-o", "BatchMode=yes",
            # The TCP connect and the whole ssh handshake. A Windows guest busy with the app's
            # hardware tests once took over 10 s to send its banner, and that one failed status
            # poll ended the target (run 20261127-232039, windows11). Windows commands allow
            # 300 s, so a slow handshake now falls inside the time they already allow a busy
            # guest; responds() gives up after 30 s, which counts as no answer.
            "-o", "ConnectTimeout=60",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=8",
        ]

    def ssh_argv(self, command: str) -> list[str]:
        if self.powershell:
            command = powershell_command(command)
        return ["ssh", *self._opts(), "-p", str(self.port), f"{self.user}@{self.host}", command]

    def interactive_argv(self) -> list[str]:
        return ["ssh", *self._opts(), "-t", "-p", str(self.port), f"{self.user}@{self.host}"]

    def run(self, command: str, *, timeout: float, check: bool = True, log_to: Path | None = None) -> subprocess.CompletedProcess:
        """Run a command in the guest. Output goes to log_to when given (and is returned)."""
        # No command reads stdin, and PowerShell 2.0 waits for it to close before exiting.
        proc = subprocess.run(self.ssh_argv(command), stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=timeout)
        if log_to is not None:
            with log_to.open("a") as f:
                f.write(f"$ {command}\n{proc.stdout}{proc.stderr}[exit {proc.returncode}]\n")
        if check and proc.returncode != 0:
            raise RuntimeError(
                f"{self.name}: `{command}` exited {proc.returncode}\nstdout: {proc.stdout[-3000:]}\nstderr: {proc.stderr[-3000:]}"
            )
        return proc

    def put(self, local: Path, remote: str, *, timeout: float = 1800) -> None:
        subprocess.run(
            ["scp", *self._opts(), "-q", "-r", "-P", str(self.port), str(local), f"{self.user}@{self.host}:{remote}"],
            check=True, timeout=timeout,
        )

    def get(self, remote: str, local: Path, *, timeout: float = 1800) -> None:
        """Copy a file or directory out of the guest into the results. scp gives the copies
        the modes the guest reports, and Windows' sshd reports 600 for files and 700 for
        directories, which the results site (account `qaweb`) can't read; so everything
        copied is made readable by every account."""
        local.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["scp", *self._opts(), "-q", "-r", "-P", str(self.port), f"{self.user}@{self.host}:{remote}", str(local)],
            check=True, timeout=timeout,
        )
        make_public(local)

    def get_files(self, remote_dir: str, names: list[str], local_dir: Path, *, timeout: float = 1800) -> None:
        """Copy the named files (paths under remote_dir, forward slashes) to the same paths
        under local_dir, over one sftp connection. Each arrives under a temporary name and is
        renamed into place, so nothing reading local_dir sees half a file; like get(), the
        copies are made readable by every account."""
        for name in names:
            if '"' in name or "\n" in name or "\\" in name:
                raise ValueError(f"{self.name}: can't fetch a file named {name!r}")
            (local_dir / name).parent.mkdir(parents=True, exist_ok=True)
        batch = "".join(f'get "{remote_dir}/{name}" "{local_dir / name}.part"\n' for name in names)
        proc = subprocess.run(["sftp", *self._opts(), "-q", "-P", str(self.port), "-b", "-", f"{self.user}@{self.host}"],
                              input=batch, capture_output=True, text=True, timeout=timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"{self.name}: fetching {len(names)} files from {remote_dir} failed "
                               f"(sftp exited {proc.returncode}): {proc.stderr[-2000:]}")
        for name in names:
            os.replace(f"{local_dir / name}.part", local_dir / name)
        make_public(local_dir)

    def responds(self) -> bool:
        """Whether sshd in the guest answers. A guest that is up but too busy to finish the
        handshake shows up as a hang rather than a refusal, which counts as no."""
        try:
            proc = subprocess.run(self.ssh_argv("echo ok"), stdin=subprocess.DEVNULL, capture_output=True,
                                  text=True, timeout=30)
        except subprocess.TimeoutExpired:
            return False
        return proc.returncode == 0 and "ok" in proc.stdout

    def wait_ssh(self, timeout: float, *, alive=None) -> None:
        """Poll until the guest's sshd answers. `alive()` lets the caller abort if the VM died."""
        deadline = time.monotonic() + timeout
        start = time.monotonic()
        last_report = 0.0
        while True:
            if self.responds():
                log(f"{self.name}: ssh up after {time.monotonic() - start:.0f}s")
                return
            if alive is not None and not alive():
                raise RuntimeError(f"{self.name}: VM exited while waiting for ssh")
            stop.check()  # a safe point: the session that booted the guest tears it down
            now = time.monotonic()
            if now > deadline:
                raise TimeoutError(f"{self.name}: no ssh after {timeout:.0f}s")
            if now - last_report > 30:
                log(f"{self.name}: waiting for ssh ({now - start:.0f}s)")
                last_report = now
            time.sleep(5)
