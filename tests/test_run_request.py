"""How a run request gets from `qa run`'s options to the app's command line, and how the
app's report is checked against it (the contract's section 8)."""

import pytest

from espotek_qa.cli import build_parser, request_from_args
from espotek_qa.request import RunRequest, Source
from espotek_qa.runner import auto_qa_argv, index_entry, options_refused, report_differences

RELEASE = Source("release", None)


def parse(*argv: str) -> RunRequest:
    args = build_parser().parse_args(["run", *argv])
    return request_from_args(args.parser, args, "cli")


def test_qa_run_with_no_options_is_the_default_request():
    assert parse() == RunRequest(RELEASE, origin="cli")


def test_qa_run_options_become_the_request():
    r = parse("--qa-release", "qa/suite-next", "--targets", "windows11,macos", "--level", "quick",
              "--tests", "hw.gain, *_831hz", "--repeat", "50")
    assert r == RunRequest(Source("qa-release", "qa/suite-next"), targets=("windows11", "macos"), level="quick",
                           tests=("hw.gain", "*_831hz"), repeat=50, origin="cli")
    assert parse("--tag", "v2.0").source == Source("release", "v2.0")


@pytest.mark.parametrize("argv, message", [
    (["--level", "extreme"], "level 'extreme' is not one of"),
    (["--repeat", "0"], "repeat must be a whole number"),
    (["--repeat", "two"], "invalid int value"),
    (["--tests", "hw.gain;reboot"], "is not an id"),
    (["--tests", ""], "is not an id"),
    (["--targets", "windows12"], "unknown targets"),
    (["--targets", ""], "unknown targets"),
    (["--qa-release", "unified-app"], "is not of the form qa/<name>"),
    (["--tag", "t", "--qa-release", "qa/x"], "not allowed with argument"),
])
def test_a_bad_value_is_a_usage_error(argv, message, capsys):
    with pytest.raises(SystemExit) as e:
        parse(*argv)
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert err.startswith("usage: ") and message in err


def test_the_default_request_runs_exactly_auto_qa_out_dir():
    assert auto_qa_argv("/usr/bin/labrador", "/home/qa/qa-run/out", RunRequest(RELEASE)) == [
        "/usr/bin/labrador", "--auto-qa", "/home/qa/qa-run/out"]


def test_suite_options_follow_the_out_dir():
    r = RunRequest(RELEASE, level="thorough", tests=("hw.transport.iso6",), repeat=3)
    assert auto_qa_argv(r"C:\x\labrador.exe", r"C:\out", r) == [
        r"C:\x\labrador.exe", "--auto-qa", r"C:\out", "--auto-qa-level", "thorough",
        "--auto-qa-tests", "hw.transport.iso6", "--auto-qa-repeat", "3"]


def schema3(**fields) -> dict:
    return {"schema_version": 3, "level": "standard", "selection": None, "repeat": 1} | fields


def test_the_default_request_accepts_any_report():
    # Old releases are re-tested with the default request, and their reports predate schema 3.
    assert report_differences(RunRequest(RELEASE), {"schema_version": 1}) == []
    assert report_differences(RunRequest(RELEASE), {"schema_version": 2}) == []


def test_a_report_that_echoes_the_request_matches():
    r = RunRequest(RELEASE, level="quick", tests=("hw.gain", "*_831hz"), repeat=50)
    assert report_differences(r, schema3(level="quick", selection=["hw.gain", "*_831hz"], repeat=50)) == []


def test_a_report_from_before_schema_3_cannot_show_it_ran_a_partial_suite():
    [difference] = report_differences(RunRequest(RELEASE, repeat=2), {"schema_version": 2})
    assert "schema 2 report" in difference and "standard level, every test, 2 times" in difference


def test_each_field_that_differs_is_named():
    r = RunRequest(RELEASE, level="quick", tests=("hw.gain",), repeat=5)
    assert report_differences(r, schema3(selection=["hw.gain"], repeat=1)) == [
        "level is 'standard' where the request asked for 'quick'",
        "repeat is 1 where the request asked for 5"]


def test_a_build_without_the_options_is_named_as_such():
    log = "labrador 2.0.43\nlabrador: unknown option --auto-qa-level\n"
    problem = options_refused(["--auto-qa-level", "quick"], log)
    assert problem.startswith("this build does not support the suite options --auto-qa-level quick")
    assert "'labrador: unknown option --auto-qa-level'" in problem


def test_a_refused_selection_quotes_the_apps_reason():
    log = "labrador: --auto-qa-tests: hw.nothing matches no test of level quick\n"
    problem = options_refused(["--auto-qa-tests", "hw.nothing"], log)
    assert problem.startswith("--auto-qa refused the options --auto-qa-tests hw.nothing and exited 2")
    assert "matches no test of level quick" in problem


def run_json(request: dict | None) -> dict:
    return {"run_id": "r", "status": "done", "result": "pass", "started_at": "s", "finished_at": "f",
            "release": {"commit": "c" * 40, "tag": "t"}, "request": request,
            "targets": [{"id": "macos", "status": "done", "result": "pass", "counts": None, "progress": None}]}


def test_the_index_labels_a_partial_run():
    entry = index_entry(run_json(RunRequest(RELEASE, tests=("hw.gain",), origin="web").to_json()))
    assert entry["full_suite"] is False and entry["suite"] == "standard level, tests hw.gain"
    entry = index_entry(run_json(RunRequest(RELEASE, origin="poll").to_json()))
    assert entry["full_suite"] is True


def test_a_run_from_before_requests_has_no_label():
    entry = index_entry(run_json(None))
    assert entry["full_suite"] is None and entry["suite"] is None
