"""One QA run: a release × every enabled target, sequentially. Each target gets
a fresh session (a throwaway VM), installs the
release asset the way a user would, then runs the installed app's own QA:

    labrador --auto-qa <out_dir>

which writes <out_dir>/report.json (and screenshots/plots) and exits 0 iff
every test passed. The server merges its install checks into that report."""

from __future__ import annotations

import json
import os
import time
import traceback
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import stop
from .checks import Checks, InstallFailed
from .cli_checks import CliChecks
from .config import PATHS, Config, log
from .platforms import Target
from .platforms.linux import update_board_firmware
from .platforms.registry import platform, targets_for
from .release import Release, fetch_asset, fetch_qa_release, fetch_release, prune_release_cache
from .locks import flock
from .request import RunRequest, Source
from .session import Session, vm_session
from .stop import RunStopped
from .unplug import Unplugger

# The cap on one run of --auto-qa, multiplied by the request's repeat count.
AUTO_QA_TIMEOUT_S = 2 * 3600
# No new progress line for this long means the app has hung: the longest gap between lines
# in any run so far is the 61 s stream soak.
AUTO_QA_STALL_S = 10 * 60
# A build that predates --auto-qa ignores the flag and just opens its window,
# so no progress.log within this long (scaled for slow guests, whose every poll
# can take minutes) means the build doesn't support it.
AUTO_QA_STARTUP_MIN_S = 120
POLL_S = 10
# Once the app has asked for the board to be unplugged, which it does for one test after another.
POLL_REPLUG_S = 2
SCREEN_EVERY_S = 20
# The guest's output is pulled while --auto-qa runs (its report.json is rewritten after
# every test), so a VM that dies mid-run still leaves everything recorded until then.
PULL_EVERY_S = 30
# The release's own labrador-cli, run in a session of the Linux VM (never on the controller, which
# holds the tester's secrets), puts the board on the release's firmware before a run and checks it
# after every target.
BOARD_PLATFORM = "linux"
BOARD_ASSET = "Labrador-for-Linux-x86_64.AppImage"
# The board check after every target (board.firmware_after), counted in a target's planned total.
BOARD_CHECKS = 1
SUITE_KEYS = ("level", "selection", "repeat", "planned")


@dataclass
class Outcome:
    auto_qa_report: dict | None
    exit_code: int | None
    problem: str | None  # why --auto-qa produced no usable report
    install_failed: str | None = None
    stopped: str | None = None  # the run was asked to stop during this target: what happened


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    os.chmod(tmp, 0o644)
    tmp.rename(path)


