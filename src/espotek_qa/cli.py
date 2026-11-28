"""`qa`: the QA tester's command line."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .config import PATHS, load_config, log

# `qa run` and `qa poll` exit with this when a stop request (SIGTERM) stopped them, as a shell
# reports a process that SIGTERM ended.
EXIT_STOPPED = 128 + 15


def add_request_options(p: argparse.ArgumentParser) -> None:
    """The options that make up a RunRequest, shared by `qa run` and `qa queue add`."""
    from .platforms.registry import TARGETS
    from .request import LEVELS, MAX_REPEAT

    source = p.add_mutually_exclusive_group()
    source.add_argument("--tag", help="release tag (default from config.toml)")
    source.add_argument("--qa-release", metavar="BRANCH",
                        help="test the newest successful QA Release run on this branch (e.g. qa/pr470-472) instead "
                             "of a published release; needs secrets/github-token")
    p.add_argument("--targets", help=f"comma-separated target ids, of {', '.join(TARGETS)} "
                                     "(default: every target on a platform config.toml enables)")
    p.add_argument("--level", default="standard", help=f"the app's suite level, one of {', '.join(LEVELS)} "
                                                       "(default standard)")
    p.add_argument("--tests", help="comma-separated test ids, dotted prefixes (hw.gain) or globs (*_831hz); "
                                   "default every test of the level")
    p.add_argument("--repeat", type=int, default=1,
                   help=f"run the selected tests this many times in one session, 1 to {MAX_REPEAT} (default 1)")


def request_from_args(p: argparse.ArgumentParser, args: argparse.Namespace, origin: str):
    """The RunRequest the options describe. A bad value is a usage error (exit 2)."""
    from .request import RunRequest, Source, parse_tests

    try:
        source = Source("qa-release", args.qa_release) if args.qa_release is not None else Source("release", args.tag)
        return RunRequest(source,
                          targets=None if args.targets is None else tuple(args.targets.split(",")),
                          level=args.level,
                          tests=None if args.tests is None else parse_tests(args.tests),
                          repeat=args.repeat, origin=origin)
    except ValueError as e:
        p.error(str(e))


def cmd_run(args: argparse.Namespace) -> int:
    """Exits 0 if the run passed, 1 if it didn't, EXIT_STOPPED if it was stopped. Prints the
    run's directory, unless it was stopped before it started (nothing is recorded then)."""
    from . import stop
    from .runner import run_release

    request = request_from_args(args.parser, args, "cli")
    stop.install()
    try:
        run = run_release(load_config(), request)
    except stop.RunStopped:
        log("stopped on request before the run started; nothing was recorded")
        return EXIT_STOPPED
    print(run.dir, flush=True)
    result = run.summary["result"]
    return 0 if result == "pass" else EXIT_STOPPED if result == "stopped" else 1


def cmd_poll(args: argparse.Namespace) -> int:
    """Test the release if it changed since the last tested one (launchd runs this)."""
    from . import stop
    from .locks import flock
    from .release import fetch_release
    from .request import RunRequest, Source
    from .runner import close_abandoned_runs, run_release, write_json

    cfg = load_config()
    stop.install()
    try:
        with flock(PATHS.run_lock, "run", on_wait=stop.check):
            close_abandoned_runs()
    except stop.RunStopped:
        log("stopped on request while waiting for the run lock")
        return EXIT_STOPPED
    release = fetch_release(cfg.release_repo, cfg.release_tag)
    state_file = PATHS.state / "last_tested.json"
    if state_file.exists() and json.loads(state_file.read_text())["fingerprint"] == release.fingerprint:
        log(f"{release.tag} @ {release.commit[:12]} (fingerprint {release.fingerprint}) already tested")
        return 0
    log(f"new release: {release.tag} @ {release.commit[:12]} (fingerprint {release.fingerprint})")
    # The run fetches the release again once it holds the run lock, so record what it tested.
    try:
        run = run_release(cfg, RunRequest(Source("release", None), origin="poll"))
    except stop.RunStopped:
        log("stopped on request before the run started; the next poll tries again")
        return EXIT_STOPPED
    if run.summary["result"] == "stopped":
        # not recorded as tested, so the next poll tests this release again
        log(f"run {run.id} was stopped; the next poll tests {release.tag} again")
        return EXIT_STOPPED
    PATHS.state.mkdir(parents=True, exist_ok=True)
    write_json(state_file, {"fingerprint": run.release.fingerprint, "commit": run.release.commit, "run_id": run.id,
                            "result": run.summary["result"]})
    return 0


