"""SZZ over one repository: find fix commits, blame the lines they change, and record
enough about every blamed commit to filter it later without touching git again."""

from __future__ import annotations

import random
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from context_review import classify
from context_review.gitutil import GitError, blame, commit_diff, git

REVERT_RE = re.compile(r"This reverts commit ([0-9a-f]{7,40})")


@dataclass
class Commit:
    sha: str
    n_parents: int
    author_ts: int
    commit_ts: int
    subject: str
    n_files: int = 0
    n_lines: int = 0  # added + deleted, all files
    n_renames: int = 0
    reverts: str | None = None  # sha this commit reverts
    # filled in only for commits that need it (blamed ones and clean candidates)
    n_source_files: int | None = None
    n_test_files: int | None = None
    source_code_lines: int | None = None  # added code lines in source files
    cosmetic_source_lines: int | None = None  # of those, cosmetic (moved / reformatted)
    source_paths: list[str] | None = None  # source files changed (new paths)


def list_commits(repo: Path, since_ts: int, until_ts: int | None = None) -> dict[str, Commit]:
    """Non-merge commits on HEAD committed in [since, until), with size stats."""
    args = ["log", "--no-merges", "-M", "--numstat", f"--since=@{since_ts}"]
    if until_ts is not None:
        args.append(f"--until=@{until_ts}")
    out = git(repo, *args, "--format=%x1e%H%x00%P%x00%at%x00%ct%x00%s%x00%b%x1f", "HEAD")
    commits: dict[str, Commit] = {}
    for record in out.split("\x1e")[1:]:
        head, _, stats = record.partition("\x1f")
        sha, parents, at, ct, subject, body = head.split("\x00", 5)
        m = REVERT_RE.search(body)
        c = Commit(sha, len(parents.split()), int(at), int(ct), subject, reverts=m and m[1])
        for line in stats.strip().splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            c.n_files += 1
            c.n_lines += sum(int(x) for x in parts[:2] if x.isdigit())
            c.n_renames += "=>" in parts[2]
        commits[sha] = c
    return commits


def describe(repo: Path, c: Commit) -> None:
    """Fill in the source/test/cosmetic stats of a commit from its diff."""
    files = commit_diff(repo, c.sha)
    cosmetic = classify.cosmetic_lines(files)
    c.n_source_files = sum(classify.is_source_path(f.new_path or f.old_path) for f in files)
    c.n_test_files = sum(
        classify.is_test_path(f.new_path or f.old_path or "")
        for f in files
        if (f.new_path or f.old_path or "").endswith(".py")
    )
    code = [
        (f.new_path, n)
        for f in files
        if classify.is_source_path(f.new_path)
        for n, t in f.added
        if classify.is_code_line(t)
    ]
    c.source_paths = sorted(
        {p for f in files if classify.is_source_path(p := f.new_path or f.old_path)}
    )
    c.source_code_lines = len(code)
    c.cosmetic_source_lines = sum(k in cosmetic for k in code)


def commit_info(repo: Path, shas: list[str]) -> dict[str, tuple[int, int, int]]:
    """(number of parents, author ts, commit ts) for commits outside the listed range."""
    info: dict[str, tuple[int, int, int]] = {}
    for i in range(0, len(shas), 200):
        out = git(repo, "show", "-s", "--format=%H %at %ct %P", *shas[i : i + 200])
        for line in out.splitlines():
            sha, at, ct, *parents = line.split()
            info[sha] = (len(parents), int(at), int(ct))
    return info


@dataclass
class Fix:
    sha: str
    commit_ts: int
    status: str  # "ok" or why the fix is not used for tasks
    # (blamed commit, its path, its line no, line is cosmetic in that commit)
    blamed: list[tuple[str, str, int, bool]] = field(default_factory=list)
    source_paths: list[str] = field(default_factory=list)  # source files the fix changes


