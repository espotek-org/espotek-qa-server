"""The release under test, from GitHub: a published release, or a QA release (the
artifacts of a QA Release workflow run, built like a release but without
EspoTek's signatures, and published nowhere)."""

from __future__ import annotations

import hashlib
import re
import shutil
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from .config import PATHS, log
from .download import download, sha256_file


@dataclass(frozen=True)
class Asset:
    name: str
    size: int
    sha256: str
    updated_at: str
    url: str


@dataclass(frozen=True)
class Release:
    repo: str
    tag: str
    name: str
    commit: str
    published_at: str
    signed: bool  # with EspoTek's keys, and notarized: published releases are, QA releases aren't
    assets: dict[str, Asset]

    @property
    def fingerprint(self) -> str:
        """Changes whenever the commit or any asset changes (the tag is rolling)."""
        parts = [self.commit] + sorted(f"{a.name}={a.sha256}" for a in self.assets.values())
        return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]

    def to_json(self) -> dict:
        return {
            "repo": self.repo, "tag": self.tag, "name": self.name, "commit": self.commit,
            "published_at": self.published_at, "fingerprint": self.fingerprint,
            "assets": {n: {"size": a.size, "sha256": a.sha256, "updated_at": a.updated_at}
                       for n, a in self.assets.items()},
        }


def fetch_release(repo: str, tag: str) -> Release:
    r = httpx.get(f"https://api.github.com/repos/{repo}/releases/tags/{tag}",
                  headers={"Accept": "application/vnd.github+json"}, timeout=30)
    r.raise_for_status()
    d = r.json()
    commit = d["target_commitish"]
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(f"{repo}@{tag}: target_commitish {commit!r} is not a commit sha")
    assets = {}
    for a in d["assets"]:
        algo, digest = a["digest"].split(":", 1)
        if algo != "sha256":
            raise ValueError(f"{a['name']}: unexpected digest algorithm {algo}")
        assets[a["name"]] = Asset(a["name"], a["size"], digest, a["updated_at"], a["browser_download_url"])
    return Release(repo, tag, d["name"], commit, d["published_at"], True, assets)


# Release assets are about 300 MB a release and the poll tests every release, so the cache keeps
# what a run used in the last week and nothing older (it held 6 GB after five days on air).
# Everything in it is a download verified against GitHub's digest, so a re-test fetches it again.
CACHE_KEEP_DAYS = 7


def prune_release_cache() -> None:
    """Delete the cached releases and QA-release artifacts that no run has used for
    CACHE_KEEP_DAYS. A file's mtime is when a run last used it: download() touches the
    files it finds cached, and a QA release's assets are unpacked again by every run."""
    cutoff = time.time() - CACHE_KEEP_DAYS * 86400
    freed = 0
    for entry in sorted([*(PATHS.cache / "releases").glob("*"), *(PATHS.cache / "qa-releases").glob("*")]):
        files = [f for f in entry.rglob("*") if f.is_file()]
        if max((f.stat().st_mtime for f in files), default=entry.stat().st_mtime) >= cutoff:
            continue
        freed += sum(f.stat().st_size for f in files)
        shutil.rmtree(entry)
    if freed:
        log(f"cache: freed {freed / 1e9:.1f} GB of releases unused for {CACHE_KEEP_DAYS} days")


def _asset_path(name: str, sha256: str) -> Path:
    # By content: a QA release and a release of the same commit are different builds.
    return PATHS.cache / "releases" / sha256[:16] / name


def fetch_asset(release: Release, name: str) -> Path:
    asset = release.assets[name]
    return download(asset.url, _asset_path(name, asset.sha256), sha256=asset.sha256)


QA_WORKFLOW = "qa-release.yml"
# The events whose runs build the repo's own code: a push to a qa/** branch, or someone with
# write access pressing "Run workflow". A pull_request run builds the PR's code with the PR's
# version of the workflow, and GitHub's branch filter matches a fork's branch name too, so a
# fork PR from a branch named qa/<x> would otherwise supply the build the tester runs.
QA_RUN_EVENTS = ("push", "workflow_dispatch")


