"""Pick repositories: Python, permissively licensed (checked per repo), actively developed."""

from __future__ import annotations

import csv
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from context_review.github import gh_api
from context_review.gitutil import GitError, git

PERMISSIVE = ("MIT", "Apache-2.0", "BSD-3-Clause", "BSD-2-Clause")
SEARCH_LICENSE = {
    "MIT": "mit",
    "Apache-2.0": "apache-2.0",
    "BSD-3-Clause": "bsd-3-clause",
    "BSD-2-Clause": "bsd-2-clause",
}


@dataclass
class Repo:
    name: str  # owner/name
    license: str  # SPDX id, from the repo's license endpoint
    stars: int
    default_branch: str
    head: str = ""  # pinned commit, set after cloning
    status: str = "candidate"  # "ok" or why it was dropped

    @property
    def dirname(self) -> str:
        return self.name.replace("/", "__")


def search(pushed_since: str, min_stars: int, per_license: int, max_size_mb: int) -> list[Repo]:
    """Top repos by stars for each permissive license. The search qualifier is only a first
    cut: the license is re-checked on each repo's own license endpoint."""
    found: dict[str, Repo] = {}
    for spdx, key in SEARCH_LICENSE.items():
        q = (
            f"language:Python license:{key} stars:>={min_stars} pushed:>={pushed_since} "
            "archived:false fork:false"
        )
        for page in range(1, per_license // 100 + 2):
            got = gh_api(
                "search/repositories",
                {"q": q, "sort": "stars", "order": "desc", "per_page": 100, "page": page},
            )
            items = got["items"]  # type: ignore[index]
            for it in items:
                if it["size"] > max_size_mb * 1024:  # search reports size in KB
                    continue
                if len([r for r in found.values() if r.license == spdx]) >= per_license:
                    break
                found.setdefault(
                    it["full_name"],
                    Repo(it["full_name"], spdx, it["stargazers_count"], it["default_branch"]),
                )
            if len(items) < 100:
                break
    return list(found.values())


def check_license(repo: Repo) -> None:
    """Set the repo's license from GitHub's license endpoint; drop it if not permissive."""
    try:
        got = gh_api(f"repos/{repo.name}/license")
        spdx = got["license"]["spdx_id"]  # type: ignore[index]
    except Exception:
        repo.status = "no_license_file"
        return
    repo.license = spdx
    if spdx not in PERMISSIVE:
        repo.status = f"license_{spdx}"


def clone(repo: Repo, root: Path) -> Path:
    """Bare clone of the default branch, or fetch if already cloned."""
    dest = root / f"{repo.dirname}.git"
    if dest.exists():
        git(dest, "fetch", "-q", "origin", f"+{repo.default_branch}:{repo.default_branch}")
    else:
        root.mkdir(parents=True, exist_ok=True)
        url = f"https://github.com/{repo.name}.git"
        git(
            root,
            "clone",
            "-q",
            "--bare",
            "--single-branch",
            "-b",
            repo.default_branch,
            url,
            dest.name,
        )
    return dest


def qualify(repo: Repo, path: Path, since_ts: int, min_py_files: int, min_commits: int) -> None:
    """Keep repos with a real Python code base and enough commits after the time cut."""
    try:
        repo.head = git(path, "rev-parse", "HEAD").strip()
        files = git(path, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
        n_commits = int(
            git(path, "rev-list", "--count", "--no-merges", f"--since=@{since_ts}", "HEAD")
        )
    except GitError:
        repo.status = "git_error"
        return
    if sum(f.endswith(".py") for f in files) < min_py_files:
        repo.status = "few_py_files"
    elif n_commits < min_commits:
        repo.status = "few_commits_after_cut"
    else:
        repo.status = "ok"


def write_repos(path: Path, repos: list[Repo]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=[x.name for x in fields(Repo)])
        w.writeheader()
        for r in sorted(repos, key=lambda r: r.name.lower()):
            w.writerow(asdict(r))


def read_repos(path: Path) -> list[Repo]:
    with path.open() as f:
        return [Repo(**{**row, "stars": int(row["stars"])}) for row in csv.DictReader(f)]
