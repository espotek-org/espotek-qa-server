"""The spool: small request files dropped into <QA_HOME>/requests/ by the results site
(account qaweb) and by `qa queue` and `qa stop`, and read and deleted by `qa dispatch`
(the admin account), which is the only thing that acts on them. A file holds one of

    {"action": "queue", "id": <id>, "request": <RunRequest JSON>, "priority": "normal" | "low"}
    {"action": "cancel", "id": <id>}
    {"action": "stop", "run_id": <run id>}

Anyone who can reach the site can cause these to be written, so a file is never trusted:
read() opens it without following links, refuses anything that isn't a small regular
file with one link, parses it strictly, and checks the request with RunRequest. Writers
put the file in place atomically: a temporary dot-file, then a rename.

A queued request is "normal" (the site, and `qa queue add` by default) or "low" (the
owner's background exploration, which starts only when no normal request waits). Only the
tester's admin account may queue at low priority: bootstrap.sh creates the spool directory
as that account and gives the site's account (qaweb) an ACL to add files to it, so a file
is taken at low priority only when its owner is the spool directory's owner."""

from __future__ import annotations

import dataclasses
import errno
import json
import os
import re
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .request import RunRequest

MAX_BYTES = 4096
PRIORITIES = ("normal", "low")
# At most this many normal requests wait in the queue; the site is public and has no login.
MAX_QUEUED = 10
# Low-priority requests come only from the tester's admin account, and have a cap of their own.
MAX_QUEUED_LOW = 300
# A low-priority run is asked to stop this long after it started, and the dispatcher kills it if
# it is still running this much later (dispatch.py). Here so that the site can say so.
LOW_PRIORITY_LIMIT_S = 50 * 60
LOW_PRIORITY_KILL_AFTER_S = 10 * 60
ID = re.compile(r"[0-9a-f]{16}")
RUN_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{7}")


class Rejected(ValueError):
    """A spool file that isn't a valid request. `id` is the id it claimed, when it had a
    well-formed one, so that the rejection can be shown next to the request it was."""

    def __init__(self, reason: str, id: str | None = None):
        super().__init__(reason)
        self.id = id


@dataclass(frozen=True)
class Queue:
    id: str
    request: RunRequest
    priority: str

    def __post_init__(self) -> None:
        if self.priority not in PRIORITIES:
            raise ValueError(f"priority {self.priority!r} is not one of {', '.join(PRIORITIES)}")


@dataclass(frozen=True)
class Cancel:
    id: str


@dataclass(frozen=True)
class Stop:
    run_id: str


Command = Queue | Cancel | Stop


def new_id() -> str:
    return secrets.token_hex(8)


def to_json(cmd: Command) -> dict:
    if isinstance(cmd, Queue):
        return {"action": "queue", "id": cmd.id, "request": cmd.request.to_json(), "priority": cmd.priority}
    if isinstance(cmd, Cancel):
        return {"action": "cancel", "id": cmd.id}
    if isinstance(cmd, Stop):
        return {"action": "stop", "run_id": cmd.run_id}
    raise TypeError(f"not a spool command: {cmd!r}")


def parse(data: Any, *, from_spool_owner: bool) -> Command:
    """A command from a spool file's JSON. Raises Rejected. A queued request's origin is
    always "web": whoever wrote the file, it came through the queue. `from_spool_owner`
    says whether the file's owner is the spool directory's owner (the tester's admin
    account), the only writer whose requests may be low priority."""
    if not isinstance(data, dict):
        raise Rejected("a request file must hold a JSON object")
    claimed = data.get("id")  # only to label a rejection; validated below like everything else
    claimed = claimed if isinstance(claimed, str) and ID.fullmatch(claimed) else None
    keys = {"queue": {"action", "id", "request", "priority"}, "cancel": {"action", "id"},
            "stop": {"action", "run_id"}}
    action = data.get("action")
    if not isinstance(action, str) or action not in keys:
        raise Rejected(f"action must be one of {', '.join(keys)}", claimed)
    if set(data) != keys[action]:
        raise Rejected(f"a {action} request has exactly the keys {', '.join(sorted(keys[action]))}", claimed)
    if action == "stop":
        if not (isinstance(data["run_id"], str) and RUN_ID.fullmatch(data["run_id"])):
            raise Rejected("run_id is not a run id")
        return Stop(data["run_id"])
    if claimed is None:
        raise Rejected("id is not a request id (16 lower-case hex digits)")
    if action == "cancel":
        return Cancel(claimed)
    priority = data["priority"]
    if not (isinstance(priority, str) and priority in PRIORITIES):
        raise Rejected(f"priority must be one of {', '.join(PRIORITIES)}", claimed)
    if priority != "normal" and not from_spool_owner:
        raise Rejected(f"only the tester's admin account (the spool directory's owner) may queue at {priority} "
                       "priority, and this file has another owner", claimed)
    try:
        request = RunRequest.from_json(data["request"])
    except ValueError as e:
        raise Rejected(str(e), claimed) from e
    return Queue(claimed, dataclasses.replace(request, origin="web"), priority)


