import pytest

from espotek_qa.request import MAX_REPEAT, RunRequest, Source, parse_tests

RELEASE = Source("release", None)


def test_the_default_request_adds_no_arguments():
    # `labrador --auto-qa <out_dir>` alone is the release contract, and what old builds understand.
    r = RunRequest(RELEASE)
    assert r.auto_qa_args() == []
    assert r.full_suite
    assert r.describe() == "standard level, every test"


def test_suite_options_become_arguments():
    r = RunRequest(RELEASE, level="quick", tests=parse_tests("hw.gain, *_831hz"), repeat=50)
    assert r.auto_qa_args() == ["--auto-qa-level", "quick", "--auto-qa-tests", "hw.gain,*_831hz",
                                "--auto-qa-repeat", "50"]
    assert not r.full_suite
    assert r.describe() == "quick level, tests hw.gain, *_831hz, 50 times"


@pytest.mark.parametrize("partial", [{"tests": ("hw.gain",)}, {"repeat": 2}, {"level": "quick"}])
def test_anything_less_than_the_whole_suite_once_is_partial(partial):
    assert not RunRequest(RELEASE, **partial).full_suite


def test_thorough_is_a_full_suite():
    assert RunRequest(RELEASE, level="thorough").full_suite


def test_json_round_trip():
    r = RunRequest(Source("qa-release", "qa/suite-next"), targets=("windows11", "macos"), level="thorough",
                   tests=("hw.transport.iso6",), repeat=3, origin="web")
    assert RunRequest.from_json(r.to_json()) == r


@pytest.mark.parametrize("item", ["hw.gain; rm -rf /", "$(reboot)", "HW.GAIN", "hw gain", "-x", ".hidden", "a" * 81,
                                  "hw.gain|x", 'hw"gain', "hw.gain&", "", "hw.gain\n"])
def test_test_items_that_could_reach_a_shell_are_refused(item):
    with pytest.raises(ValueError):
        RunRequest(RELEASE, tests=(item,))


@pytest.mark.parametrize("fields", [
    {"level": "extreme"},
    {"repeat": 0}, {"repeat": MAX_REPEAT + 1}, {"repeat": True}, {"repeat": "3"}, {"repeat": 2.0},
    {"targets": ()}, {"targets": ("windows12",)}, {"targets": ("macos", "macos")}, {"targets": ["macos"]},
    {"tests": ()}, {"tests": tuple(f"t{i}" for i in range(21))}, {"tests": "hw.gain"},
    {"origin": "bot"},
])
def test_bad_fields_are_refused(fields):
    with pytest.raises(ValueError):
        RunRequest(RELEASE, **fields)


@pytest.mark.parametrize("kind, ref", [
    ("qa-release", "unified-app"), ("qa-release", "qa/"), ("qa-release", "stranger:qa/x"),
    ("qa-release", "espotek-qa-bot:master"), ("qa-release", "espotek-qa-bot:stranger:qa/x"), ("qa-release", None), ("qa-release", "qa/a b"),
    ("qa-release", "qa/../x"), ("release", "v1 --upload-pack=x"), ("release", ""), ("branch", "qa/x"),
])
def test_bad_sources_are_refused(kind, ref):
    with pytest.raises(ValueError):
        Source(kind, ref)


@pytest.mark.parametrize("data", [
    None, [], "release",
    {"source": {"kind": "release", "ref": None}},  # keys missing
    {"source": {"kind": "release", "ref": None}, "targets": None, "level": "standard", "tests": None, "repeat": 1,
     "origin": "web", "argv": ["rm"]},  # an extra key
    {"source": {"kind": "release"}, "targets": None, "level": "standard", "tests": None, "repeat": 1,
     "origin": "web"},
    {"source": {"kind": "release", "ref": None}, "targets": "macos", "level": "standard", "tests": None,
     "repeat": 1, "origin": "web"},
])
def test_from_json_is_strict(data):
    with pytest.raises(ValueError):
        RunRequest.from_json(data)