class Run:
    def __init__(self, cfg: Config, request: RunRequest, release: Release, targets: list[Target]):
        self.cfg = cfg
        self.request = request
        self.release = release
        self.targets = targets
        self.id = f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{release.commit[:7]}"
        self.dir = PATHS.results / self.id
        self.dir.mkdir(parents=True)
        os.chmod(self.dir, 0o755)
        self.summary: dict[str, Any] = {
            "schema_version": 2,
            "run_id": self.id,
            "status": "running",
            "result": None,
            "started_at": now_iso(),
            "finished_at": None,
            "release": release.to_json(),
            # null only in runs recorded before requests existed (28 Nov 2026)
            "request": request.to_json(),
            "targets": [
                # progress stays null for a target that never starts
                {"id": t.id, "platform": t.platform.name, "asset": t.asset_name, "status": "pending",
                 "result": None, "counts": None, "progress": None, "message": "", "started_at": None,
                 "finished_at": None, "report": f"{t.id}/report.json"}
                for t in targets
            ],
        }
        self.save()

    def save(self) -> None:
        write_json(self.dir / "run.json", self.summary)
        update_index()

    def entry(self, target: Target) -> dict:
        return next(e for e in self.summary["targets"] if e["id"] == target.id)

    def execute(self) -> None:
        """Test every target in turn. The run's result is pass, fail, or stopped when it was
        asked to stop (SIGTERM): the target it was on is stopped cleanly, and the targets
        after it don't start."""
        log(f"run {self.id}: release {self.release.tag} @ {self.release.commit[:12]}, "
            f"targets {[t.id for t in self.targets]}, {self.request.describe()}")
        from .pause import describe_ran_out, ran_out_or_none  # pause.py imports this module

        try:
            stop.check()
            # Before the first target, not as each one starts: a release published during the run
            # replaces the files behind the rolling tag. A file this release lacks fails its own target.
            for name in sorted({t.asset_name for t in self.targets} & self.release.assets.keys()):
                fetch_asset(self.release, name)
            # Whoever let a pause run out may have left other firmware on the board under the
            # release's version number, so then it is flashed whatever version it reports.
            ran_out = ran_out_or_none(PATHS)
            ok, _, out = self.update_board_firmware(force=ran_out is not None)
            if ok and ran_out is not None:
                PATHS.paused.unlink()
                log(f"{describe_ran_out(ran_out)}. The release's firmware is back on the board")
            if not ok:
                message = f"the board couldn't be put on this release's firmware before the run: {out[-300:]}"
                log(f"run {self.id}: {message}")
                for entry in self.summary["targets"]:
                    entry.update(status="done", result="error", message=message, finished_at=now_iso())
                self.summary.update(status="done", result="fail", finished_at=now_iso())
                self.save()
                return
            for i, target in enumerate(self.targets, 1):
                stop.check()  # a safe point between targets
                entry = self.entry(target)
                entry.update(status="running", started_at=now_iso())
                log(f"[{i}/{len(self.targets)}] {target.id}")
                result, message = self._run_target(target)  # keeps the entry's counts and progress current
                entry.update(status="done", result=result, message=message, finished_at=now_iso())
                self.save()
            # A stop during the last target leaves no target to stop before, and still ends the
            # run as stopped (the first real stop, of a one-target run, was recorded as a fail).
            stop.check()
        except RunStopped:
            for entry in self.summary["targets"]:
                if entry["status"] != "done":
                    entry.update(status="done", result="stopped", finished_at=now_iso(),
                                 message="not started: the run was stopped before this target")
            self.summary.update(status="done", result="stopped", finished_at=now_iso())
            self.save()
            log(f"run {self.id}: STOPPED on request")
            return
        ok = all(e["result"] == "pass" for e in self.summary["targets"])
        self.summary.update(status="done", result="pass" if ok else "fail", finished_at=now_iso())
        self.save()
        log(f"run {self.id}: {self.summary['result'].upper()}")

    def update_board_firmware(self, *, force: bool = False) -> tuple[bool, bool, str]:
        """Run the release's `labrador-cli update-firmware` in a Linux VM of its own. Returns
        (succeeded, the board was already current, output)."""
        asset = fetch_asset(self.release, BOARD_ASSET)
        logs = PATHS.home / "work" / "board-firmware"
        logs.mkdir(parents=True, exist_ok=True)
        with flock(self.cfg.board_lock, "board"), vm_session(self.cfg, platform(BOARD_PLATFORM), logs) as sess:
            r = update_board_firmware(sess.guest, asset, force=force)
        out = (r.stdout + r.stderr).strip()
        log(f"board firmware: {out.splitlines()[-1] if out else '(no output)'} (exit {r.returncode})")
        return r.returncode == 0, "already current" in out, out

    def _run_target(self, target: Target) -> tuple[str, str]:
        """Test one target; returns its result and message."""
        tdir = self.dir / target.id
        (tdir / "logs").mkdir(parents=True)
        live = LiveReport(self, target)
        live.update("starting the VM")
        try:
            outcome = self._run_target_in_session(target, live)
        except RunStopped:
            # at a safe point before the session was ready (waiting for the board or VM lock, or for
            # the VM to boot); the session, if it had begun, has torn itself down
            log(f"{target.id}: stopped on request before its session was ready")
            outcome = Outcome(None, None, None, stopped="stopped on request before the target's session was ready")
        except Exception as e:  # this target broke: record it in its report and carry on with the next target
            message = f"{type(e).__name__}: {e}"
            (tdir / "logs" / "error.txt").write_text(traceback.format_exc())
            log(f"{target.id}: ERROR {message}")
            pulled = tdir / "auto-qa" / "report.json"
            partial = json.loads(pulled.read_text()) if pulled.exists() else None
            held = f"; the report keeps the {len(partial['tests'])} tests recorded before that" if partial else ""
            if stop.requested():  # it broke while being stopped, so the stop is what the target records
                outcome = Outcome(partial, None, None,
                                  stopped=f"stopped on request, and then the cleanup broke: {message}{held}")
            else:
                outcome = Outcome(partial, None, f"the run broke before --auto-qa finished: {message}{held}")

        # A target must leave the board as it found it: a crash mid-flash (QEMU used to abort when
        # the board re-enumerated) would otherwise poison every target after it.
        live.update("checking the board")
        ok, current, out = self.update_board_firmware()
        (tdir / "logs" / "board-firmware-after.log").write_text(out + "\n")
        live.board.record("firmware_after", "The board is still on this release's firmware after the target",
                          ok and current,
                          "" if current else f"it wasn't, so it was reflashed before the next target: {out[-400:]}")

        report = live.finish(auto_qa_report=outcome.auto_qa_report, problem=outcome.problem,
                             stopped=outcome.stopped is not None)
        if outcome.stopped is not None:
            return "stopped", outcome.stopped
        if outcome.install_failed is not None:
            return "fail", outcome.install_failed
        if outcome.problem is not None:
            return "error", outcome.problem
        assert outcome.auto_qa_report is not None
        if (outcome.auto_qa_report["result"] == "pass") != (outcome.exit_code == 0):
            return "error", (f"--auto-qa exit code {outcome.exit_code} disagrees with its "
                             f"report.json result {outcome.auto_qa_report['result']!r}")
        return report["result"], ""

    def _run_target_in_session(self, target: Target, live: LiveReport) -> Outcome:
        platform = target.platform
        tdir = live.dir
        logs = tdir / "logs"
        asset = fetch_asset(self.release, target.asset_name)
        stage = platform.stage_dir()
        with flock(self.cfg.board_lock, "board", on_wait=stop.check), vm_session(self.cfg, platform, logs) as sess:
            screens = Screens(tdir / "vm-screens")  # timestamps count from the session being ready
            guest = sess.guest
            output = OutputPull(guest, platform, tdir)
            unplugger = None if sess.unplug is None else Unplugger(guest, platform, sess.unplug)
            app_started = False
            stopped_while = None
            try:
                # SIGTERM may interrupt any of this; the session's teardown is still to come.
                with stop.interruptible():
                    screens.take(sess, "session ready")
                    live.update("installing")
                    guest.run(platform.mkdir_stage_cmd(), timeout=platform.command_timeout_s)
                    try:
                        installed = target.install(guest, asset, self.release.signed, live.install, logs / "install.log",
                                                   lambda caption: screens.take(sess, caption))
                    except InstallFailed as e:
                        screens.take(sess, "install failed")
                        return Outcome(None, None, f"--auto-qa not run: {e}", install_failed=str(e))
                    screens.take(sess, "installed")
                    live.update("checking labrador-cli")
                    CliChecks(guest, platform, installed.labrador_cli, live.install, logs / "install.log").run_all()
                    live.update("running --auto-qa")

                    argv = auto_qa_argv(installed.labrador, platform.abs_path("out"), self.request)
                    (logs / "auto-qa.argv").write_text(json.dumps(argv) + "\n")
                    if unplugger is not None:
                        unplugger.offer()
                    platform.start_auto_qa(guest, argv)
                    app_started = True
                    outcome, exit_code, last_progress = self._watch(target, sess, screens, live, output, unplugger)
            except RunStopped:
                stopped_while = live.phase
                log(f"{target.id}: stopped on request while {stopped_while}")
                if app_started:
                    platform.stop_auto_qa(guest)
                outcome, exit_code, last_progress = "stopped", None, live.line
            screens.take(sess, f"--auto-qa {outcome}" + (f" (exit {exit_code})" if exit_code is not None else ""))
            live.update("collecting the output")

            if guest.run(platform.file_exists_cmd(platform.abs_path("auto-qa.log")), timeout=platform.command_timeout_s,
                         check=False).returncode == 0:
                guest.get(f"{stage}/auto-qa.log", logs / "auto-qa.log")
            have_progress = guest.run(platform.file_exists_cmd(platform.abs_path("out", "progress.log")),
                                      timeout=platform.command_timeout_s, check=False).returncode == 0
            if have_progress:
                output.pull()
            have_report = (tdir / "auto-qa" / "report.json").exists()

        report = json.loads((tdir / "auto-qa" / "report.json").read_text()) if have_report else None
        if stopped_while is not None:
            held = f"; the report keeps the {len(report['tests'])} tests the app recorded before that" if report else ""
            return Outcome(report, None, None, stopped=f"stopped on request while {stopped_while}{held}")
        options = self.request.auto_qa_args()
        if outcome == "exited" and exit_code == 2 and options and not have_progress:
            problem = options_refused(options, (logs / "auto-qa.log").read_text())
        elif outcome == "never started":
            problem = ("this build doesn't support --auto-qa: it wrote no progress.log in time "
                       "(builds before --auto-qa ignore the flag and just open their window)")
        elif outcome == "timed out":
            problem = f"--auto-qa did not finish within {self.auto_qa_timeout_s / 3600:.0f} h"
        elif outcome == "stalled":
            problem = (f"--auto-qa made no progress for {AUTO_QA_STALL_S / 60:.0f} min, so it was stopped; "
                       f"its last progress line was {last_progress!r}")
        elif not have_report:
            problem = f"--auto-qa exited {exit_code} without writing report.json"
        else:
            problem = None
        if problem is None and report is not None and not report_complete(report):
            problem = f"--auto-qa exited {exit_code} before finishing; its report holds {len(report['tests'])} tests"
        if problem is None and report is not None:
            differences = report_differences(self.request, report)
            if differences:
                problem = "the app's report doesn't match what the run asked for: " + "; ".join(differences)
        return Outcome(report, exit_code, problem)

    @property
    def auto_qa_timeout_s(self) -> float:
        return AUTO_QA_TIMEOUT_S * self.request.repeat

    def _watch(self, target: Target, sess: Session, screens: "Screens", live: LiveReport,
               output: "OutputPull", unplugger: Unplugger | None) -> tuple[str, int | None, str]:
        """Follow --auto-qa until it exits. Returns (outcome, exit code, last progress line), the
        outcome being "exited" (with its code), "never started", "stalled" or "timed out"."""
        platform = target.platform
        guest = sess.guest
        progress = platform.abs_path("out", "progress.log")
        startup_s = max(AUTO_QA_STARTUP_MIN_S, 2 * platform.command_timeout_s)
        t0 = time.monotonic()
        last_pull = 0.0
        last_screen = 0.0
        last_tail = ""
        last_change = t0
        started = False
        while True:
            if not sess.alive():
                raise RuntimeError(f"{target.id}: the VM exited while --auto-qa was running")
            code = platform.exit_code_or_none(guest)
            if code is not None:
                log(f"{target.id}: --auto-qa exited {code} after {time.monotonic() - t0:.0f}s")
                return "exited", code, last_tail
            tail = platform.last_line(guest, progress)
            now = time.monotonic()
            if tail:
                started = True
                if tail != last_tail:
                    log(f"{target.id}: {tail[:200]}")
                    last_tail = tail
                    last_change = now
            if started and now - last_pull >= PULL_EVERY_S:
                # Keep a copy outside the guest: if the VM dies, its disk goes with it.
                output.pull()
                live.update(line=last_tail)
                last_pull = now
            if now - last_screen >= SCREEN_EVERY_S:
                screens.take(sess, tail[:200])
                last_screen = now
            if not started and now - t0 > startup_s:
                log(f"{target.id}: no progress.log after {startup_s:.0f}s; this build lacks --auto-qa")
                screens.take(sess, "no --auto-qa progress; stopping the app")
                platform.stop_auto_qa(guest)
                return "never started", None, last_tail
            if started and now - last_change > AUTO_QA_STALL_S:
                log(f"{target.id}: no progress for {now - last_change:.0f}s after {last_tail[:120]!r}; stopping it")
                screens.take(sess, f"--auto-qa stalled; stopping the app: {last_tail[:160]}")
                platform.stop_auto_qa(guest)
                return "stalled", None, last_tail
            if now - t0 > self.auto_qa_timeout_s:
                log(f"{target.id}: --auto-qa timed out; stopping it")
                platform.stop_auto_qa(guest)
                return "timed out", None, last_tail
            if unplugger is not None:
                unplugger.serve()
            time.sleep(POLL_REPLUG_S if unplugger is not None and unplugger.served else POLL_S)