def github_token() -> str:
    """Token for the API calls that need one (downloading Actions artifacts, which GitHub
    serves only to an authenticated reader). On the tester it is a fine-grained token that
    can only read espotek-org/labrador's Actions."""
    path = PATHS.home / "secrets" / "github-token"
    if not path.exists():
        raise FileNotFoundError(f"{path} is missing: testing a QA release needs a GitHub token there (mode 600), "
                                "a fine-grained one with read access to the release repo's Actions and nothing else")
    return path.read_text().strip()


def qa_release_run(repo: str, branch: str, runs: list[dict]) -> dict:
    """The newest of `runs` (successful QA Release runs on `branch`, newest first, as GitHub
    lists them) that built the repo's own code."""
    for run in runs:
        if run["event"] in QA_RUN_EVENTS:
            return run
    raise ValueError(f"{repo}: no successful {QA_WORKFLOW} run on {branch} from a push or a manual run "
                     f"(of the newest {len(runs)} successful runs on it, none came from either)")


def qa_repo_and_branch(release_repo: str, ref: str) -> tuple[str, str]:
    """Where a QA release's `ref` (request.Source) is: qa/<name> in the release repo, or
    <owner>:qa/<name> in that owner's fork of it."""
    owner, colon, branch = ref.rpartition(":")
    return (f"{owner}/{release_repo.split('/')[1]}" if colon else release_repo), branch


def fetch_qa_release(release_repo: str, ref: str) -> Release:
    """The newest successful QA Release run on `ref` that built its repo's own code, as a
    Release whose assets are its artifacts' files. Each artifact zip is checked against
    GitHub's digest and unpacked into the asset cache, where fetch_asset() finds it."""
    repo, branch = qa_repo_and_branch(release_repo, ref)
    headers = {"Accept": "application/vnd.github+json", "Authorization": f"Bearer {github_token()}"}
    r = httpx.get(f"https://api.github.com/repos/{repo}/actions/workflows/{QA_WORKFLOW}/runs",
                  params={"branch": branch, "status": "success", "per_page": 100}, headers=headers, timeout=30)
    r.raise_for_status()
    run = qa_release_run(repo, branch, r.json()["workflow_runs"])
    r = httpx.get(f"https://api.github.com/repos/{repo}/actions/runs/{run['id']}/artifacts",
                  params={"per_page": 100}, headers=headers, timeout=30)
    r.raise_for_status()
    assets: dict[str, Asset] = {}
    for art in r.json()["artifacts"]:
        if not art["name"].startswith("asset-"):
            continue
        if art["expired"]:
            raise ValueError(f"{repo} run {run['id']}: artifact {art['name']} has expired")
        algo, digest = art["digest"].split(":", 1)
        if algo != "sha256":
            raise ValueError(f"{art['name']}: unexpected digest algorithm {algo}")
        archive = download(art["archive_download_url"],
                           PATHS.cache / "qa-releases" / str(run["id"]) / f"{art['name']}.zip",
                           sha256=digest, headers=headers)
        with zipfile.ZipFile(archive) as z:
            for member in z.infolist():
                # The release job publishes each artifact's files flat (dist/*), so a path would be a bug.
                if "/" in member.filename:
                    raise ValueError(f"{art['name']}: unexpected path {member.filename!r} in the artifact")
                if member.filename in assets:
                    raise ValueError(f"{member.filename} is in more than one artifact")
                tmp = PATHS.cache / "qa-releases" / str(run["id"]) / member.filename
                with z.open(member) as src, tmp.open("wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                sha = sha256_file(tmp)
                dest = _asset_path(member.filename, sha)
                dest.parent.mkdir(parents=True, exist_ok=True)
                tmp.replace(dest)
                assets[member.filename] = Asset(member.filename, member.file_size, sha, art["updated_at"],
                                                art["archive_download_url"])
    if not assets:
        raise ValueError(f"{repo} run {run['id']}: no asset-* artifacts")
    log(f"QA release: {QA_WORKFLOW} run {run['id']} on {branch} @ {run['head_sha'][:12]}, {len(assets)} assets")
    return Release(repo, ref, f"QA Release run {run['run_number']} ({run['html_url']})", run["head_sha"],
                   run["updated_at"], False, assets)
