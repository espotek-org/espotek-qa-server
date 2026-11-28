"""Public, read-only results site (qa-results.espotek.com), served by waitress
on localhost behind a Cloudflare tunnel. Runs as the unprivileged `qaweb`
account and only ever reads the results directory. Labrador is open source and
the results hold nothing confidential, so there is no login; agents use the
/api/ routes.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from flask import Flask, Response, abort, jsonify, render_template, request, send_from_directory
from werkzeug.utils import safe_join

from ..request import RunRequest


def create_app(results_dir: Path) -> Flask:
    app = Flask(__name__)

    @app.after_request
    def headers(resp: Response) -> Response:
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["X-Frame-Options"] = "DENY"
        return resp

    @app.get("/robots.txt")
    def robots():
        # Public, but served from a slow MacBook: keep crawlers off the screenshots.
        return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")

    @app.get("/healthz")
    def healthz():
        return "ok\n"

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
        return sorted(f"{subdir}/{name}" for name in os.listdir(path) if os.path.isfile(os.path.join(path, name)))

    # --- pages ----------------------------------------------------------------

    def running() -> list[dict]:
        """The runs index.json shows as running, with each target's progress."""
        return [r for r in index()["runs"] if r["status"] == "running"]

    @app.get("/")
    def runs():
        return render_template("runs.html", runs=index()["runs"], running=running())

    @app.get("/runs/<run_id>")
    def run(run_id: str):
        summary = load(run_id, "run.json")
        # null in runs recorded before requests existed, which show nothing about it
        request = None if summary["request"] is None else RunRequest.from_json(summary["request"])
        return render_template("run.html", run=summary, request=request)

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
            return path is not None and os.path.isfile(path)

        return render_template("target.html", run=summary, entry=entry, report=report, tests=tests,
                               not_run=not_run, repeats=repeats, screens=screens["screens"], saved=saved,
                               logs=target_files(run_id, target, "logs") + target_files(run_id, target, "auto-qa"))

    @app.get("/files/<path:path>")
    def files(path: str):
        full = safe_join(str(results_dir), path)
        if full is None or not os.path.isfile(full):
            abort(404)
        text_like = path.endswith((".log", ".txt", ".csv", ".json", ".argv"))
        return send_from_directory(results_dir, path, mimetype="text/plain; charset=utf-8" if text_like else None,
                                   max_age=3600)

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
        return jsonify({"running": running()})

    @app.get("/api/runs/<run_id>/<target>")
    def api_target(run_id: str, target: str):
        report, screens = target_report(run_id, target)
        return jsonify(report | {"vm_screens": screens["screens"], "logs": target_files(run_id, target, "logs")})

    @app.get("/agents")
    def agents():
        return Response(render_template("agents.txt", host=request.host), mimetype="text/plain; charset=utf-8")

    return app


def serve(results_dir: Path, port: int) -> None:
    from waitress import serve as waitress_serve

    app = create_app(results_dir)
    print(f"serving {results_dir} on 127.0.0.1:{port}", flush=True)
    waitress_serve(app, host="127.0.0.1", port=port, threads=8, ident="labrador-qa")