def auto_qa_argv(labrador: str, out_dir: str, request: RunRequest) -> list[str]:
    """The app's command line. The default request adds nothing, so a release is tested with
    exactly `labrador --auto-qa <out_dir>`, which builds from before the options understand."""
    return [labrador, "--auto-qa", out_dir] + request.auto_qa_args()


def options_refused(options: list[str], app_log: str) -> str:
    """The problem to record when --auto-qa exited 2 without starting: a usage error, which the
    app prints on stderr before it creates anything (the contract's section 1). Builds from
    before the suite options print "unknown option"; newer ones name the value they refused."""
    lines = app_log.strip().splitlines()
    last = lines[-1] if lines else ""
    if "unknown option" in last:
        return (f"this build does not support the suite options {' '.join(options)}: --auto-qa exited 2, "
                f"and its log ends {last!r}")
    return f"--auto-qa refused the options {' '.join(options)} and exited 2; its log ends {last!r}"


def report_complete(report: dict) -> bool:
    """Whether --auto-qa finished writing this report. Schema 1 (releases up to 4d60d71)
    writes report.json once, at the end; schemas 2 and 3 rewrite it after every test and say."""
    version = report["schema_version"]
    if version == 1:
        return True
    if version in (2, 3):
        return report["complete"]
    raise ValueError(f"unsupported --auto-qa report schema_version {version}")