def cmd_vm_build(args: argparse.Namespace) -> int:
    from .platforms.registry import platform

    if args.iso:
        from .platforms.windows import WindowsPlatform, windows_iso_dir

        plat = platform(args.platform)
        if not isinstance(plat, WindowsPlatform):
            raise SystemExit("--iso is only for the Windows platforms")
        src = Path(args.iso).resolve()
        if src.suffix != ".iso":
            raise SystemExit(f"{src.name}: expected Microsoft's {plat.version.label} .iso")
        d = windows_iso_dir(plat.version)
        d.mkdir(parents=True, exist_ok=True)
        for old in d.glob("*.iso"):
            if old.name != src.name:
                log(f"removing the previous ISO {old.name}")
                old.unlink()
        if not (d / src.name).exists():
            log(f"copying {src.name} into {d}")
            shutil.copyfile(src, d / src.name)
    from .fusion import one_vm

    with one_vm():
        platform(args.platform).build_base(load_config(), force=args.force, resume=args.resume)
    return 0


def cmd_vm_shell(args: argparse.Namespace) -> int:
    """Open a fresh session for a platform (board attached) and ssh in; it is discarded on exit."""
    from .platforms.registry import platform
    from .locks import flock

    cfg = load_config()
    p = platform(args.platform)
    logs = PATHS.home / "work" / f"shell-{p.name}-logs"
    logs.mkdir(parents=True, exist_ok=True)
    with flock(cfg.board_lock, "board"), p.session(cfg, logs) as sess:
        argv = sess.guest.ssh_argv(args.command) if args.command else sess.guest.interactive_argv()
        return subprocess.run(argv).returncode


def cmd_platforms(args: argparse.Namespace) -> int:
    from .platforms.registry import platform

    for name in load_config().platforms:
        if not args.images or platform(name).has_image:
            print(name)
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    from .web.app import serve

    serve(Path(args.results_dir), args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="qa", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="test a release now")
    add_request_options(p)
    p.set_defaults(fn=cmd_run, parser=p)

    p = sub.add_parser("poll", help="test the release if it changed since the last run")
    p.set_defaults(fn=cmd_poll)

    vm = sub.add_parser("vm", help="golden VM images").add_subparsers(dest="vmcmd", required=True)
    p = vm.add_parser("build", help="build a platform's golden image")
    p.add_argument("platform")
    p.add_argument("--force", action="store_true", help="rebuild even if it exists")
    p.add_argument("--iso", help="windows10/windows11 only: that Windows ISO, downloaded from Microsoft's page")
    p.add_argument("--resume", action="store_true",
                   help="windows only: Windows is already installed on the building disk; boot it and provision")
    p.set_defaults(fn=cmd_vm_build)
    p = vm.add_parser("shell", help="open a throwaway session with the board attached and ssh in")
    p.add_argument("platform")
    p.add_argument("command", nargs="?", help="run this instead of an interactive shell")
    p.set_defaults(fn=cmd_vm_shell)

    p = sub.add_parser("platforms", help="print the enabled platforms")
    p.add_argument("--images", action="store_true", help="only those that run in a golden VM image")
    p.set_defaults(fn=cmd_platforms)

    p = sub.add_parser("web", help="serve the results site (runs as the qaweb account)")
    p.add_argument("--results-dir", required=True)
    p.add_argument("--port", type=int, required=True, help="listens on 127.0.0.1 only; cloudflared fronts it")
    p.set_defaults(fn=cmd_web)
    return ap


def main() -> None:
    args = build_parser().parse_args()
    sys.exit(args.fn(args))
