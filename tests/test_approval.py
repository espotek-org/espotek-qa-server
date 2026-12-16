"""Which commits the owner has approved for the tester. The responses have the shape GitHub
gave for espotek-org/labrador's pull requests on 2026-12-16 (the fields used, and merged_by
missing from the listing as it is there)."""

import pytest

from espotek_qa import approval
from espotek_qa.approval import NotApproved, approving_pull_request

SHA = "87210891a282dc6bb61ce6280ff18160886852aa"


def listed(**changes) -> dict:
    return {"number": 7, "merged_at": "2026-12-16T06:22:45Z", "merge_commit_sha": SHA,
            "base": {"ref": "master"}} | changes


def github(monkeypatch, pulls: list[dict], merged_by: str = "EspoTek") -> None:
    responses = {f"commits/{SHA}/pulls": pulls,
                 "pulls/7": {"html_url": "https://github.com/x/pull/7", "merged_by": {"login": merged_by}}}
    monkeypatch.setattr(approval, "_get", responses.__getitem__)


def test_the_owners_merge_is_the_approval(monkeypatch):
    github(monkeypatch, [listed()])
    assert approving_pull_request(SHA)["merged_by"]["login"] == "EspoTek"


@pytest.mark.parametrize("pulls", [
    [],  # pushed to master directly
    [listed(merged_at=None)],  # still open, or closed without merging
    [listed(merge_commit_sha="f" * 40)],  # one of the branch's own commits, not what the merge made
    [listed(base={"ref": "some-branch"})],  # merged somewhere else
])
def test_a_commit_no_merge_into_master_produced_is_refused(monkeypatch, pulls):
    github(monkeypatch, pulls)
    with pytest.raises(NotApproved, match="isn't the result of merging a pull request"):
        approving_pull_request(SHA)


@pytest.mark.parametrize("who", ["espotek-qa-bot", "mallory"])
def test_someone_elses_merge_is_not_the_owners_approval(monkeypatch, who):
    github(monkeypatch, [listed()], merged_by=who)
    with pytest.raises(NotApproved, match=f"merged by {who}, not by EspoTek"):
        approving_pull_request(SHA)