def report_differences(request: RunRequest, report: dict) -> list[str]:
    """How the suite the app's report says it ran differs from the one the request asked for
    (empty when they agree). Only a request that added options is checked: the default
    request passes none, and builds from before schema 3 can't say what they ran."""
    if not request.auto_qa_args():
        return []
    version = report["schema_version"]
    if version < 3:
        return [f"it is a schema {version} report, from a build older than the suite options, "
                f"so it can't show that it ran {request.describe()}"]
    asked = {"level": request.level, "selection": None if request.tests is None else list(request.tests),
             "repeat": request.repeat}
    return [f"{key} is {report[key]!r} where the request asked for {value!r}"
            for key, value in asked.items() if report[key] != value]


def parse_listing(text: str) -> dict[str, str]:
    """What a platform's snapshot_out_cmd printed, as {path under out-pull: "size mtime"}."""
    listed = {}
    for line in text.replace("\r", "").splitlines():
        if not line.strip():
            continue
        fields = line.split(" ", 2)
        if len(fields) != 3:
            raise ValueError(f"the guest's listing of its output directory has the line {line!r}, which is not "
                             "a size, a modification time and a path")
        size, mtime, name = fields
        name = name.removeprefix("./")
        parts = name.split("/")
        if not name or name.startswith("/") or "\\" in name or any(p in ("", ".", "..") for p in parts):
            raise ValueError(f"the guest listed an output file with the path {name!r}")
        listed[name] = f"{size} {mtime}"
    return listed


