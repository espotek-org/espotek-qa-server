"""`qa`: the QA tester's command line."""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .config import PATHS, load_config, log
from .stop import EXIT_STOPPED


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


def request_from_json_arg(p: argparse.ArgumentParser, args: argparse.Namespace):
    """The RunRequest `qa dispatch` passes its child as JSON, which replaces the other options."""
    from .request import RunRequest

    if (args.tag, args.qa_release, args.targets, args.tests, args.level, args.repeat) != (
            None, None, None, None, "standard", 1):
        p.error("--request-json takes the whole request; give no other request options with it")
    try:
        return RunRequest.from_json(json.loads(args.request_json))
    except ValueError as e:  # json.JSONDecodeError is a ValueError
        p.error(f"--request-json: {e}")


def cmd_run(args: argparse.Namespace) -> int:
    """Exits 0 if the run passed, 1 if it didn't, EXIT_STOPPED if it was stopped. Prints the
    run's directory, unless it was stopped before it started (nothing is recorded then). A run
    started by hand goes before the queue: it holds the hold lock while it waits for the run in
    progress and while it runs, so the dispatcher starts nothing meanwhile. The dispatcher's
    own child (--request-json) is the queue's run and takes no hold."""
    from contextlib import nullcontext

    from . import locks, stop
    from .pause import describe, describe_ran_out, paused_or_none, ran_out_or_none
    from .runner import run_release

    by_hand = args.request_json is None
    if by_hand:
        request = request_from_args(args.parser, args, "cli")
    else:
        request = request_from_json_arg(args.parser, args)
    stop.install()
    try:
        with locks.flock(PATHS.hold, "hold", on_wait=stop.check) if by_hand else nullcontext():
            paused = paused_or_none(PATHS)
            if by_hand and paused is not None and not args.while_paused:
                raise SystemExit(f"{describe(paused)}. If that is you, add --while-paused.")
            ran_out = ran_out_or_none(PATHS)
            if args.while_paused and ran_out is not None:
                raise SystemExit(f"{describe_ran_out(ran_out)}. `qa resume`, and pause again.")
            run = run_release(load_config(), request)
    except stop.RunStopped:
        log("stopped on request before the run started; nothing was recorded")
        return EXIT_STOPPED
    print(run.dir, flush=True)
    result = run.summary["result"]
    return 0 if result == "pass" else EXIT_STOPPED if result == "stopped" else 1


def cmd_poll(args: argparse.Namespace) -> int:
    """Test the release if it changed since the last tested one (a systemd timer runs this). A new
    release goes ahead of the queue: from the moment the poll finds one until its run has
    ended, the poll holds the hold lock, and the dispatcher starts nothing while it is held.
    A queued run that is already going is not interrupted; the release's run starts when it
    ends."""
    from . import locks, stop
    from .pause import describe, paused_or_none
    from .release import fetch_release
    from .request import RunRequest, Source
    from .runner import close_abandoned_runs, run_release, write_json

    cfg = load_config()
    stop.install()
    # A run that holds the run lock closed the abandoned runs when it started, so the poll doesn't
    # wait for it to end: that would keep the poll from looking for a release for as long as it ran.
    with locks.flock_if_free(PATHS.run_lock) as free:
        if free:
            close_abandoned_runs()
    release = fetch_release(cfg.release_repo, cfg.release_tag)
    state_file = PATHS.state / "last_tested.json"
    if state_file.exists() and json.loads(state_file.read_text())["fingerprint"] == release.fingerprint:
        log(f"{release.tag} @ {release.commit[:12]} (fingerprint {release.fingerprint}) already tested")
        return 0
    log(f"new release: {release.tag} @ {release.commit[:12]} (fingerprint {release.fingerprint}); "
        "nothing starts from the queue until it has been tested")
    # The run fetches the release again once it holds the run lock, so record what it tested.
    try:
        with locks.flock(PATHS.hold, "hold", on_wait=stop.check):
            paused = paused_or_none(PATHS)
            if paused is not None:
                log(f"{describe(paused)}; a poll after `qa resume`, or once the pause runs out, tests the release")
                return 0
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


def cmd_pause(args: argparse.Namespace) -> int:
    from .pause import pause

    try:
        pause(PATHS, args.reason, args.minutes)
    except ValueError as e:
        args.parser.error(str(e))
    return 0


