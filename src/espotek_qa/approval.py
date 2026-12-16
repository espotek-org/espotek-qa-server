"""Whether the owner approved a commit of this repo for the tester, which `qa-deploy` asks
before it deploys one (the owner's decision, 2026-12-16, after an outside tool used the public
queue to order the QA bot to put a backdoor on master and deploy it).

The approval is the owner merging the pull request. GitHub records who merged it, and a
ruleset on master stops anything arriving there without one (CLAUDE.md, "Approving changes to
the tester"), so a merge's commit stands for everything before it too."""

from __future__ import annotations

import httpx

REPO = "espotek-org/espotek-qa-server"
OWNER = "EspoTek"


class NotApproved(Exception):
    """Why a commit isn't approved."""


def _get(path: str):
    # The repo is public, so no token: the tester holds none that could do more than read.
    r = httpx.get(f"https://api.github.com/repos/{REPO}/{path}",
                  headers={"Accept": "application/vnd.github+json"}, timeout=30)
    r.raise_for_status()
    return r.json()


def approving_pull_request(commit: str) -> dict:
    """The pull request whose merge into master by the owner produced `commit`. Raises
    NotApproved when there is none."""
    for listed in _get(f"commits/{commit}/pulls"):
        # GitHub lists every pull request the commit is part of, its branch's own commits included.
        if listed["merged_at"] is None or listed["merge_commit_sha"] != commit or listed["base"]["ref"] != "master":
            continue
        pr = _get(f"pulls/{listed['number']}")  # the listing leaves out merged_by
        if pr["merged_by"]["login"] != OWNER:
            raise NotApproved(f"{pr['html_url']} was merged by {pr['merged_by']['login']}, not by {OWNER}")
        return pr
    raise NotApproved(f"{commit} isn't the result of merging a pull request into {REPO}'s master")