class OutputPull:
    """Keeps <target>/auto-qa a copy of the guest's --auto-qa output directory, fetching at each
    pull only the files that are new or have changed since the last one.

    The app rewrites report.json through report.json.tmp and a rename after every test, so a
    copy of the live directory fails whenever the .tmp it listed is gone a moment later (three
    tries in a row lost that race and ended a Windows target on 2026-11-28). The guest first
    copies the directory without its *.tmp files, and the host copies from that.

    Until 2026-11-29 every pull copied the whole directory and swapped it for the last copy:
    by the stream soaks, 150 to 250 files and up to 21 MB every 30 s. Each swap handed
    Spotlight that many new files under the results directory, and it indexed them at about
    190% of this two-core host's CPU for several seconds at a time, beside a VM that needs
    most of the rest; the guest's USB stream lost frames in those moments (FINDINGS.md)."""

    def __init__(self, guest, platform, tdir: Path):
        self.guest, self.platform, self.dir = guest, platform, tdir / "auto-qa"
        self.have: dict[str, str] = {}

    def pull(self) -> None:
        listed = parse_listing(self.guest.run(self.platform.snapshot_out_cmd(),
                                              timeout=self.platform.command_timeout_s).stdout)
        # A pull happens only once the app has written its progress log, so a listing without
        # it is a listing that went wrong, and must not be taken for a directory emptied.
        if "progress.log" not in listed:
            raise RuntimeError(f"{self.guest.name}: the listing of the --auto-qa output directory has no "
                               f"progress.log among its {len(listed)} files")
        # report.json last: it names the other files, so they are there when it is.
        changed = sorted((name for name, stamp in listed.items() if self.have.get(name) != stamp),
                         key=lambda name: (name == "report.json", name))
        if changed:
            self.guest.get_files(f"{self.platform.stage_dir()}/out-pull", changed, self.dir)
        for name in self.have.keys() - listed.keys():
            (self.dir / name).unlink()
        self.have = listed


