"""Public results site (qa-results.espotek.com), served by waitress on localhost
behind a Cloudflare tunnel. Labrador is open source and the results hold nothing
confidential, so reading needs no login; agents use the /api/ routes.

It also takes requests to queue, cancel and stop runs, and those need the API key (the
owner, 2026-12-16: until then they were public, and an outside tool used the queue's free
text to send orders to the AI agents that read it). Every POST is checked in one place,
require_key(), so a control added later needs the key too. API clients send the key as a
bearer token; a browser enters it once on /key, which keeps it in a cookie. The site runs as the unprivileged `qaweb` account, which can read the
results directory and add files to one spool directory, and that is all it does: it never
starts or signals a process and never reads the tester's config. It checks a request with
the same code the dispatcher uses, so that most mistakes get a specific answer at once,
writes it to the spool, and `qa dispatch` (the admin account) decides and acts. What it
queues is always normal priority: low priority is for the owner's background runs, queued
from the tester's admin account (spool.py).
"""

from __future__ import annotations

import gzip
import hmac
import json
import os
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, Response, abort, jsonify, redirect, render_template, request, send_from_directory
from werkzeug.datastructures import MultiDict
from werkzeug.utils import safe_join

from .. import spool
from ..pause import in_force
from ..platforms.registry import TARGETS
from ..request import LEVELS, MAX_REPEAT, RunRequest, Source, parse_tests
from ..tidy import stored

# Groups of the results the server records itself, which no --auto-qa selection names.
SERVER_GROUPS = ("install", "board", "auto_qa")
# The cookie a browser keeps the API key in once /key has checked it, and for how long.
KEY_COOKIE = "qa_key"
KEY_COOKIE_S = 90 * 24 * 3600
EMPTY_FORM = MultiDict({"source": "release", "branch": "", "level": "standard", "tests": "", "repeat": "1"})


def request_from_form(form: MultiDict) -> RunRequest:
    """The run the "Queue a run" form asks for. Raises ValueError saying what is wrong."""
    if form["source"] == "release":
        source = Source("release", None)
    elif form["source"] == "qa-release":
        source = Source("qa-release", form["branch"].strip())
    else:
        raise ValueError("choose the published release or a QA release branch")
    try:
        repeat = int(form["repeat"])
    except ValueError:
        raise ValueError(f"repeat must be a whole number from 1 to {MAX_REPEAT}, got {form['repeat']!r}") from None
    targets = tuple(form.getlist("targets"))
    tests = form["tests"].strip()
    return RunRequest(source, targets=targets or None, level=form["level"],
                      tests=parse_tests(tests) if tests else None, repeat=repeat, origin="web")


def request_from_api(body) -> RunRequest:
    """The run POST /api/queue asks for: a RunRequest's JSON without origin, in which only
    source is required (agents.txt). Raises ValueError saying what is wrong."""
    optional = {"targets": None, "level": "standard", "tests": None, "repeat": 1}
    if not isinstance(body, dict):
        raise ValueError("the body must be a JSON object")
    unknown = set(body) - {"source", *optional}
    if unknown:
        raise ValueError(f"unknown keys {sorted(unknown)}; a request has source, targets, level, tests and repeat")
    if "source" not in body:
        raise ValueError("source is required")
    return RunRequest.from_json(optional | body | {"origin": "web"})


