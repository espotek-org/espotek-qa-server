import pytest

from espotek_qa.release import qa_release_run, qa_repo_and_branch
from espotek_qa.request import Source


def run(id: int, event: str) -> dict:
    return {"id": id, "event": event}


def test_a_qa_release_is_built_from_a_push_or_a_manual_run():
    assert qa_release_run("o/r", "qa/x", [run(1, "push")])["id"] == 1
    assert qa_release_run("o/r", "qa/x", [run(2, "workflow_dispatch"), run(1, "push")])["id"] == 2


def test_a_pull_request_run_never_supplies_the_build():
    # GitHub's branch filter matches a fork's branch name, and a pull_request run builds the
    # PR's code with the PR's version of the workflow, so a fork PR from a branch named qa/x
    # would otherwise be the newest successful run on qa/x
    runs = [run(3, "pull_request"), run(2, "pull_request_target"), run(1, "push")]
    assert qa_release_run("o/r", "qa/x", runs)["id"] == 1
    with pytest.raises(ValueError, match="no successful qa-release.yml run on qa/x from a push"):
        qa_release_run("o/r", "qa/x", runs[:2])
    with pytest.raises(ValueError, match="no successful"):
        qa_release_run("o/r", "qa/x", [])


@pytest.mark.parametrize("ref, repo", [("qa/x", "espotek-org/labrador"), ("espotek-qa-bot:qa/x", "espotek-qa-bot/labrador")])
def test_the_qa_bots_builds_come_from_its_fork(ref, repo):
    assert qa_repo_and_branch("espotek-org/labrador", Source("qa-release", ref).ref) == (repo, "qa/x")