def spool_owner_uid(spool: Path) -> int:
    """The uid of the spool directory's owner, the tester's admin account (bootstrap.sh
    creates the directory as that account). Tests replace this, since they can't chown."""
    return spool.stat().st_uid


def read(path: Path) -> Command:
    """Read and check one spool file (it isn't deleted). Raises Rejected. Whether the file
    may ask for low priority is decided from the owner of the opened file, the same way in
    the dispatcher (admin account) and the site (qaweb)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        if e.errno == errno.ELOOP:
            raise Rejected("a symbolic link, not a request file") from e
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise Rejected("not a regular file")
        if st.st_nlink != 1:
            raise Rejected("a file with more than one link")
        if st.st_size > MAX_BYTES:
            raise Rejected(f"larger than {MAX_BYTES} bytes")
        raw = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_BYTES:
        raise Rejected(f"larger than {MAX_BYTES} bytes")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise Rejected(f"not JSON: {e}") from e
    return parse(data, from_spool_owner=st.st_uid == spool_owner_uid(path.parent))


def write(spool: Path, cmd: Command) -> Path:
    """Put a command in the spool atomically; returns its path. Names sort in the order the
    files were written, which is the order the dispatcher handles them in."""
    body = (json.dumps(to_json(cmd)) + "\n").encode()
    if len(body) > MAX_BYTES:
        raise ValueError(f"a spool file holds at most {MAX_BYTES} bytes")
    name = f"{time.time_ns()}-{secrets.token_hex(4)}.json"
    tmp = spool / f".{name}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    try:
        os.write(fd, body)
    finally:
        os.close(fd)
    os.rename(tmp, spool / name)
    return spool / name


def pending(spool: Path) -> list[Command | Rejected]:
    """What waits in the spool for the dispatcher, oldest first: each file's command, or why
    the dispatcher will refuse it (it records that itself when it reads the file)."""
    entries: list[Command | Rejected] = []
    for path in sorted(spool.iterdir()):
        if path.name.startswith("."):  # still being written
            continue
        try:
            entries.append(read(path))
        except FileNotFoundError:  # the dispatcher took it between the listing and the read
            continue
        except Rejected as e:
            entries.append(e)
    return entries


def pending_json(spool: Path) -> list[dict]:
    """pending() for the site and `qa queue list`: a refused file is {"action": "refused", "id"
    (the id it claimed, or null), "reason"}."""
    return [{"action": "refused", "id": e.id, "reason": str(e)} if isinstance(e, Rejected) else to_json(e)
            for e in pending(spool)]


def same_request(a: RunRequest, b: RunRequest) -> bool:
    """Whether two requests ask for the same run, whoever sent them."""
    return dataclasses.replace(a, origin="web") == dataclasses.replace(b, origin="web")


def queue_refusal_or_none(request: RunRequest, priority: str,
                          waiting: list[tuple[str, RunRequest, str]]) -> str | None:
    """Why the queue can't take this request at this priority, given the (id, request,
    priority) of every request already waiting for its turn; None when it can. Each priority
    has its own cap, and a request identical to any waiting one is refused whatever either's
    priority. The dispatcher decides, and the site asks the same question first so that a
    refusal shows at once."""
    same_priority = sum(1 for _, _, p in waiting if p == priority)
    if priority == "normal" and same_priority >= MAX_QUEUED:
        return f"the queue already holds {MAX_QUEUED} waiting requests, the most it takes"
    if priority == "low" and same_priority >= MAX_QUEUED_LOW:
        return f"the queue already holds {MAX_QUEUED_LOW} waiting low-priority requests, the most it takes"
    for other_id, other, other_priority in waiting:
        if same_request(request, other):
            where = "" if other_priority == "normal" else f" at {other_priority} priority"
            return f"an identical request ({other_id}) is already waiting in the queue{where}"
    return None
