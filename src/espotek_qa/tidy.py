"""`qa tidy`: keep old results small (the owner, 2026-12-30). A systemd timer runs it every hour.

A run is compressed COMPRESS_AFTER_DAYS after it started and deleted, page and all, after
DELETE_AFTER_DAYS. Text is gzipped and the app's own pictures become lossless WebP, both exact.
The captures of the whole VM screen, once 40% of all results, become lossy WebP at a twelfth of
their size. The file keeps its name with .gz or .webp behind it, and the results site serves it
at its old address (`stored`). What the site and the runner read themselves, run.json, a target's
report.json and vm-screens/index.json, stays as it is.

It works only while the tester is idle, one run at a time under the run lock, because tests on
the board are sensitive to load. A run that wants to start waits for one old run at most."""

from __future__ import annotations

import gzip
import json
import os
import shutil
import time
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image, UnidentifiedImageError

from .config import Paths, log
from .locks import flock_if_free, is_held
from .pause import paused_or_none
from .runner import update_index

COMPRESS_AFTER_DAYS = 7
DELETE_AFTER_DAYS = 60
TEXT = (".csv", ".log", ".txt", ".json", ".jsonl")
VM_SCREEN_QUALITY = 80
# In a run's directory once all of it has been compressed.
MARKER = ".compressed"
# Longer than flock() sleeps between two tries, so that a run waiting for the lock gets it.
LET_OTHERS_IN_S = 3


def stored(path: Path) -> Path | None:
    """The file that holds what `path` held when its run ended: itself, or its compressed form."""
    return next((p for p in (path, Path(f"{path}.gz"), Path(f"{path}.webp")) if p.is_file()), None)


def started(run_dir: Path) -> datetime:
    """When a run started, from its directory's name (Run.id)."""
    return datetime.strptime(run_dir.name[:15], "%Y%m%d-%H%M%S").replace(tzinfo=UTC)


def _files(run_dir: Path) -> Generator[Path]:
    """The run's own files that may be compressed. A build under test wrote most of them, so a
    symlink is left alone: following one could publish a file only this account can read."""
    for d, _, names in os.walk(run_dir):
        for name in names:
            f = Path(d, name)
            parts = f.relative_to(run_dir).parts
            if (f.is_symlink() or not f.is_file() or parts in (("run.json",), (MARKER,))
                    or parts[1:] in (("report.json",), ("vm-screens", "index.json"))):
                continue
            yield f


def _to_webp(f: Path, part: Path) -> bool:
    """False if it isn't a picture that can be converted without changing it (a session that broke
    leaves half a PNG)."""
    try:
        with Image.open(f, formats=["PNG"]) as im:
            if im.mode not in ("RGB", "RGBA"):
                return False
            if f.parent.name == "vm-screens":
                im.save(part, "WEBP", quality=VM_SCREEN_QUALITY)
            else:
                im.save(part, "WEBP", lossless=True, exact=True)
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError) as e:
        log(f"  left as it is: {f}: {e}")
        part.unlink(missing_ok=True)
        return False
    return True


def compress_run(run_dir: Path) -> tuple[int, int]:
    """Compress a finished run's files; returns their size before and after. Each is replaced only
    once its new form is complete, so one that is cut off here is simply done again."""
    before = after = 0
    for f in _files(run_dir):
        if f.suffix == ".png":
            new = Path(f"{f}.webp")
        elif f.suffix in TEXT:
            new = Path(f"{f}.gz")
        else:
            continue
        size = f.stat().st_size
        part = Path(f"{new}.part")
        if new.suffix == ".webp":
            if not _to_webp(f, part):
                continue
        else:
            with f.open("rb") as src, gzip.open(part, "wb") as dst:
                shutil.copyfileobj(src, dst)
        part.rename(new)
        f.unlink()
        before += size
        after += new.stat().st_size
    (run_dir / MARKER).touch()
    return before, after


def delete_run(run_dir: Path) -> None:
    """It leaves index.json before its files go: the site opens the reports of runs listed there."""
    (run_dir / "run.json").unlink(missing_ok=True)  # already gone if this was cut off here before
    update_index()
    shutil.rmtree(run_dir)


def tidy(paths: Paths, *, let_others_in_s: float = LET_OTHERS_IN_S) -> None:
    now = datetime.now(UTC)
    runs = [d for d in sorted(paths.results.iterdir()) if d.is_dir()]
    expired = [d for d in runs if started(d) < now - timedelta(days=DELETE_AFTER_DAYS)]
    due = [d for d in runs if d not in expired and started(d) < now - timedelta(days=COMPRESS_AFTER_DAYS)
           and not (d / MARKER).exists()]
    log(f"{len(runs)} runs: {len(expired)} to delete, {len(due)} to compress")
    t0, total_before, total_after = time.monotonic(), 0, 0
    for i, d in enumerate(expired + due, 1):
        if i > 1:
            time.sleep(let_others_in_s)
        # The hold lock: a new release or a deploy is about to go.
        if is_held(paths.hold) or paused_or_none(paths) is not None:
            log("the tester is wanted; the rest waits for the next time")
            return
        with flock_if_free(paths.run_lock) as free:
            if not free:
                log("a run is in progress; the rest waits for the next time")
                return
            if d in expired:
                delete_run(d)
                log(f"[{i}/{len(expired) + len(due)}] {d.name}: deleted, older than {DELETE_AFTER_DAYS} days")
                continue
            if json.loads((d / "run.json").read_text())["status"] != "done":
                log(f"[{i}/{len(expired) + len(due)}] {d.name}: not finished, left alone")
                continue
            before, after = compress_run(d)
        total_before += before
        total_after += after
        log(f"[{i}/{len(expired) + len(due)}, {time.monotonic() - t0:.0f}s] {d.name}: "
            f"{before / 1e6:.0f} -> {after / 1e6:.0f} MB")
    log(f"done: {total_before / 1e9:.1f} -> {total_after / 1e9:.1f} GB")
