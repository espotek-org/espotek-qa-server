"""A run has every target's file before the first target starts: a release published during the run
replaces the files behind the rolling tag (run 20261227-050023-86315bc lost its macOS target to that)."""

from pathlib import Path
from types import SimpleNamespace

from espotek_qa import runner
from espotek_qa.config import Paths
from espotek_qa.release import Asset, Release
from espotek_qa.request import RunRequest, Source


def test_every_file_is_fetched_before_the_first_target(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(runner, "PATHS", Paths(tmp_path))
    (tmp_path / "results.noindex").mkdir()
    events: list[str] = []
    monkeypatch.setattr(runner, "fetch_asset", lambda release, name: events.append(f"fetch {name}"))
    monkeypatch.setattr(runner.Run, "update_board_firmware",
                        lambda self, force=False: (events.append("firmware"), (True, True, "already current"))[1])
    monkeypatch.setattr(runner.Run, "_run_target",
                        lambda self, target: (events.append(f"test {target.id}"), ("pass", ""))[1])
    files = ("app.deb", "app.dmg")
    release = Release("espotek-org/labrador", "continuous", "n", "d" * 40, "p", True,
                      {name: Asset(name, 1, "aa", "t", "u") for name in files})
    targets = [SimpleNamespace(id=i, platform=SimpleNamespace(name=i), asset_name=name)
               for i, name in (("linux-deb", "app.deb"), ("macos", "app.dmg"), ("windows7", "not in this release"))]
    runner.Run(SimpleNamespace(), RunRequest(Source("release", None)), release, targets).execute()
    assert events == ["fetch app.deb", "fetch app.dmg", "firmware",
                      "test linux-deb", "test macos", "test windows7"]
