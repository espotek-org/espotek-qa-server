"""`qa dispatch`: the only process that acts on the spool (spool.py). systemd starts it as
the admin account whenever the spool directory has a file in it, and at boot, so a queue
left by a reboot carries on (espotek-qa-dispatch.path and .service).

It loops until there is nothing left to do: it reads and deletes every spool file, keeps
the queue in state/queue.json and a public view of it in results/queue.json (the results
site reads only the results directory), starts the next queued request as a child
`qa run` whenever no run holds the run lock, signals the running run when asked to stop
it, and exits once the spool and the queue are empty and no child is running. The web
process never starts or signals anything itself.

A queue item is queued, running, done (with its run's result), failed (its `qa run`
ended without starting a run), cancelled or rejected, with a message saying why. Cancel
and stop requests are recorded as actions, done or rejected.

Every item has a priority, "normal" or "low" (spool.py). The next item to start is the
oldest normal one waiting, or when none is, the oldest low one. Nothing is preempted: a
normal request that arrives while a low-priority run is going waits for it to end, and
then starts before every low one. Whatever goes before the queue holds the hold lock
(config.Paths.hold), and nothing starts from the queue while it is held: `qa poll` once it
has found a new release, until that release's run has ended; a `qa run` started by hand; and
a deploy while it waits for the run in progress to end and replaces the app. Nothing starts either
while the tester is paused for work by hand, until that pause ends or runs out (pause.py).

A low-priority run has a hard wall-clock limit, spool.LOW_PRIORITY_LIMIT_S from when it has the
run lock: a new release or a run by hand can take the tester just after it was started, and the
time it waits for that isn't its own. Past it the dispatcher sends that `qa run` SIGTERM once, the clean stop path:
the run tears its session down and records the run as stopped. If it is still running
spool.LOW_PRIORITY_KILL_AFTER_S later, the dispatcher kills its whole process group (it was
started in a session of its own), and the next run cleans up after it the way it does
after any `qa run` that died. A normal run has no limit beyond the runner's own."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import locks, spool
from .config import Paths, log
from .request import RunRequest
from .runner import now_iso, write_json
from .stop import EXIT_STOPPED

POLL_S = 2.0
# Finished items and actions kept in the queue's history.
HISTORY = 20
# A writer renames its temporary dot-file into place at once; one this old was abandoned.
STALE_TMP_S = 60


def qa_run_argv(request: RunRequest) -> list[str]:
    """The child that runs a queued request: this installation's own `qa run`."""
    return [str(Path(sys.executable).parent / "qa"), "run", "--request-json", json.dumps(request.to_json())]


def duration(s: float) -> str:
    """50 min, 10 min, or for the tests' short limits 0.3 s."""
    return f"{s / 60:g} min" if s >= 60 else f"{s:g} s"


