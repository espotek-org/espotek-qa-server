"""`qa tidy`: old runs are compressed, then deleted, and what is left is served as before."""
import json
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from results_tree import build

from espotek_qa import runner, tidy
from espotek_qa.config import Paths
from espotek_qa.locks import flock
from espotek_qa.web.app import create_app


def run_id(days: float) -> str:
    return f"{datetime.now(UTC) - timedelta(days=days):%Y%m%d-%H%M%S}-abcdef0"


@pytest.fixture
def paths(tmp_path: Path, monkeypatch) -> Paths:
    paths = Paths(tmp_path)
    monkeypatch.setattr(runner, "PATHS", paths)
    paths.results.mkdir()
    return paths


def add_run(paths: Paths, days: float, status: str = "done") -> Path:
    d = paths.results / run_id(days)
    (d / "linux-deb" / "logs").mkdir(parents=True)
    (d / "linux-deb" / "logs" / "app.log").write_text("line\n" * 1000)
    (d / "run.json").write_text(json.dumps({
        "run_id": d.name, "status": status, "result": "pass", "started_at": "s", "finished_at": "f",
        "release": {"commit": "c", "tag": "t"}, "request": None, "targets": []}))
    return d


def test_a_week_is_kept_whole_two_months_compressed_and_the_rest_deleted(paths: Paths):
    new, old, oldest, cut_off = (add_run(paths, days) for days in (6, 8, 61, 70))
    (cut_off / "run.json").unlink()  # a deletion that was cut off
    tidy.tidy(paths, let_others_in_s=0)
    assert (new / "linux-deb/logs/app.log").exists()
    assert not (old / "linux-deb/logs/app.log").exists() and (old / "linux-deb/logs/app.log.gz").exists()
    assert not oldest.exists() and not cut_off.exists()
    assert [r["run_id"] for r in json.loads((paths.results / "index.json").read_text())["runs"]] == [new.name, old.name]


def test_nothing_happens_while_the_tester_is_busy(paths: Paths):
    old, unfinished = add_run(paths, 8), add_run(paths, 9, status="running")
    for lock in (paths.run_lock, paths.hold):
        with flock(lock, "test"):
            tidy.tidy(paths, let_others_in_s=0)
        assert (old / "linux-deb/logs/app.log").exists()
    paths.paused.write_text(json.dumps({"reason": "r", "since": "s", "until": "2999-01-01T00:00:00+00:00"}))
    tidy.tidy(paths, let_others_in_s=0)
    assert (old / "linux-deb/logs/app.log").exists()
    paths.paused.unlink()
    tidy.tidy(paths, let_others_in_s=0)
    assert not (old / "linux-deb/logs/app.log").exists() and (unfinished / "linux-deb/logs/app.log").exists()


def test_a_compressed_run_is_served_at_its_old_addresses(tmp_path: Path):
    results = build(tmp_path / "results")
    client = create_app(results, tmp_path / "requests", "k" * 48).test_client()
    target = results / "r1" / "windows11"
    picture = Image.effect_noise((64, 48), 90).convert("RGB")
    for p in ("auto-qa/plots/exact.png", "vm-screens/9999.png"):
        (target / p).parent.mkdir(parents=True, exist_ok=True)
        picture.save(target / p)
    (target / "auto-qa/data.csv").write_bytes(b"t,CH1\r\n0.0,1.5\r\n" * 500)
    (target / "auto-qa/half.png").write_bytes((target / "vm-screens/9999.png").read_bytes()[:200])
    urls = [f"/files/{f.relative_to(results)}" for f in sorted((results / "r1").rglob("*")) if f.is_file()]
    page = client.get("/runs/r1/windows11").get_data(as_text=True)
    was = {u: client.get(u) for u in urls}

    tidy.compress_run(results / "r1")

    assert client.get("/runs/r1/windows11").get_data(as_text=True) == page
    for u in urls:
        now = client.get(u)
        assert now.status_code == 200 and now.headers["Content-Security-Policy"] == "sandbox", u
        if now.content_type != "image/webp":
            assert (now.data, now.content_type) == (was[u].data, was[u].content_type), u
    exact = client.get("/files/r1/windows11/auto-qa/plots/exact.png")
    assert exact.content_type == "image/webp"
    assert Image.open(BytesIO(exact.data)).convert("RGB").tobytes() == picture.tobytes()
    assert client.get("/files/r1/windows11/vm-screens/9999.png").content_type == "image/webp"
    assert (target / "auto-qa/half.png").exists() and not list(target.rglob("*.part"))
    assert (target / "report.json").exists() and (results / "r1" / "run.json").exists()


def test_a_link_a_build_planted_is_not_followed(paths: Paths, tmp_path: Path):
    secret = tmp_path / "secret.txt"
    secret.write_text("token")
    run = add_run(paths, 8)
    (run / "linux-deb" / "leak.txt").symlink_to(secret)
    (run / "linux-deb" / "dir").symlink_to(tmp_path)
    tidy.tidy(paths, let_others_in_s=0)
    assert secret.read_text() == "token" and not secret.with_name("secret.txt.gz").exists()
    assert not (run / "linux-deb" / "leak.txt.gz").exists()