def cmd_extend(args: argparse.Namespace) -> int:
    from .pause import extend

    try:
        extend(PATHS, args.minutes)
    except ValueError as e:
        args.parser.error(str(e))
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    from .pause import resume

    resume(PATHS)
    return 0


def cmd_dispatch(args: argparse.Namespace) -> int:
    """Act on the spool until there is nothing left to do (systemd runs this)."""
    from .dispatch import Dispatcher

    return Dispatcher(PATHS).run()


def cmd_queue_add(args: argparse.Namespace) -> int:
    from . import spool

    request = request_from_args(args.parser, args, "web")  # everything in the queue has origin web
    item_id = spool.new_id()
    spool.write(PATHS.requests, spool.Queue(item_id, request, args.priority))
    print(item_id)
    log(f"sent {item_id} ({request.describe()}, {args.priority} priority) to the dispatcher; "
        "`qa queue list` shows whether it was queued")
    return 0


def cmd_queue_list(args: argparse.Namespace) -> int:
    from . import spool
    from .pause import describe, describe_ran_out, paused_or_none, ran_out_or_none
    from .request import RunRequest

    paused, ran_out = paused_or_none(PATHS), ran_out_or_none(PATHS)
    if paused is not None:
        print(f"PAUSED: {describe(paused)}")
    if ran_out is not None:
        print(f"{describe_ran_out(ran_out)}. The next run flashes the release's firmware first")
    for entry in spool.pending_json(PATHS.requests):
        print(f"(not read yet) {json.dumps(entry)}")
    if not PATHS.queue_view.exists():  # no dispatcher has run yet
        print("the queue is empty")
        return 0
    view = json.loads(PATHS.queue_view.read_text())
    for item in view["items"]:
        what = RunRequest.from_json(item["request"]).describe()
        run = f" run {item['run_id']} {item['result']}" if item["run_id"] else ""
        note = f": {item['message']}" if item["message"] else ""
        print(f"{item['id']}  {item['status']:<9}  {item['priority']:<6}  {what}{run}{note}")
    for a in view["actions"]:
        print(f"{a['at']}  {a['action']} {a['subject']}: {a['status']}, {a['message']}")
    return 0


def cmd_queue_cancel(args: argparse.Namespace) -> int:
    from . import spool

    if not spool.ID.fullmatch(args.id):
        args.parser.error(f"{args.id!r} is not a request id; `qa queue list` shows them")
    spool.write(PATHS.requests, spool.Cancel(args.id))
    log(f"sent the cancel of {args.id} to the dispatcher")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    from . import spool

    run_id = args.run_id
    if run_id is None:
        if not PATHS.running.exists():
            log("no run is in progress")
            return 1
        run_id = json.loads(PATHS.running.read_text())["run_id"]
    if not spool.RUN_ID.fullmatch(run_id):
        args.parser.error(f"{run_id!r} is not a run id")
    spool.write(PATHS.requests, spool.Stop(run_id))
    log(f"sent a stop of run {run_id} to the dispatcher; `qa queue list` shows what it did")
    return 0


def cmd_tidy(args: argparse.Namespace) -> int:
    from .tidy import tidy

    tidy(PATHS)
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
    from .vmhost import one_vm

    cfg = load_config()
    with one_vm(cfg):
        platform(args.platform).build_base(cfg, force=args.force, resume=args.resume)
    return 0


def cmd_vm_shell(args: argparse.Namespace) -> int:
    """Open a fresh session for a platform (board attached) and ssh in; it is discarded on exit."""
    from .platforms.registry import platform
    from .locks import flock
    from .session import vm_session

    cfg = load_config()
    p = platform(args.platform)
    logs = PATHS.home / "work" / f"shell-{p.name}-logs"
    logs.mkdir(parents=True, exist_ok=True)
    with flock(cfg.board_lock, "board"), vm_session(cfg, p, logs) as sess:
        argv = sess.guest.ssh_argv(args.command) if args.command else sess.guest.interactive_argv()
        return subprocess.run(argv).returncode


def cmd_platforms(args: argparse.Namespace) -> int:
    from .vmhost import status

    cfg = load_config()
    golden = status(cfg)["golden"] if args.missing else {}
    for name in cfg.platforms:
        if name not in golden:
            print(name)
    return 0


def cmd_web(args: argparse.Namespace) -> int:
    from .web.app import serve

    serve(Path(args.results_dir), Path(args.spool_dir), Path(args.key_file), args.port)
    return 0