class Dispatcher:
    def __init__(self, paths: Paths, *, child_argv: Callable[[RunRequest], list[str]] = qa_run_argv,
                 poll_s: float = POLL_S, low_limit_s: float = spool.LOW_PRIORITY_LIMIT_S,
                 low_kill_after_s: float = spool.LOW_PRIORITY_KILL_AFTER_S):
        self.paths = paths
        self.child_argv = child_argv
        self.poll_s = poll_s
        self.low_limit_s = low_limit_s
        self.low_kill_after_s = low_kill_after_s
        # absent until the first dispatcher runs
        self.state: dict[str, Any] = (json.loads(paths.queue_state.read_text()) if paths.queue_state.exists()
                                      else {"items": [], "actions": []})
        self.migrate_priorities()
        self.child: subprocess.Popen | None = None
        self.child_item: dict | None = None
        # time.monotonic() when the child was first seen to have the run lock, None until then
        self.child_running_since: float | None = None
        # What the low-priority limit has done to the child: when it sent SIGTERM (None until
        # then), whether it killed the child's process group, and the message saying so.
        self.limit_stop_sent: float | None = None
        self.limit_killed = False
        self.limit_message = ""
        self.cancel_requested = False
        self.terminating = False
        self.deferring = False  # only so that a wait for the hold lock is logged once
        self._published: str | None = None

    def migrate_priorities(self) -> None:
        """One-time migration of a queue recorded before items had a priority: each of its
        items was queued from the site or `qa queue add`, so it is normal. The first save()
        writes it back (in run(), the first step, with the dispatch lock held), and
        bootstrap.sh starts a dispatcher at every deploy so that this happens before the
        site reads the queue. Delete this once the tester's queue has been migrated."""
        old = [i for i in self.state["items"] if "priority" not in i]
        if old:
            log(f"migrating the queue: {len(old)} items recorded before priorities existed are normal priority")
            for i in old:
                i["priority"] = "normal"

    # --- the loop ------------------------------------------------------------------------

    def run(self) -> int:
        self.paths.state.mkdir(parents=True, exist_ok=True)
        with self.paths.dispatch_lock.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log("another dispatcher is running; leaving the spool to it")
                return 0
            signal.signal(signal.SIGTERM, self._on_sigterm)
            self.recover()
            while True:
                self.step()
                if self.terminating:
                    self.shutdown()
                    return 0
                if self.idle():
                    log("the spool and the queue are empty and nothing is running; exiting")
                    return 0
                time.sleep(self.poll_s)

    def _on_sigterm(self, signum, frame) -> None:
        os.write(2, b"SIGTERM: the dispatcher stops after this step\n")
        self.terminating = True

    def step(self) -> None:
        self.ingest()
        self.reap()
        self.enforce_low_priority_limit()
        if not self.terminating:
            self.start_next()
        self.save()

    def idle(self) -> bool:
        return (self.child is None and not self.items("queued")
                and not any(not p.name.startswith(".") for p in self.paths.requests.iterdir()))

    def items(self, status: str) -> list[dict]:
        return [i for i in self.state["items"] if i["status"] == status]

    # --- the spool -----------------------------------------------------------------------

    def ingest(self) -> None:
        """Read, delete and act on every spool file, oldest first."""
        for path in sorted(self.paths.requests.iterdir()):
            if path.name.startswith("."):
                try:
                    age = time.time() - path.lstat().st_mtime
                except FileNotFoundError:  # renamed into place since the listing
                    continue
                if age > STALE_TMP_S:
                    log(f"removing {path.name}, a temporary file its writer never finished")
                    path.unlink()
                continue
            try:
                cmd = spool.read(path)
            except spool.Rejected as e:
                path.unlink()
                log(f"rejected spool file {path.name}: {e}")
                self.action("file", e.id or path.name, "rejected", f"the request file was refused: {e}")
                continue
            path.unlink()
            if isinstance(cmd, spool.Queue):
                self.queue(cmd)
            elif isinstance(cmd, spool.Cancel):
                self.cancel(cmd.id)
            elif isinstance(cmd, spool.Stop):
                self.stop(cmd.run_id)
            else:
                raise TypeError(f"unhandled spool command {cmd!r}")

    def action(self, action: str, subject: str, status: str, message: str) -> None:
        self.state["actions"].append({"at": now_iso(), "action": action, "subject": subject, "status": status,
                                      "message": message})

    def queue(self, cmd: spool.Queue) -> None:
        if any(i["id"] == cmd.id for i in self.state["items"]):
            self.action("queue", cmd.id, "rejected", "a request with this id was sent before")
            return
        waiting = [(i["id"], RunRequest.from_json(i["request"]), i["priority"]) for i in self.items("queued")]
        refusal = spool.queue_refusal_or_none(cmd.request, cmd.priority, waiting)
        now = now_iso()
        self.state["items"].append({
            "id": cmd.id, "request": cmd.request.to_json(), "priority": cmd.priority,
            "status": "queued" if refusal is None else "rejected",
            "message": "" if refusal is None else refusal, "queued_at": now, "started_at": None,
            "finished_at": None if refusal is None else now, "run_id": None, "result": None})
        log(f"queue {cmd.id} ({cmd.priority} priority): {cmd.request.describe()}: "
            f"{'queued' if refusal is None else 'rejected, ' + refusal}")

    def cancel(self, item_id: str) -> None:
        item = next((i for i in self.state["items"] if i["id"] == item_id), None)
        if item is None or item["status"] not in ("queued", "running"):
            self.action("cancel", item_id, "rejected", f"no request {item_id} is waiting or running")
        elif item["status"] == "queued":
            item.update(status="cancelled", finished_at=now_iso(), message="cancelled before it started")
            self.action("cancel", item_id, "done", "cancelled before it started")
        else:
            assert self.child is not None and self.child_item is item  # recover() ends earlier dispatchers' items
            self.cancel_requested = True
            self.child.send_signal(signal.SIGTERM)
            self.action("cancel", item_id, "done", "it had started, so its run was asked to stop")
        log(f"cancel {item_id}: {self.state['actions'][-1]['message']}")

    def stop(self, run_id: str) -> None:
        """Signal the run holding the run lock, whoever started it. state/running.json names it,
        and is trusted only while the run lock is really held."""
        if not (self.paths.running.exists() and locks.is_held(self.paths.run_lock)):
            self.action("stop", run_id, "rejected", f"run {run_id} isn't running: no run is in progress")
        else:
            running = json.loads(self.paths.running.read_text())
            if running["run_id"] != run_id:
                self.action("stop", run_id, "rejected", f"run {run_id} isn't running (run {running['run_id']} is)")
            else:
                try:
                    os.kill(running["pid"], signal.SIGTERM)
                except ProcessLookupError:
                    self.action("stop", run_id, "rejected", f"run {run_id} ended before the stop reached it")
                else:
                    self.action("stop", run_id, "done", f"run {run_id} was asked to stop")
        log(f"stop {run_id}: {self.state['actions'][-1]['message']}")

    # --- the child run -------------------------------------------------------------------

    def next_item_or_none(self) -> dict | None:
        """The item to start next: the oldest normal one waiting, else the oldest low one;
        None when nothing waits."""
        waiting = self.items("queued")
        normal = [i for i in waiting if i["priority"] == "normal"]
        if normal:
            return normal[0]
        return waiting[0] if waiting else None

    def start_next(self) -> None:
        from .pause import describe_ran_out, paused_or_none, ran_out_or_none  # pause.py imports this module

        if self.child is not None:
            return
        item = self.next_item_or_none()
        if item is None or locks.is_held(self.paths.run_lock):
            return
        if paused_or_none(self.paths) is not None:
            if not self.deferring:
                log("the tester is paused (`qa pause`), so nothing starts from the queue until `qa resume` "
                    "or until the pause runs out")
            self.deferring = True
            return
        # A new release, a run started by hand or a deploy holds the hold lock, and goes first:
        # when the run it waited behind ends, it is the next to take the run lock.
        if locks.is_held(self.paths.hold):
            if not self.deferring:
                log("the hold lock is held (a new release to test, a run started by hand, or a deploy), "
                    "so nothing starts from the queue until it is let go")
            self.deferring = True
            return
        self.deferring = False
        ran_out = ran_out_or_none(self.paths)
        if ran_out is not None:
            log(f"{describe_ran_out(ran_out)}. The queue carries on")
            self.action("pause", ran_out["since"], "ran out", f"nobody ended it by {ran_out['until']}, so the queue "
                        f"carried on: {ran_out['reason']}")
        request = RunRequest.from_json(item["request"])
        self.paths.queue_logs.mkdir(parents=True, exist_ok=True)
        # The child's stdout (its run directory, printed at the end) and stderr go to files, so
        # that it finishes cleanly even if this dispatcher ends first.
        with self._out(item).open("w") as out, self._log(item).open("w") as err:
            self.child = subprocess.Popen(self.child_argv(request), stdin=subprocess.DEVNULL, stdout=out,
                                          stderr=err, start_new_session=True)
        self.child_item = item
        self.child_running_since = None
        self.limit_stop_sent, self.limit_killed, self.limit_message = None, False, ""
        self.cancel_requested = False
        item.update(status="running", started_at=now_iso())
        log(f"queue {item['id']}: started qa run (pid {self.child.pid}, {item['priority']} priority): "
            f"{request.describe()}")

    def child_has_the_tester(self) -> bool:
        """Whether the child is past waiting for the run lock: then state/running.json names it."""
        assert self.child is not None
        try:
            running = json.loads(self.paths.running.read_text())
        except FileNotFoundError:  # no run has the lock, or the child has just finished
            return False
        return running["pid"] == self.child.pid

    def enforce_low_priority_limit(self) -> None:
        """Ask a low-priority run that has gone past its limit to stop, once, and kill its
        process group if it is still running low_kill_after_s after that."""
        if self.child is None or self.limit_killed:
            return
        assert self.child_item is not None
        if self.child_item["priority"] != "low":
            return
        now = time.monotonic()
        if self.child_running_since is None:
            if not self.child_has_the_tester():
                return
            self.child_running_since = now
        if self.limit_stop_sent is None and now - self.child_running_since > self.low_limit_s:
            self.child.send_signal(signal.SIGTERM)
            self.limit_stop_sent = now
            self.limit_message = (f"exceeded the {duration(self.low_limit_s)} limit for low-priority runs "
                                  "and was asked to stop")
        elif self.limit_stop_sent is not None and now - self.limit_stop_sent > self.low_kill_after_s:
            # start_new_session made the child a process-group leader, so its group id is its pid
            os.killpg(self.child.pid, signal.SIGKILL)
            self.limit_killed = True
            self.limit_message += (f", and was still running {duration(self.low_kill_after_s)} later, "
                                   "so its process group was killed")
        else:
            return
        self.child_item["message"] = self.limit_message
        log(f"queue {self.child_item['id']}: qa run (pid {self.child.pid}) {self.limit_message}")

    def reap(self) -> None:
        if self.child is None or self.child.poll() is None:
            return
        assert self.child_item is not None
        code = self.child.returncode
        self.finish(self.child_item, code)
        if self.limit_stop_sent is not None:
            # The run ended because of the limit, which says more than how it ended: a run the
            # limit stopped is otherwise "done" with result "stopped" and no message at all.
            self.child_item["message"] = self.limit_message
        log(f"queue {self.child_item['id']}: qa run exited {code}: {self.child_item['status']}")
        self.child = self.child_item = None
        self.cancel_requested = False

    def finish(self, item: dict, code: int | None) -> None:
        """Record how a started item ended: from the run directory its `qa run` printed, or,
        when it started no run, from its exit code and the last line of its log. `code` is
        None for an item an earlier dispatcher started, which ended while it ran."""
        out = self._out(item).read_text().split()
        run_id = Path(out[-1]).name if out else None
        result = None if run_id is None else json.loads((self.paths.results / run_id / "run.json").read_text())["result"]
        lines = self._log(item).read_text().strip().splitlines()
        last = lines[-1] if lines else ""
        if code is None:
            status = "failed"
            message = ("the dispatcher that started this run ended while it ran"
                       + ("" if run_id is None else "; the run's page shows what it recorded"))
        elif self.cancel_requested:
            status = "cancelled"
            message = "cancelled while it ran, so its run was stopped" if run_id else "cancelled before its run started"
        elif run_id is not None:
            status, message = "done", ""
        elif code == EXIT_STOPPED:
            status, message = "failed", "qa run was stopped before it started a run"
        else:
            status, message = "failed", f"qa run exited {code} without starting a run: {last}"
        item.update(status=status, message=message, run_id=run_id, result=result, finished_at=now_iso())

    def _out(self, item: dict) -> Path:
        return self.paths.queue_logs / f"{item['id']}.out"

    def _log(self, item: dict) -> Path:
        return self.paths.queue_logs / f"{item['id']}.log"

    def recover(self) -> None:
        """Items still marked as running were started by a dispatcher that ended without
        seeing them finish (it crashed, or was killed); nothing is watching them now."""
        for item in self.items("running"):
            self.finish(item, None)
            log(f"queue {item['id']}: started by an earlier dispatcher that ended while it ran")

    def shutdown(self) -> None:
        """SIGTERM (the tester shutting down, or its service being stopped):
        the running child is asked to stop too, and the queue waits for the next start."""
        if self.child is not None:
            assert self.child_item is not None
            self.child.send_signal(signal.SIGTERM)
            self.finish(self.child_item, None)
            self.child_item["message"] = ("the dispatcher was stopped while this ran (the tester shutting down, "
                                          "or a redeploy), and it asked the run to stop")
            log(f"queue {self.child_item['id']}: asked qa run (pid {self.child.pid}) to stop")
        self.save()

    # --- the record ----------------------------------------------------------------------

    def save(self) -> None:
        """Write the queue and its public view, keeping the waiting and running items and the
        last HISTORY finished items and actions."""
        items = self.state["items"]
        finished = [i for i in items if i["status"] not in ("queued", "running")]
        keep = {id(i) for i in finished[-HISTORY:]}
        self.state["items"] = [i for i in items if i["status"] in ("queued", "running") or id(i) in keep]
        self.state["actions"] = self.state["actions"][-HISTORY:]
        text = json.dumps(self.state, sort_keys=True)
        if text == self._published:
            return
        write_json(self.paths.queue_state, self.state)
        write_json(self.paths.queue_view, {"updated_at": now_iso(), "max_queued": spool.MAX_QUEUED} | self.state)
        self._published = text