def counts_of(tests: list[dict]) -> dict:
    counts = {"pass": 0, "fail": 0, "skip": 0, "error": 0}
    for t in tests:
        counts[t["status"]] += 1
    return counts


class LiveReport:
    """A target's merged report, <target>/report.json, rewritten while the target runs so that
    the results site can show how far it has got: once it starts, once its session is ready,
    after the install checks, after every pull of the app's output, and at the end. The run's
    run.json entry for the target gets the same counts and progress after every write, so
    the run page and the runs list never need to open the report."""

    def __init__(self, run: Run, target: Target):
        self.run = run
        self.target = target
        self.dir = run.dir / target.id
        self.install = Checks("install")
        self.board = Checks("board")
        self.phase = ""
        self.line = ""  # the app's latest progress line

    def update(self, phase: str | None = None, *, line: str | None = None) -> None:
        """Rewrite the unfinished report with the app's report as it was last pulled."""
        if phase is not None:
            self.phase = phase
        if line is not None:
            self.line = line
        pulled = self.dir / "auto-qa" / "report.json"  # absent until the first pull
        self._publish(write_target_report(
            self.dir, self.target, self.install, self.board, problem=None, complete=False,
            auto_qa_report=json.loads(pulled.read_text()) if pulled.exists() else None,
            phase=self.phase, line=self.line))

    def finish(self, *, auto_qa_report: dict | None, problem: str | None, stopped: bool) -> dict:
        report = write_target_report(self.dir, self.target, self.install, self.board, auto_qa_report=auto_qa_report,
                                     problem=problem, complete=True, stopped=stopped,
                                     phase="stopped" if stopped else "finished", line=self.line)
        self._publish(report)
        return report

    def _publish(self, report: dict) -> None:
        self.run.entry(self.target).update(counts=report["counts"], progress=report["progress"])
        self.run.save()