def blame_fix(repo: Path, c: Commit) -> tuple[list[tuple[str, str, int]], list[str]]:
    """Blame the code lines a fix deletes or changes in source files, at the fix's parent.
    Also returns the source files the fix changes."""
    parent = f"{c.sha}^"
    out = []
    files = commit_diff(repo, c.sha)
    paths = sorted({p for f in files if classify.is_source_path(p := f.new_path or f.old_path)})
    for f in files:
        path = f.old_path
        if path is None or not classify.is_source_path(path):
            continue
        lines = [n for n, t in f.deleted if classify.is_code_line(t)]
        try:
            blamed = blame(repo, parent, path, lines)
        except GitError:
            continue  # e.g. a path git cannot follow; counted as unblamed
        out += [(b.sha, b.orig_path, b.orig_line) for b in blamed.values() if not b.boundary]
    return out, paths


def mine_repo(
    repo: Path, since_ts: int, until_ts: int, clean_until_ts: int, max_fix_files: int
) -> dict:
    """Everything the dataset builder needs from one repo, as plain JSON-able data."""
    head = git(repo, "rev-parse", "HEAD").strip()
    commits = list_commits(repo, since_ts, until_ts)
    fixes: list[Fix] = []
    for c in sorted(commits.values(), key=lambda c: c.commit_ts):
        if not classify.is_fix_subject(c.subject):
            continue
        fix = Fix(c.sha, c.commit_ts, "ok")
        if c.n_files > max_fix_files:
            fix.status = "huge_fix"
        blamed, fix.source_paths = blame_fix(repo, c)
        if not blamed and fix.status == "ok":
            fix.status = "no_deleted_source_lines"
        fix.blamed = [(sha, path, n, False) for sha, path, n in blamed]
        fixes.append(fix)

    # Describe every blamed commit in range, and every clean candidate.
    blamed_shas = {b[0] for f in fixes for b in f.blamed}
    for sha in blamed_shas & commits.keys():
        describe(repo, commits[sha])
    for c in commits.values():
        if c.commit_ts < clean_until_ts and c.n_source_files is None:
            describe(repo, c)

    # Mark blamed lines that were only moved or reformatted in the blamed commit.
    cosmetic_cache: dict[str, set[tuple[str, int]]] = {}
    for f in fixes:
        marked = []
        for sha, path, n, _ in f.blamed:
            if sha in commits:
                if sha not in cosmetic_cache:
                    cosmetic_cache[sha] = classify.cosmetic_lines(commit_diff(repo, sha))
                marked.append((sha, path, n, (path, n) in cosmetic_cache[sha]))
            else:
                marked.append((sha, path, n, False))
        f.blamed = marked

    outside = sorted(blamed_shas - commits.keys())
    return {
        "head": head,
        "since_ts": since_ts,
        "until_ts": until_ts,
        "clean_until_ts": clean_until_ts,
        "commits": {sha: asdict(c) for sha, c in commits.items()},
        "outside": {sha: list(v) for sha, v in commit_info(repo, outside).items()},
        "fixes": [asdict(f) for f in fixes],
    }


def lag_pairs(
    repo: Path, since_ts: int, until_ts: int, max_fix_files: int, sample: float, seed: str
) -> list[tuple[str, int, int]]:
    """(blamed commit, its commit ts, fix ts) for a seeded sample of the fix commits in
    [since, until). Sampling fixes at one fixed rate keeps the lag distribution unbiased."""
    rng = random.Random(seed)
    commits = list_commits(repo, since_ts, until_ts)
    pairs: set[tuple[str, int]] = set()
    for c in sorted(commits.values(), key=lambda c: c.sha):
        if (
            classify.is_fix_subject(c.subject)
            and c.n_files <= max_fix_files
            and rng.random() < sample
        ):
            blamed, _ = blame_fix(repo, c)
            pairs |= {(sha, c.commit_ts) for sha, _, _ in blamed}
    shas = sorted({sha for sha, _ in pairs})
    ts = {sha: c.commit_ts for sha, c in commits.items()}
    ts |= {sha: v[2] for sha, v in commit_info(repo, [s for s in shas if s not in ts]).items()}
    return sorted((sha, ts[sha], fix_ts) for sha, fix_ts in pairs if sha in ts)
