"""crev: build the review dataset.

crev repos         search, license-check, clone and qualify repositories
crev lag           measure bug-introduction-to-fix lags on older history (sets N)
crev mine          run SZZ on every qualified repository
crev build         filter, cap and split into bug and clean tasks
crev audit-sheet   sample bug tasks for the human SZZ audit and write the sheet
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from context_review import audit, repos, szz
from context_review.dataset import Task, build_repo, cap, split_repos
from context_review.github import GitHubError, gh_api
from context_review.study import data_config, load_study

DATASET = Path("dataset")  # committed: ids, shas, line numbers, licenses, counts
DATA = Path("data")  # git-ignored: clones, mined output, the audit sheet


def log(msg: str) -> None:
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def cmd_repos(args, cfg) -> None:
    pushed = datetime.fromtimestamp(cfg.snapshot_ts - 90 * 86400, UTC).strftime("%Y-%m-%d")
    found = repos.search(pushed, cfg.min_stars, cfg.repos_per_license, cfg.max_repo_size_mb)
    log(f"search: {len(found)} candidates")
    for r in found:
        repos.check_license(r)
    licensed = [r for r in found if r.status == "candidate"]
    log(f"license check: {len(licensed)} permissive")

    def one(r: repos.Repo) -> repos.Repo:
        try:
            path = repos.clone(r, DATA / "repos")
        except Exception as e:  # noqa: BLE001 - any clone failure drops the repo
            r.status = "clone_failed"
            log(f"{r.name}: clone failed: {str(e)[:120]}")
            return r
        repos.qualify(r, path, cfg.time_cut_ts, cfg.min_py_files, cfg.min_commits_after_cut)
        if r.status == "ok" and r.name in cfg.exclude_repos:
            r.status = "collection_not_one_code_base"
        log(f"{r.name}: {r.status}")
        return r

    with ThreadPoolExecutor(args.jobs) as pool:
        list(pool.map(one, licensed))
    repos.write_repos(DATASET / "repos.csv", found)
    log(f"status: {dict(Counter(r.status for r in found))}")


def ok_repos(cfg) -> list[repos.Repo]:
    """Qualified repos. The exclusion list is applied here too, so it holds for a repos.csv
    written before the list changed."""
    return [
        r
        for r in repos.read_repos(DATASET / "repos.csv")
        if r.status == "ok" and r.name not in cfg.exclude_repos
    ]


def cmd_lag(args, cfg) -> None:
    """Lags from bug introduction to fix, on history before the time cut, so the clean window
    N can be chosen from data. Cohort: commits from 36 to 24 months before the cut; every
    cohort commit had at least 24 months in which a fix could blame it."""
    month = 30.44 * 86400
    t = cfg.time_cut_ts
    cohort = (t - 36 * month, t - 24 * month)
    pool = ok_repos(cfg)
    picked = random.Random(cfg.seed).sample(pool, min(args.repos, len(pool)))
    first_fix: dict[tuple[str, str], int] = {}
    for r in picked:
        path = DATA / "repos" / f"{r.dirname}.git"
        pairs = szz.lag_pairs(
            path, int(cohort[0]), t, cfg.max_fix_files, args.sample, f"{cfg.seed}:{r.name}"
        )
        n = 0
        for sha, bic_ts, fix_ts in pairs:
            if cohort[0] <= bic_ts < cohort[1] and fix_ts > bic_ts:
                key, lag = (r.name, sha), fix_ts - bic_ts
                first_fix[key] = min(first_fix.get(key, lag), lag)
                n += 1
        log(f"{r.name}: {n} cohort pairs")
    lags = sorted(v / month for v in first_fix.values())
    within = [x for x in lags if x <= 24]
    cdf = {m: round(sum(x <= m for x in within) / len(within), 3) for m in (1, 3, 6, 9, 12)}
    result = {
        "repos": [r.name for r in picked],
        "fix_sample_rate": args.sample,
        "cohort_bics_fixed_within_24_months": len(within),
        "share_of_first_fixes_within_m_months": cdf,
        "median_months": round(within[len(within) // 2], 2) if within else None,
    }
    (DATASET / "lag.json").write_text(json.dumps(result, indent=1) + "\n")
    log(json.dumps(result))


def cmd_mine(args, cfg) -> None:
    out_dir = DATA / "mined"
    out_dir.mkdir(parents=True, exist_ok=True)
    todo = [r for r in ok_repos(cfg) if not (out_dir / f"{r.dirname}.json").exists()]
    log(f"mining {len(todo)} repos")

    def one(r: repos.Repo) -> str:
        path = DATA / "repos" / f"{r.dirname}.git"
        mined = szz.mine_repo(path, cfg.time_cut_ts, cfg.snapshot_ts, cfg.max_fix_files)
        tmp = out_dir / f"{r.dirname}.json.tmp"
        tmp.write_text(json.dumps(mined))
        tmp.rename(out_dir / f"{r.dirname}.json")
        return f"{r.name}: {len(mined['commits'])} commits, {len(mined['fixes'])} fixes"

    with ThreadPoolExecutor(args.jobs) as pool:
        futures = {pool.submit(one, r): r for r in todo}
        for i, fut in enumerate(as_completed(futures), 1):
            try:
                log(f"[{i}/{len(todo)}] {fut.result()}")
            except Exception as e:  # noqa: BLE001 - report and go on with the other repos
                log(f"[{i}/{len(todo)}] {futures[fut].name}: FAILED {str(e)[:200]}")


def find_pr(repo: str, sha: str) -> int | None:
    try:
        pulls = gh_api(f"repos/{repo}/commits/{sha}/pulls")
    except GitHubError:
        return None
    merged = [p["number"] for p in pulls if p.get("merged_at")]  # type: ignore[union-attr]
    return merged[0] if merged else None


def cmd_build(args, cfg) -> None:
    counts: Counter = Counter()
    bugs: list[Task] = []
    clean: list[Task] = []
    capped: Counter = Counter()
    for r in ok_repos(cfg):
        path = DATA / "mined" / f"{r.dirname}.json"
        if not path.exists():
            counts["repos_not_mined"] += 1
            continue
        counts["repos_mined"] += 1
        b, c = build_repo(r.name, json.loads(path.read_text()), cfg, counts)
        b2 = cap(b, cfg.max_tasks_per_repo, f"{cfg.seed}:bug:{r.name}")
        c2 = cap(c, cfg.max_tasks_per_repo, f"{cfg.seed}:clean:{r.name}")
        capped["bug_drop_repo_cap"] += len(b) - len(b2)
        capped["clean_drop_repo_cap"] += len(c) - len(c2)
        bugs += b2
        clean += c2
    counts.update(capped)
    per_repo = Counter(t.repo for t in bugs)
    split = split_repos(dict(per_repo), cfg.dev_share, cfg.seed)
    for t in bugs + clean:
        t.split = split.get(t.repo, "unused")  # repos with clean tasks but no bug task
    if not args.no_pr:
        for i, t in enumerate(bugs + clean):
            t.pr = find_pr(t.repo, t.sha)
            if i % 100 == 0:
                log(f"PR lookup {i}/{len(bugs) + len(clean)}")
    for name, tasks in (("bugs", bugs), ("clean", clean)):
        with (DATASET / f"{name}.jsonl").open("w") as f:
            for t in sorted(tasks, key=lambda t: t.id):
                f.write(json.dumps(asdict(t)) + "\n")
    summary = summarize(bugs, clean, counts)
    (DATASET / "funnel.json").write_text(json.dumps(summary, indent=1) + "\n")
    log(json.dumps(summary, indent=1))


def summarize(bugs: list[Task], clean: list[Task], counts: Counter) -> dict:
    def day(ts: int) -> str:
        return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%d")

    out: dict = {"funnel": dict(sorted(counts.items()))}
    for name, tasks in (("bugs", bugs), ("clean", clean)):
        s = {}
        for split in ("dev", "test", "unused"):
            ts = [t for t in tasks if t.split == split]
            if ts:
                s[split] = {
                    "tasks": len(ts),
                    "repos": len({t.repo for t in ts}),
                    "first": day(min(t.commit_ts for t in ts)),
                    "last": day(max(t.commit_ts for t in ts)),
                }
        if name == "bugs":
            s["fix_scope"] = dict(Counter(t.fix_scope for t in tasks))
            s["with_pr"] = sum(t.pr is not None for t in tasks)
        out[name] = s
    return out


def cmd_audit_sheet(args, cfg) -> None:
    bugs = [Task(**json.loads(x)) for x in (DATASET / "bugs.jsonl").read_text().splitlines()]
    sample = audit.sample(bugs, cfg.audit_size, cfg.seed)
    (DATASET / "audit_sample.txt").write_text("".join(t.id + "\n" for t in sample))
    out = audit.write_sheet(sample, DATA / "repos", DATA / "audit" / "szz_audit.html")
    log(f"{len(sample)} items -> {out}")


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="crev", description=(__doc__ or "").split("\n")[0])
    p.add_argument("--study", type=Path, default=Path("study.toml"))
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("repos", "mine"):
        sp = sub.add_parser(name)
        sp.add_argument("--jobs", type=int, default=4)
    sp = sub.add_parser("lag")
    sp.add_argument("--repos", type=int, default=30)
    sp.add_argument("--sample", type=float, default=0.5)
    sp = sub.add_parser("build")
    sp.add_argument("--no-pr", action="store_true", help="skip the PR lookup (offline)")
    sub.add_parser("audit-sheet")
    args = p.parse_args(argv)
    cfg = data_config(load_study(args.study))
    DATASET.mkdir(exist_ok=True)
    commands = {
        "repos": cmd_repos,
        "lag": cmd_lag,
        "mine": cmd_mine,
        "build": cmd_build,
        "audit-sheet": cmd_audit_sheet,
    }
    commands[args.cmd](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