def write_target_report(tdir: Path, target: Target, install: Checks, board: Checks, *,
                        auto_qa_report: dict | None, problem: str | None, complete: bool, phase: str,
                        line: str, stopped: bool = False) -> dict:
    """Merge the server's checks and the app's --auto-qa report into <target>/report.json.
    An unfinished report (complete false) has no result yet, and a finished one of a target
    that was stopped has the result "stopped". Its progress counts every
    result so far against the planned total: the install checks, the app's planned tests
    and the board check after the target. Builds from before schema 3 report no plan, so
    for them the total is null."""
    tests = install.items + board.items
    screenshots: list[dict] = []
    planned = None
    if auto_qa_report is not None:
        report_complete(auto_qa_report)  # validates the schema version
        if auto_qa_report["schema_version"] >= 3:
            planned = auto_qa_report["planned"]
        for t in auto_qa_report["tests"]:
            t = dict(t)
            t["artifacts"] = [dict(a, path=f"auto-qa/{a['path']}") for a in t["artifacts"]]
            tests.append(t)
        screenshots = [dict(s, path=f"auto-qa/{s['path']}") for s in auto_qa_report["screenshots"]]
    if problem is not None:
        # a session that broke early may have left either log behind or neither
        logs = [{"path": "logs/auto-qa.log", "kind": "log", "caption": "app stdout/stderr"},
                {"path": "auto-qa/progress.log", "kind": "log", "caption": "--auto-qa progress"}]
        tests.append({"id": "auto_qa.run", "group": "auto_qa", "title": "labrador --auto-qa ran to completion",
                      "status": "error", "duration_s": 0, "message": problem, "measurements": [],
                      "artifacts": [a for a in logs if (tdir / a["path"]).is_file()]})
    counts = counts_of(tests)
    report = {
        "schema_version": 2,
        "target": target.id,
        "platform": target.platform.name,
        "asset": target.asset_name,
        "complete": complete,
        "result": (None if not complete else "stopped" if stopped
                   else "pass" if counts["fail"] == 0 and counts["error"] == 0 else "fail"),
        "counts": counts,
        "progress": {"phase": phase, "done": len(tests),
                     "total": None if planned is None else len(install.items) + len(planned) + BOARD_CHECKS,
                     "line": line, "updated_at": now_iso()},
        "auto_qa": None if auto_qa_report is None else auto_qa_summary(auto_qa_report),
        "tests": tests,
        "screenshots": screenshots,
        "vm_screens": "vm-screens/index.json",
    }
    write_json(tdir / "report.json", report)
    return report


def auto_qa_summary(app: dict) -> dict:
    """What the merged report keeps of the app's own report besides its tests and screenshots.
    The suite fields (level, selection, repeat, planned) are null for builds from before
    schema 3, which ran their one fixed suite."""
    summary = {k: app[k] for k in ("suite", "app", "platform", "started_at", "finished_at", "result")}
    if app["schema_version"] >= 3:
        return summary | {k: app[k] for k in SUITE_KEYS}
    return summary | dict.fromkeys(SUITE_KEYS)


class Screens:
    """Host-side screendumps of the guest display, captioned with --auto-qa's latest progress line."""

    def __init__(self, d: Path):
        self.dir = d
        self.items: list[dict] = []
        self.t0 = time.monotonic()
        d.mkdir(parents=True, exist_ok=True)

    def take(self, sess: Session, caption: str) -> None:
        if not sess.alive():
            return
        name = f"{len(self.items):04d}.png"
        sess.screendump(self.dir / name)
        self.items.append({"path": f"vm-screens/{name}", "t_s": round(time.monotonic() - self.t0, 1),
                           "caption": caption})
        write_json(self.dir / "index.json", {"screens": self.items})


