"""The spool: small request files dropped into <QA_HOME>/requests/ by the results site
(account qaweb) and by `qa queue` and `qa stop`, and read and deleted by `qa dispatch`
(the admin account), which is the only thing that acts on them. A file holds one of

    {"action": "queue", "id": <id>, "request": <RunRequest JSON>}
    {"action": "cancel", "id": <id>}
    {"action": "stop", "run_id": <run id>}

Anyone who can reach the site can cause these to be written, so a file is never trusted:
read() opens it without following links, refuses anything that isn't a small regular
file with one link, parses it strictly, and checks the request with RunRequest. Writers
put the file in place atomically: a temporary dot-file, then a rename."""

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
# At most this many requests wait in the queue; the site is public and has no login.
MAX_QUEUED = 10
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
        return {"action": "queue", "id": cmd.id, "request": cmd.request.to_json()}
    if isinstance(cmd, Cancel):
        return {"action": "cancel", "id": cmd.id}
    if isinstance(cmd, Stop):
        return {"action": "stop", "run_id": cmd.run_id}
    raise TypeError(f"not a spool command: {cmd!r}")


def parse(data: Any) -> Command:
    """A command from a spool file's JSON. Raises Rejected. A queued request's origin is
    always "web": whoever wrote the file, it came through the queue."""
    if not isinstance(data, dict):
        raise Rejected("a request file must hold a JSON object")
    claimed = data.get("id")  # only to label a rejection; validated below like everything else
    claimed = claimed if isinstance(claimed, str) and ID.fullmatch(claimed) else None
    keys = {"queue": {"action", "id", "request"}, "cancel": {"action", "id"}, "stop": {"action", "run_id"}}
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
    try:
        request = RunRequest.from_json(data["request"])
    except ValueError as e:
        raise Rejected(str(e), claimed) from e
    return Queue(claimed, dataclasses.replace(request, origin="web"))


def read(path: Path) -> Command:
    """Read and check one spool file (it isn't deleted). Raises Rejected."""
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
    return parse(data)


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


def queue_refusal_or_none(request: RunRequest, waiting: list[tuple[str, RunRequest]]) -> str | None:
    """Why the queue can't take this request, given the (id, request) pairs already waiting
    for their turn; None when it can. The dispatcher decides, and the site asks the same
    question first so that a refusal shows at once."""
    if len(waiting) >= MAX_QUEUED:
        return f"the queue already holds {MAX_QUEUED} waiting requests, the most it takes"
    for other_id, other in waiting:
        if same_request(request, other):
            return f"an identical request ({other_id}) is already waiting in the queue"
    return None