def create_app(results_dir: Path, spool_dir: Path, api_key: str) -> Flask:
    app = Flask(__name__)

    @app.template_filter("describe")
    def describe(request_json: dict) -> str:
        return RunRequest.from_json(request_json).describe()

    @app.template_filter("source_label")
    def source_label(request_json: dict) -> str:
        source = Source.from_json(request_json["source"])
        if source.kind == "qa-release":
            return f"QA release {source.ref}"
        return "the published release" if source.ref is None else f"release {source.ref}"

    @app.after_request
    def headers(resp: Response) -> Response:
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Frame-Options"] = "DENY"
        return resp

    @app.get("/robots.txt")
    def robots():
        # Public, but served from a home connection: keep crawlers off the screenshots.
        return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")

    @app.get("/healthz")
    def healthz():
        return "ok\n"

    @app.before_request
    def same_site_posts_only():
        # Browsers name the page a POST comes from; curl and agents may send no Origin at all.
        origin = request.headers.get("Origin")
        if request.method == "POST" and origin is not None and urlparse(origin).netloc != request.host:
            abort(403)

    # --- the API key ------------------------------------------------------------

    def is_key(given: str) -> bool:
        return hmac.compare_digest(given.encode(), api_key.encode())

    def has_key() -> bool:
        """Whether this request carries the API key: as a bearer token, or in the cookie /key set."""
        auth = request.authorization
        if auth is not None and auth.type == "bearer" and auth.token is not None:
            return is_key(auth.token)
        return is_key(request.cookies.get(KEY_COOKIE, ""))  # a visitor without the key has no cookie

    app.jinja_env.globals["has_key"] = has_key

    @app.before_request
    def require_key():
        """Every POST needs the key, whatever its route, except the one that enters it."""
        if request.method != "POST" or request.path == "/key" or has_key():
            return None
        if request.path.startswith("/api/"):
            resp, code = api_error(401, "this needs the API key, as the header Authorization: Bearer <key>")
            resp.headers["WWW-Authenticate"] = "Bearer"
            return resp, code
        return render_template("key.html", error="Nothing was done: this needs the API key."), 401

    @app.get("/key")
    def key_page():
        return render_template("key.html", error=None)

    @app.post("/key")
    def enter_key():
        if not is_key(request.form["key"].strip()):
            return render_template("key.html", error="That isn't the API key."), 401
        resp = redirect("/", 303)
        # Strict: no other site's link or form can use it.
        resp.set_cookie(KEY_COOKIE, api_key, max_age=KEY_COOKIE_S, httponly=True, samesite="Strict",
                        secure=request.host.split(":")[0] not in ("localhost", "127.0.0.1"))
        return resp

    # --- data -----------------------------------------------------------------

    def load(*parts: str) -> dict:
        path = safe_join(str(results_dir), *parts)
        if path is None or not os.path.isfile(path):
            abort(404)
        with open(path) as f:
            return json.load(f)

    def index() -> dict:
        if not (results_dir / "index.json").exists():
            return {"runs": []}
        return load("index.json")

    def target_report(run_id: str, target: str) -> tuple[dict, dict]:
        report = load(run_id, target, "report.json")
        screens_path = safe_join(str(results_dir), run_id, target, "vm-screens", "index.json")
        screens = {"screens": []}
        if screens_path is not None and os.path.isfile(screens_path):
            with open(screens_path) as f:
                screens = json.load(f)
        return report, screens

    def target_files(run_id: str, target: str, subdir: str) -> list[str]:
        """Paths (relative to the target) of the files in one of its directories. Which logs a
        target has depends on its platform and on the tester's version (QEMU-era runs have
        qemu.log, macOS runs no VM logs), so pages link what is there."""
        path = safe_join(str(results_dir), run_id, target, subdir)
        if path is None or not os.path.isdir(path):
            return []
        return sorted(f"{subdir}/{name.removesuffix('.gz')}" for name in os.listdir(path)
                      if os.path.isfile(os.path.join(path, name)))

    # --- pages ----------------------------------------------------------------

    def running() -> list[dict]:
        """The runs index.json shows as running, with each target's progress."""
        return [r for r in index()["runs"] if r["status"] == "running"]

    def queue_view() -> dict:
        if not (results_dir / "queue.json").exists():  # no dispatcher has run yet
            return {"updated_at": None, "max_queued": spool.MAX_QUEUED, "items": [], "actions": []}
        return load("queue.json")

    def waiting(view: dict, pending: list[spool.Command | spool.Rejected]) -> list[tuple[str, RunRequest, str]]:
        """The requests waiting for their turn, with their priorities: queued by the dispatcher,
        or still in the spool."""
        return ([(i["id"], RunRequest.from_json(i["request"]), i["priority"])
                 for i in view["items"] if i["status"] == "queued"]
                + [(c.id, c.request, c.priority) for c in pending if isinstance(c, spool.Queue)])

    def status() -> dict:
        # `qa pause`: {"reason", "since", "until"}. One that has run out holds nothing up.
        paused = load("paused.json") if (results_dir / "paused.json").exists() else None
        return {"running": running(), "queue": queue_view(),
                "paused": paused if paused is not None and in_force(paused) else None,
                "pending": spool.pending_json(spool_dir)}

    known_ids: dict[tuple[str, str], list[str]] = {}

    def known_test_ids() -> list[str]:
        """The app's test ids in the newest full-suite run that finished (wasn't stopped), from
        its largest report (read once per run), as suggestions for the form."""
        for r in index()["runs"]:
            started = [t for t in r["targets"] if t["progress"] is not None]
            if r["status"] != "done" or r["result"] == "stopped" or r["full_suite"] is False or not started:
                continue
            biggest = max(started, key=lambda t: t["progress"]["done"])
            key = (r["run_id"], biggest["id"])
            if key not in known_ids:
                report = load(r["run_id"], biggest["id"], "report.json")
                known_ids.clear()
                known_ids[key] = list(dict.fromkeys(t["id"] for t in report["tests"]
                                                    if t["group"] not in SERVER_GROUPS))
            return known_ids[key]
        return []

    def home(*, form: MultiDict = EMPTY_FORM, error: str | None = None) -> str:
        notice = None
        if spool.ID.fullmatch(request.args.get("queued", "")):  # query parameters are optional
            notice = (f"Request {request.args['queued']} was sent. It shows in the queue below once the tester "
                      "has read it, which takes a few seconds.")
        elif spool.ID.fullmatch(request.args.get("cancel", "")):
            notice = f"The cancel of {request.args['cancel']} was sent to the tester."
        return render_template("runs.html", runs=index()["runs"], status=status(), notice=notice, error=error,
                               form=form, targets=list(TARGETS), levels=LEVELS, max_repeat=MAX_REPEAT,
                               known_ids=known_test_ids(), low_limit_min=spool.LOW_PRIORITY_LIMIT_S // 60)

    @app.get("/")
    def runs():
        return home()

    @app.post("/queue")
    def queue_form():
        try:
            req = request_from_form(request.form)
        except ValueError as e:
            return home(form=request.form, error=f"Not queued: {e}."), 400
        refusal = spool.queue_refusal_or_none(req, "normal", waiting(queue_view(), spool.pending(spool_dir)))
        if refusal is not None:
            return home(form=request.form, error=f"Not queued: {refusal}."), 409
        item_id = spool.new_id()
        spool.write(spool_dir, spool.Queue(item_id, req, "normal"))
        return redirect(f"/?queued={item_id}#queue", 303)

    @app.post("/queue/<item_id>/cancel")
    def cancel_form(item_id: str):
        if not spool.ID.fullmatch(item_id):
            abort(404)
        spool.write(spool_dir, spool.Cancel(item_id))
        return redirect(f"/?cancel={item_id}#queue", 303)

    def stoppable(run_id: str) -> dict:
        """The run.json of a run that can be asked to stop; 404 for no such run."""
        if not spool.RUN_ID.fullmatch(run_id):
            abort(404)
        return load(run_id, "run.json")

    @app.post("/runs/<run_id>/stop")
    def stop_form(run_id: str):
        summary = stoppable(run_id)
        if summary["status"] != "running":
            return run_page(summary, error="This run has finished, so there is nothing to stop."), 409
        spool.write(spool_dir, spool.Stop(run_id))
        return redirect(f"/runs/{run_id}?stop=sent", 303)

    def run_page(summary: dict, *, error: str | None = None) -> str:
        # null in runs recorded before requests existed, which show nothing about it
        req = None if summary["request"] is None else RunRequest.from_json(summary["request"])
        stops = [a for a in queue_view()["actions"] if a["action"] == "stop" and a["subject"] == summary["run_id"]]
        return render_template("run.html", run=summary, request=req, error=error, stops=stops,
                               stop_sent=request.args.get("stop") == "sent")  # an optional query parameter

    @app.get("/runs/<run_id>")
    def run(run_id: str):
        return run_page(load(run_id, "run.json"))

    @app.get("/runs/<run_id>/<target>")
    def target(run_id: str, target: str):
        summary = load(run_id, "run.json")
        entry = next((t for t in summary["targets"] if t["id"] == target), None)
        if entry is None:
            abort(404)
        # A target has a report from the moment it starts (it is rewritten as it runs). Targets that
        # haven't started have none, and neither do the targets of a run that ended early (the
        # board couldn't be flashed before it, or the tester died or was stopped before them).
        if not os.path.isfile(results_dir / run_id / target / "report.json"):
            return render_template("target_pending.html", run=summary, entry=entry)
        report, screens = target_report(run_id, target)
        order = {"error": 0, "fail": 1, "skip": 2, "pass": 3}
        tests = sorted(report["tests"], key=lambda t: order[t["status"]])
        suite = report["auto_qa"]
        # The app's plan (schema 3 builds only): what hasn't run, and with repeat, how each test fared.
        planned = [] if suite is None or suite["planned"] is None else suite["planned"]
        # only the app's results carry an iteration; the server's checks have none
        ran = {(t["id"], t["iteration"]) for t in report["tests"] if "iteration" in t}
        not_run = [p for p in planned if (p["id"], p["iteration"]) not in ran]
        repeats = []
        if suite is not None and suite["repeat"] is not None and suite["repeat"] > 1:
            by_id: dict[str, dict] = {}
            for p in planned:
                by_id.setdefault(p["id"], {"id": p["id"], "planned": 0, "ran": 0, "passed": 0})["planned"] += 1
            for t in report["tests"]:
                if t["id"] in by_id:
                    by_id[t["id"]]["ran"] += 1
                    by_id[t["id"]]["passed"] += t["status"] == "pass"
            repeats = list(by_id.values())
        def saved(p: str) -> bool:
            """Whether an artifact a report names was saved: reports written before 28 Nov 2026
            name the app's logs even for sessions that broke before either was copied."""
            path = safe_join(str(results_dir), run_id, target, p)
            return path is not None and stored(Path(path)) is not None

        return render_template("target.html", run=summary, entry=entry, report=report, tests=tests,
                               not_run=not_run, repeats=repeats, screens=screens["screens"], saved=saved,
                               logs=target_files(run_id, target, "logs") + target_files(run_id, target, "auto-qa"))

    @app.get("/files/<path:path>")
    def files(path: str):
        full = safe_join(str(results_dir), path)
        file = None if full is None else stored(Path(full))
        if file is None:
            abort(404)
        text_like = path.endswith((".log", ".txt", ".csv", ".json", ".argv"))
        mimetype = "text/plain; charset=utf-8" if text_like else None
        if file.name == f"{os.path.basename(path)}.gz":  # an old run's (tidy.py)
            resp = Response(gzip.decompress(file.read_bytes()), mimetype=mimetype)
            resp.cache_control.max_age = 3600
        else:
            # For an old run's picture this is WebP, and the response says so.
            resp = send_from_directory(results_dir, file.relative_to(results_dir), mimetype=mimetype, max_age=3600)
        # A build under test writes these files, so one could be a page with a script. Sandboxed,
        # it opens in an origin of its own and runs nothing, whatever its type.
        resp.headers["Content-Security-Policy"] = "sandbox"
        return resp

    # --- API for agents ---------------------------------------------------------

    @app.get("/api/runs")
    def api_runs():
        return jsonify(index())

    @app.get("/api/runs/latest")
    def api_latest():
        runs = index()["runs"]
        if not runs:
            abort(404)
        return jsonify(load(runs[0]["run_id"], "run.json"))

    @app.get("/api/runs/<run_id>")
    def api_run(run_id: str):
        return jsonify(load(run_id, "run.json"))

    @app.get("/api/status")
    def api_status():
        return jsonify(status())

    def api_error(code: int, message: str):
        return jsonify({"error": message}), code

    @app.post("/api/queue")
    def api_queue():
        try:
            req = request_from_api(request.get_json(force=True, silent=True))  # None for a body that isn't JSON
        except ValueError as e:
            return api_error(400, str(e))
        refusal = spool.queue_refusal_or_none(req, "normal", waiting(queue_view(), spool.pending(spool_dir)))
        if refusal is not None:
            return api_error(409, refusal)
        item_id = spool.new_id()
        spool.write(spool_dir, spool.Queue(item_id, req, "normal"))
        return jsonify({"id": item_id, "status": "sent", "request": req.to_json()}), 202

    @app.post("/api/queue/<item_id>/cancel")
    def api_cancel(item_id: str):
        if not spool.ID.fullmatch(item_id):
            return api_error(404, f"{item_id!r} is not a request id")
        spool.write(spool_dir, spool.Cancel(item_id))
        return jsonify({"id": item_id, "status": "sent"}), 202

    @app.post("/api/runs/<run_id>/stop")
    def api_stop(run_id: str):
        summary = stoppable(run_id)
        if summary["status"] != "running":
            return api_error(409, f"run {run_id} has finished")
        spool.write(spool_dir, spool.Stop(run_id))
        return jsonify({"run_id": run_id, "status": "sent"}), 202

    @app.get("/api/runs/<run_id>/<target>")
    def api_target(run_id: str, target: str):
        report, screens = target_report(run_id, target)
        return jsonify(report | {"vm_screens": screens["screens"], "logs": target_files(run_id, target, "logs")})

    @app.get("/agents")
    def agents():
        return Response(render_template("agents.txt", host=request.host,
                                        low_limit_min=spool.LOW_PRIORITY_LIMIT_S // 60,
                                        low_kill_after_min=spool.LOW_PRIORITY_KILL_AFTER_S // 60),
                        mimetype="text/plain; charset=utf-8")

    return app


def serve(results_dir: Path, spool_dir: Path, key_file: Path, port: int) -> None:
    from waitress import serve as waitress_serve

    if not spool_dir.is_dir():
        raise FileNotFoundError(f"{spool_dir}: the spool directory doesn't exist (bootstrap.sh creates it)")
    api_key = key_file.read_text().strip()
    if len(api_key) < 32:
        raise ValueError(f"{key_file}: the API key must be at least 32 characters, got {len(api_key)}")
    app = create_app(results_dir, spool_dir, api_key)
    print(f"serving {results_dir} on 127.0.0.1:{port}, requests to {spool_dir}", flush=True)
    waitress_serve(app, host="127.0.0.1", port=port, threads=8, ident="labrador-qa")
