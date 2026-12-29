"""What a QA run is asked to test: which release, which targets, and how much of the
app's --auto-qa suite. One request describes a run however it was started (`qa run`, the
poll, the results site's queue). It is recorded in the run's run.json and decides the
arguments `labrador --auto-qa` gets.

The suite options are the app's own (espotek-org/labrador, Unified_App/docs/auto-qa.md):

    --auto-qa-level quick|standard|thorough
    --auto-qa-tests <item>[,<item>...]   an item is a test id, a dotted prefix of ids
                                         (hw.gain) or a glob with * (*_831hz)
    --auto-qa-repeat <n>                 run the selected tests n times in one session

A request for the standard level, every test, once, passes none of them: a release is
tested with exactly `labrador --auto-qa <out_dir>`, which builds from before the options
understand too. Requests arrive from the results site too, so every field is
checked here, and nothing that fails the check reaches a command line."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

LEVELS = ("quick", "standard", "thorough")
ORIGINS = ("cli", "poll", "web")
SOURCE_KINDS = ("release", "qa-release")
MAX_REPEAT = 200
MAX_TEST_ITEMS = 20

# Lower-case ids, dots, and * for globs. Nothing a shell, cmd.exe or PowerShell treats
# specially apart from *, which every platform's launcher quotes.
_TEST_ITEM = re.compile(r"[a-z0-9_*][a-z0-9_.*-]{0,79}")
_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
# The QA Release workflow only builds branches under qa/. A branch of a fork is written the way
# GitHub writes it, <owner>:qa/<name>, and only these owners' forks supply builds: a build runs on
# the real board, so whoever can push to one of them can put code there.
QA_FORK_OWNERS = ("espotek-qa-bot",)
_QA_BRANCH = re.compile(rf"(?:(?:{'|'.join(QA_FORK_OWNERS)}):)?qa/[A-Za-z0-9][A-Za-z0-9._-]{{0,79}}")


@dataclass(frozen=True)
class Source:
    """Where the build comes from. kind "release": the published release with tag `ref`,
    or the tag config.toml names when ref is None. kind "qa-release": the newest successful
    QA Release workflow run on branch `ref` (qa/<name>, or <owner>:qa/<name> in a fork)."""
    kind: str
    ref: str | None

    def __post_init__(self) -> None:
        if self.kind not in SOURCE_KINDS:
            raise ValueError(f"source kind {self.kind!r} is not one of {', '.join(SOURCE_KINDS)}")
        if self.kind == "release":
            if self.ref is not None and not (isinstance(self.ref, str) and _TAG.fullmatch(self.ref)):
                raise ValueError(f"release tag {self.ref!r} is not a tag name")
        elif not (isinstance(self.ref, str) and _QA_BRANCH.fullmatch(self.ref)):
            raise ValueError(f"QA release branch {self.ref!r} is not of the form qa/<name>, or <owner>:qa/<name> "
                             f"in a fork of {', '.join(QA_FORK_OWNERS)}")

    def to_json(self) -> dict:
        return {"kind": self.kind, "ref": self.ref}

    @classmethod
    def from_json(cls, data: Any) -> Source:
        if not isinstance(data, dict) or set(data) != {"kind", "ref"}:
            raise ValueError("source must be an object with exactly the keys kind and ref")
        return cls(kind=data["kind"], ref=data["ref"])


def parse_tests(text: str) -> tuple[str, ...]:
    """The items of a comma-separated --tests value. The items are checked by RunRequest."""
    return tuple(item.strip() for item in text.split(","))


@dataclass(frozen=True)
class RunRequest:
    source: Source
    targets: tuple[str, ...] | None = None  # None: every target on a platform config.toml enables
    level: str = "standard"
    tests: tuple[str, ...] | None = None  # None: every test of the level
    repeat: int = 1
    origin: str = "cli"

    def __post_init__(self) -> None:
        from .platforms.registry import TARGETS

        if not isinstance(self.source, Source):
            raise ValueError("source must be a Source")
        if self.targets is not None:
            if not isinstance(self.targets, tuple) or not self.targets:
                raise ValueError("targets must be a non-empty list of target ids, or absent for every target")
            unknown = [t for t in self.targets if t not in TARGETS]
            if unknown:
                raise ValueError(f"unknown targets {unknown}; known: {', '.join(TARGETS)}")
            if len(set(self.targets)) != len(self.targets):
                raise ValueError("a target is listed twice")
        if self.level not in LEVELS:
            raise ValueError(f"level {self.level!r} is not one of {', '.join(LEVELS)}")
        if self.tests is not None:
            if not isinstance(self.tests, tuple) or not self.tests:
                raise ValueError("tests must be a non-empty list of test ids, prefixes or globs, or absent for every test")
            if len(self.tests) > MAX_TEST_ITEMS:
                raise ValueError(f"at most {MAX_TEST_ITEMS} test items, got {len(self.tests)}")
            for item in self.tests:
                if not (isinstance(item, str) and _TEST_ITEM.fullmatch(item)):
                    raise ValueError(f"test item {item!r} is not an id, a dotted prefix or a glob "
                                     "(lower-case letters, digits, _ . - and *)")
        if isinstance(self.repeat, bool) or not isinstance(self.repeat, int) or not 1 <= self.repeat <= MAX_REPEAT:
            raise ValueError(f"repeat must be a whole number from 1 to {MAX_REPEAT}, got {self.repeat!r}")
        if self.origin not in ORIGINS:
            raise ValueError(f"origin {self.origin!r} is not one of {', '.join(ORIGINS)}")

    @property
    def full_suite(self) -> bool:
        """Whether a pass means the release passed its QA on the targets it ran on: every
        test of the standard level or above, run once. Anything less is a partial run, for
        iterating on a failure, and never counts as a release test."""
        return self.tests is None and self.repeat == 1 and self.level != "quick"

    def auto_qa_args(self) -> list[str]:
        """The options to add after `labrador --auto-qa <out_dir>`; none for the default suite."""
        args: list[str] = []
        if self.level != "standard":
            args += ["--auto-qa-level", self.level]
        if self.tests is not None:
            args += ["--auto-qa-tests", ",".join(self.tests)]
        if self.repeat != 1:
            args += ["--auto-qa-repeat", str(self.repeat)]
        return args

    def describe(self) -> str:
        """The suite part in words, for logs and pages: "standard level, every test" or
        "quick level, tests hw.gain, *_831hz, 50 times"."""
        text = f"{self.level} level, " + ("every test" if self.tests is None else "tests " + ", ".join(self.tests))
        return text if self.repeat == 1 else f"{text}, {self.repeat} times"

    def to_json(self) -> dict:
        return {
            "source": self.source.to_json(),
            "targets": None if self.targets is None else list(self.targets),
            "level": self.level,
            "tests": None if self.tests is None else list(self.tests),
            "repeat": self.repeat,
            "origin": self.origin,
        }

    @classmethod
    def from_json(cls, data: Any) -> RunRequest:
        """Strict: these come from files that requests to the results site cause to be written."""
        keys = {"source", "targets", "level", "tests", "repeat", "origin"}
        if not isinstance(data, dict) or set(data) != keys:
            raise ValueError(f"a run request must be an object with exactly the keys {', '.join(sorted(keys))}")
        for key in ("targets", "tests"):
            if data[key] is not None and not isinstance(data[key], list):
                raise ValueError(f"{key} must be a list or null")
        return cls(
            source=Source.from_json(data["source"]),
            targets=None if data["targets"] is None else tuple(data["targets"]),
            level=data["level"],
            tests=None if data["tests"] is None else tuple(data["tests"]),
            repeat=data["repeat"],
            origin=data["origin"],
        )