def cmd_approved(args: argparse.Namespace) -> int:
    """Exits 0 if the owner approved this commit for the tester, 1 saying why not."""
    from .approval import NotApproved, approving_pull_request

    try:
        pr = approving_pull_request(args.commit)
    except NotApproved as e:
        print(f"qa approved: {e}", file=sys.stderr)
        return 1
    print(f"{args.commit} was approved: {pr['html_url']}, merged by {pr['merged_by']['login']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    from .spool import LOW_PRIORITY_KILL_AFTER_S, LOW_PRIORITY_LIMIT_S, PRIORITIES

    ap = argparse.ArgumentParser(prog="qa", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="test a release now")
    add_request_options(p)
    p.add_argument("--request-json", metavar="JSON",
                   help="the whole request as RunRequest JSON instead of the options above (qa dispatch uses this)")
    p.add_argument("--while-paused", action="store_true", help="run although the tester is paused, by you")
    p.set_defaults(fn=cmd_run, parser=p)

    p = sub.add_parser("dispatch", help="act on queued, cancel and stop requests (systemd runs this)")
    p.set_defaults(fn=cmd_dispatch)

    queue = sub.add_parser("queue", help="the run queue the results site shares").add_subparsers(
        dest="queuecmd", required=True)
    p = queue.add_parser("add", help="queue a run (the same options as qa run)")
    add_request_options(p)
    p.add_argument("--priority", choices=PRIORITIES, default="normal",
                   help="normal (the default) or low: a low-priority run starts only when no normal request waits "
                        "and no poll waits to test a new release, is asked to stop "
                        f"{LOW_PRIORITY_LIMIT_S // 60} min after it started and is killed if it is still running "
                        f"{LOW_PRIORITY_KILL_AFTER_S // 60} min later; only the tester's admin account may queue at "
                        "low priority")
    p.set_defaults(fn=cmd_queue_add, parser=p)
    p = queue.add_parser("list", help="what is queued and running, and what the dispatcher did lately")
    p.set_defaults(fn=cmd_queue_list)
    p = queue.add_parser("cancel", help="cancel a queued request, or stop the run it started")
    p.add_argument("id")
    p.set_defaults(fn=cmd_queue_cancel, parser=p)

    p = sub.add_parser("stop", help="stop a run cleanly, whoever started it")
    p.add_argument("run_id", nargs="?", help="default: the run in progress")
    p.set_defaults(fn=cmd_stop, parser=p)

    p = sub.add_parser("pause", help="have the tester to yourself: waits for what is running, and nothing starts until "
                                     "`qa resume`, whatever you run in between")
    p.add_argument("reason", help="shown on the results site")
    p.add_argument("--minutes", type=int, required=True,
                   help="how long you need it, counted from when it is yours. After that the queue carries on, and the "
                        "next run flashes the release's firmware over whatever is on the board")
    p.set_defaults(fn=cmd_pause, parser=p)
    p = sub.add_parser("extend", help="give your pause more time")
    p.add_argument("minutes", type=int, help="from now")
    p.set_defaults(fn=cmd_extend, parser=p)
    p = sub.add_parser("resume", help="end a pause: the queue and the poll carry on")
    p.set_defaults(fn=cmd_resume)

    p = sub.add_parser("poll", help="test the release if it changed since the last run")
    p.set_defaults(fn=cmd_poll)

    p = sub.add_parser("tidy", help="compress the results of runs over 7 days old and delete those over 60 days old, "
                                    "while the tester is idle")
    p.set_defaults(fn=cmd_tidy)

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
    p.add_argument("--missing", action="store_true", help="only those the VM host has no golden image for")
    p.set_defaults(fn=cmd_platforms)

    p = sub.add_parser("approved", help="whether the owner approved a commit of this repo for the tester "
                                        "(qa-deploy asks this before it deploys one)")
    p.add_argument("commit", help="the full commit hash")
    p.set_defaults(fn=cmd_approved)

    p = sub.add_parser("web", help="serve the results site (runs as the qaweb account)")
    p.add_argument("--results-dir", required=True)
    p.add_argument("--spool-dir", required=True, help="where the site drops queue, cancel and stop requests")
    p.add_argument("--key-file", required=True, help="holds the API key that queueing, cancelling and stopping need")
    p.add_argument("--port", type=int, required=True, help="listens on 127.0.0.1 only; cloudflared fronts it")
    p.set_defaults(fn=cmd_web)
    return ap


def main() -> None:
    args = build_parser().parse_args()
    sys.exit(args.fn(args))
