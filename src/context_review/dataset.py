"""Turn mined SZZ output into review tasks: bug-introducing commits with their defect lines,
and clean commits, each step of the funnel counted."""

from __future__ import annotations

import random
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from context_review.classify import is_format_subject
from context_review.study import DataConfig


@dataclass
class Task:
    id: str  # owner/name@sha12
    repo: str
    sha: str
    kind: str  # "bug" or "clean"
    author_ts: int
    commit_ts: int
    n_files: int
    n_lines: int
    # path -> sorted line numbers in this commit's version of the file (bugs only)
    defect_lines: dict[str, list[int]] = field(default_factory=dict)
    fixes: list[str] = field(default_factory=list)  # fix commit shas (bugs only)
    fix_ts: list[int] = field(default_factory=list)
    fix_scope: str = ""  # bugs: "local" if the fix changes only source files this commit did
    split: str = ""
    pr: int | None = None


def commit_filter(c: dict, cfg: DataConfig) -> str:
    """Why a commit cannot be a review task, or "" if it can. Order matters only for the
    counts: each commit is charged to the first rule it fails."""
    if c["n_parents"] != 1:
        return "merge_or_root"
    if min(c["author_ts"], c["commit_ts"]) < cfg.time_cut_ts:
        return "before_time_cut"
    if c["n_files"] > cfg.max_files:
        return "huge_files"
    if c["n_lines"] > cfg.max_changed_lines:
        return "huge_lines"
    if c["n_renames"] >= cfg.mass_rename_min and c["n_renames"] * 2 >= c["n_files"]:
        return "mass_rename"
    if not c["n_source_files"]:
        return "test_only" if c["n_test_files"] else "docs_or_non_python_only"
    if c["format_subject"] or (
        c["source_code_lines"] and c["cosmetic_source_lines"] == c["source_code_lines"]
    ):
        return "format_or_move_only"
    return ""


def _commit(mined: dict, sha: str) -> dict | None:
    """A commit's record, or a minimal one for commits outside the mined range."""
    if sha in mined["commits"]:
        return mined["commits"][sha]
    if sha in mined["outside"]:
        n_parents, at, ct = mined["outside"][sha]
        return {"n_parents": n_parents, "author_ts": at, "commit_ts": ct}
    return None


def build_repo(repo: str, mined: dict, cfg: DataConfig, counts: Counter) -> tuple[list, list]:
    """Bug and clean tasks for one repo, before the per-repo cap."""
    for c in mined["commits"].values():
        c.setdefault("format_subject", is_format_subject(c["subject"]))

    # 1. fixes
    lines_by_bic: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    fixes_by_bic: dict[str, dict[str, int]] = defaultdict(dict)
    fix_paths_by_bic: dict[str, set[str]] = defaultdict(set)
    candidates: set[str] = set()  # commits blamed by a kept fix
    ever_blamed: set[str] = set()  # by any fix, before any rule: for the clean check
    for fix in mined["fixes"]:
        counts["fix_commits"] += 1
        ever_blamed |= {b[0] for b in fix["blamed"]}
        if fix["status"] != "ok":
            counts[f"fix_drop_{fix['status']}"] += 1
            continue
        if len({b[0] for b in fix["blamed"]}) > cfg.max_bics_per_fix:
            counts["fix_drop_diffuse"] += 1
            continue
        counts["fix_kept"] += 1
        candidates |= {b[0] for b in fix["blamed"]}
        for sha, path, line, cosmetic in fix["blamed"]:
            counts["blamed_lines"] += 1
            if cosmetic:
                counts["blamed_lines_drop_cosmetic"] += 1
                continue
            lines_by_bic[sha][path].add(line)
            fixes_by_bic[sha][fix["sha"]] = fix["commit_ts"]
            fix_paths_by_bic[sha] |= set(fix["source_paths"])

    # 2. bug-introducing commits
    bugs = []
    for sha in sorted(candidates):
        counts["bic_candidates"] += 1
        if sha not in lines_by_bic:
            counts["bic_drop_cosmetic_blame_only"] += 1
            continue
        c = _commit(mined, sha)
        if c is None:
            counts["bic_drop_unknown_commit"] += 1
            continue
        # Commits outside the mined range are merges or were committed before the time cut.
        why = (
            commit_filter(c, cfg)
            if "n_files" in c
            else ("merge_or_root" if c["n_parents"] != 1 else "before_time_cut")
        )
        if why:
            counts[f"bic_drop_{why}"] += 1
            continue
        counts["bic_kept"] += 1
        fixes = fixes_by_bic[sha]
        bugs.append(
            Task(
                id=f"{repo}@{sha[:12]}",
                repo=repo,
                sha=sha,
                kind="bug",
                author_ts=c["author_ts"],
                commit_ts=c["commit_ts"],
                n_files=c["n_files"],
                n_lines=c["n_lines"],
                defect_lines={p: sorted(ls) for p, ls in sorted(lines_by_bic[sha].items())},
                fixes=sorted(fixes, key=lambda s: fixes[s]),
                fix_ts=sorted(fixes.values()),
                fix_scope="local"
                if fix_paths_by_bic[sha] <= set(c["source_paths"] or [])
                else "nonlocal",
            )
        )

    # 3. clean commits: old enough that a fix had N months to show up, never blamed by any
    # fix, never reverted
    reverted = {c["reverts"] for c in mined["commits"].values() if c["reverts"]}
    clean = []
    for sha, c in sorted(mined["commits"].items()):
        if c["commit_ts"] >= cfg.clean_until_ts:
            continue
        counts["clean_candidates"] += 1
        why = commit_filter(c, cfg)
        if not why and any(sha.startswith(r) for r in reverted):
            why = "reverted"
        if not why and sha in ever_blamed:
            why = "blamed_by_a_fix"
        if why:
            counts[f"clean_drop_{why}"] += 1
            continue
        counts["clean_kept"] += 1
        clean.append(
            Task(
                id=f"{repo}@{sha[:12]}",
                repo=repo,
                sha=sha,
                kind="clean",
                author_ts=c["author_ts"],
                commit_ts=c["commit_ts"],
                n_files=c["n_files"],
                n_lines=c["n_lines"],
            )
        )
    return bugs, clean


def cap(tasks: list[Task], n: int, seed: str) -> list[Task]:
    """At most n tasks, sampled with a seed derived from the repo, so one busy repo cannot
    dominate. Order is kept."""
    if len(tasks) <= n:
        return tasks
    keep = set(random.Random(seed).sample(range(len(tasks)), n))
    return [t for i, t in enumerate(tasks) if i in keep]


def split_repos(bug_counts: dict[str, int], dev_share: float, seed: int) -> dict[str, str]:
    """Disjoint repos: shuffle with the seed, fill dev until it holds `dev_share` of the bug
    tasks, the rest is test. Uses only task counts, never any result."""
    names = sorted(bug_counts)
    random.Random(seed).shuffle(names)
    total = sum(bug_counts.values())
    out, dev = {}, 0
    for name in names:
        if dev < dev_share * total:
            out[name] = "dev"
            dev += bug_counts[name]
        else:
            out[name] = "test"
    return out