def close_abandoned_runs() -> None:
    """Finish the record of any run whose process ended without finishing it (a reboot, a
    power cut, a killed `qa run`), which would otherwise show as running for good. Only the
    holder of the run lock writes runs, so call this holding it: every run still marked as
    running then is one nobody is going to finish, and a state/running.json was left by a
    process that died (a live run removes its own)."""
    if PATHS.running.exists():
        log(f"removing {PATHS.running}, left by a run whose process died")
        PATHS.running.unlink()
    for f in sorted(PATHS.results.glob("*/run.json")):
        summary = json.loads(f.read_text())
        if summary["status"] == "done":
            continue
        last_write = max(p.stat().st_mtime for p in f.parent.rglob("*"))
        stopped = datetime.fromtimestamp(last_write, UTC).isoformat(timespec="seconds")
        message = (f"the tester stopped during this run (its last write was at {stopped}) and never finished "
                   "this target; whatever it recorded before then is kept")
        for entry in summary["targets"]:
            if entry["status"] != "done":
                report_path = f.parent / entry["id"] / "report.json"
                if report_path.exists():  # the target had started
                    report = json.loads(report_path.read_text())
                    report.update(complete=True, result="error",
                                  progress=report["progress"] | {"phase": "abandoned", "updated_at": stopped})
                    write_json(report_path, report)
                    entry["progress"] = report["progress"]
                entry.update(status="done", result="error", message=message, finished_at=stopped)
        summary.update(status="done", result="fail", finished_at=stopped)
        write_json(f, summary)
        log(f"run {summary['run_id']}: closed, abandoned since {stopped}")
    update_index()


def resolve_release(cfg: Config, source: Source) -> Release:
    if source.kind == "release":
        return fetch_release(cfg.release_repo, cfg.release_tag if source.ref is None else source.ref)
    if source.kind == "qa-release":
        assert source.ref is not None  # Source requires a branch for a QA release
        return fetch_qa_release(cfg.release_repo, source.ref)
    raise ValueError(f"unknown source kind {source.kind!r}")


def run_release(cfg: Config, request: RunRequest) -> Run:
    """Test what the request asks for. The release is looked up once the run lock is held, so a
    request that waited behind another run tests the build that is current when it starts.
    Raises RunStopped if it is asked to stop before the run starts (waiting for the lock or
    looking up the release), in which case nothing is recorded."""
    targets = targets_for(cfg, None if request.targets is None else list(request.targets))
    with flock(PATHS.run_lock, "run", on_wait=stop.check):
        stop.check()
        close_abandoned_runs()
        prune_release_cache()
        release = resolve_release(cfg, request.source)
        stop.check()
        run = Run(cfg, request, release, targets)
        # Which process to signal to stop this run (`qa stop`, the dispatcher). Only valid while
        # the run lock is held: a process that dies leaves the file, and the lock goes with it.
        write_json(PATHS.running, {"run_id": run.id, "pid": os.getpid()})
        try:
            run.execute()
        finally:
            PATHS.running.unlink()
        return run


def update_index() -> None:
    runs = []
    for d in sorted(PATHS.results.iterdir(), reverse=True):
        f = d / "run.json"
        if d.is_dir() and f.exists():
            runs.append(index_entry(json.loads(f.read_text())))
    write_json(PATHS.results / "index.json", {"runs": runs})


def index_entry(s: dict) -> dict:
    """A run's line in index.json: what the runs list shows without opening its run.json.
    `full_suite` and `suite` are null for runs recorded before requests existed."""
    request = None if s["request"] is None else RunRequest.from_json(s["request"])
    return ({k: s[k] for k in ("run_id", "status", "result", "started_at", "finished_at")} |
            {"commit": s["release"]["commit"], "tag": s["release"]["tag"],
             "full_suite": None if request is None else request.full_suite,
             "suite": None if request is None else request.describe(),
             "targets": [{k: t[k] for k in ("id", "status", "result", "counts", "progress")} for t in s["targets"]]})
