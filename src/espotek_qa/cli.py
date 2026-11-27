"""`qa`: the QA tester's command line."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .config import PATHS, load_config, log


def cmd_run(args: argparse.Namespace) -> int:
    from .release import fetch_qa_release, fetch_release
    from .runner import run_release

    cfg = load_config()
    if args.qa_release:
        release = fetch_qa_release(cfg.release_repo, args.qa_release)
    else:
        release = fetch_release(cfg.release_repo, args.tag or cfg.release_tag)
    run = run_release(cfg, release, target_ids=args.targets.split(",") if args.targets else None)
    print(run.dir)
    return 0 if run.summary["result"] == "pass" else 1


def cmd_poll(args: argparse.Namespace) -> int:
    """Test the release if it changed since the last tested one (launchd runs this)."""
    from .locks import flock
    from .release import fetch_release
    from .runner import close_abandoned_runs, run_release, write_json

    cfg = load_config()
    with flock(PATHS.run_lock, "run"):
        close_abandoned_runs()
    release = fetch_release(cfg.release_repo, cfg.release_tag)
    state_file = PATHS.state / "last_tested.json"
    if state_file.exists() and json.loads(state_file.read_text())["fingerprint"] == release.fingerprint:
        log(f"{release.tag} @ {release.commit[:12]} (fingerprint {release.fingerprint}) already tested")
        return 0
    log(f"new release: {release.tag} @ {release.commit[:12]} (fingerprint {release.fingerprint})")
    run = run_release(cfg, release, target_ids=None)
    PATHS.state.mkdir(parents=True, exist_ok=True)
    write_json(state_file, {"fingerprint": release.fingerprint, "commit": release.commit, "run_id": run.id,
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


def main() -> None:
    ap = argparse.ArgumentParser(prog="qa", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="test a release now")
    source = p.add_mutually_exclusive_group()
    source.add_argument("--tag", help="release tag (default from config.toml)")
    source.add_argument("--qa-release", metavar="BRANCH",
                        help="test the newest successful QA Release run on this branch (e.g. qa/pr470-472) instead "
                             "of a published release; needs secrets/github-token")
    from .platforms.registry import TARGETS

    p.add_argument("--targets", help=f"comma-separated target ids, of {', '.join(TARGETS)} "
                                     "(default: every target on a platform config.toml enables)")
    p.set_defaults(fn=cmd_run)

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

    args = ap.parse_args()
    sys.exit(args.fn(args))
