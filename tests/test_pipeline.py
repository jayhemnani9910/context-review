"""SZZ, filters and the dataset builder on a small git repository made in the test."""

import os
import subprocess
from collections import Counter
from pathlib import Path

import pytest

from context_review import audit, classify, szz
from context_review.dataset import Task, build_repo, cap, commit_filter, split_repos
from context_review.gitutil import blame, parse_diff
from context_review.study import data_config, day_ts, load_study

CFG = data_config(load_study(Path(__file__).parent.parent / "study.toml"))


def commit(repo: Path, day: str, msg: str, files: dict[str, str]) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    env = {
        **os.environ,
        "GIT_AUTHOR_DATE": f"{day}T12:00:00+00:00",
        "GIT_COMMITTER_DATE": f"{day}T12:00:00+00:00",
    }

    def run(*args):
        return subprocess.run(
            ["git", "-C", str(repo), *args], env=env, check=True, capture_output=True, text=True
        ).stdout

    run("add", "-A")
    run("commit", "-q", "-m", msg)
    return run("rev-parse", "HEAD").strip()


BASE = """\
def price(x):
    return x


def label(name):
    return 'item: ' + name
"""


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    subprocess.run(["git", "-C", str(r), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(r), "config", "user.email", "t@example.com"], check=True)
    shas = {}
    shas["base"] = commit(r, "2026-01-05", "Initial code", {"pkg/mod.py": BASE})
    shas["bug"] = commit(
        r,
        "2026-04-20",
        "Add discount",
        {
            "pkg/mod.py": BASE.replace("return x", "return x * 0.9  # 20% off"),
            "tests/test_mod.py": "def test_price():\n    assert True\n",
        },
    )
    shas["quotes"] = commit(
        r,
        "2026-04-25",
        "Use double quotes",
        {
            "pkg/mod.py": BASE.replace("return x", "return x * 0.9  # 20% off").replace(
                "'item: '", '"item: "'
            )
        },
    )
    shas["clean"] = commit(
        r,
        "2026-05-02",
        "Add tax helper",
        {"pkg/tax.py": "def tax(x):\n    return x * 0.2\n"},
    )
    fixed = BASE.replace("return x", "return x * 0.8  # 20% off").replace(
        "'item: ' + name", '"item: " + name.strip()'
    )
    shas["fix"] = commit(r, "2026-06-01", "Fix discount and label", {"pkg/mod.py": fixed})
    shas["docs"] = commit(r, "2026-06-03", "Fix typo in docs", {"docs/index.md": "hi\n"})
    return r, shas


def mine(r):
    return szz.mine_repo(r, day_ts("2026-04-01"), day_ts("2026-12-21"), CFG.max_fix_files)


def test_fix_subjects():
    assert classify.is_fix_subject("Fix discount calculation")
    assert classify.is_fix_subject("Handle crash when config is empty")
    assert not classify.is_fix_subject("Fix typo in docs")
    assert not classify.is_fix_subject("fix mypy errors")
    assert not classify.is_fix_subject("Add prefix option")  # "fix" only as a word
    assert classify.is_format_subject("Reformat with black")


def test_paths():
    assert classify.is_test_path("tests/test_a.py")
    assert classify.is_test_path("pkg/a_test.py")
    assert classify.is_test_path("conftest.py")
    assert classify.is_source_path("pkg/a.py")
    assert not classify.is_source_path("docs/conf.py")
    assert not classify.is_source_path("pkg/tests/util.py")
    assert not classify.is_source_path("README.md")


def test_parse_diff_line_numbers():
    text = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        "@@ -3,2 +3 @@\n-a\n-b\n+c\n@@ -10 +9,2 @@\n-d\n+e\n+f\n"
    )
    (f,) = parse_diff(text)
    assert f.deleted == [(3, "a"), (4, "b"), (10, "d")]
    assert f.added == [(3, "c"), (9, "e"), (10, "f")]


def test_cosmetic_lines_ignore_quotes_and_spaces():
    text = (
        "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n"
        "@@ -1,2 +1,2 @@\n-s = 'a'\n-t = 1\n+s  =  \"a\"\n+t = 2\n"
    )
    assert classify.cosmetic_lines(parse_diff(text)) == {("x.py", 1)}


def test_blame_finds_the_line_origin(repo):
    r, shas = repo
    got = blame(r, shas["fix"] + "^", "pkg/mod.py", [2])
    assert got[2].sha == shas["bug"] and got[2].orig_line == 2


def test_mine_and_build(repo):
    r, shas = repo
    mined = mine(r)
    fixes = {f["sha"]: f for f in mined["fixes"]}
    assert set(fixes) == {shas["fix"]}  # "Fix typo in docs" is not a fix
    blamed = {(b[0], b[2], b[3]) for b in fixes[shas["fix"]]["blamed"]}
    # the discount line goes back to "Add discount"; the label line to the quote change,
    # which only changed quote style there, so it is marked cosmetic
    assert (shas["bug"], 2, False) in blamed
    assert (shas["quotes"], 6, True) in blamed

    counts = Counter()
    bugs, clean = build_repo("o/r", mined, CFG, counts)
    assert [t.sha for t in bugs] == [shas["bug"]]
    assert bugs[0].defect_lines == {"pkg/mod.py": [2]}
    assert bugs[0].fixes == [shas["fix"]]
    assert bugs[0].fix_scope == "local"
    assert counts["bic_drop_cosmetic_blame_only"] == 1  # the quote change
    # clean: committed before the clean window ends, never blamed, not format-only; the fix
    # itself qualifies, since no later fix blames it
    names = {sha: name for name, sha in shas.items()}
    assert sorted(names[t.sha] for t in clean) == ["clean", "fix"]
    assert counts["clean_drop_blamed_by_a_fix"] == 1  # "Add discount"
    assert counts["clean_drop_format_or_move_only"] == 1  # the quote change


def test_commit_filter_rules():
    ok = {
        "n_parents": 1,
        "author_ts": CFG.time_cut_ts,
        "commit_ts": CFG.time_cut_ts,
        "n_files": 3,
        "n_lines": 40,
        "n_renames": 0,
        "n_source_files": 2,
        "n_test_files": 1,
        "format_subject": False,
        "source_code_lines": 10,
        "cosmetic_source_lines": 2,
    }
    assert commit_filter(ok, CFG) == ""
    assert commit_filter({**ok, "author_ts": CFG.time_cut_ts - 1}, CFG) == "before_time_cut"
    assert commit_filter({**ok, "n_files": CFG.max_files + 1}, CFG) == "huge_files"
    assert commit_filter({**ok, "n_lines": CFG.max_changed_lines + 1}, CFG) == "huge_lines"
    assert commit_filter({**ok, "n_files": 8, "n_renames": 5}, CFG) == "mass_rename"
    assert commit_filter({**ok, "n_source_files": 0}, CFG) == "test_only"
    assert (
        commit_filter({**ok, "n_source_files": 0, "n_test_files": 0}, CFG)
        == "docs_or_non_python_only"
    )
    assert commit_filter({**ok, "cosmetic_source_lines": 10}, CFG) == "format_or_move_only"
    assert commit_filter({**ok, "format_subject": True}, CFG) == "format_or_move_only"


def task(repo: str, i: int) -> Task:
    return Task(f"{repo}@{i:012d}", repo, f"{i:040d}", "bug", 0, 0, 1, 1)


def test_split_is_repo_disjoint_and_seeded():
    counts = {f"o/r{i}": i + 1 for i in range(20)}
    a = split_repos(counts, 0.4, seed=0)
    assert a == split_repos(counts, 0.4, seed=0)
    dev = sum(n for r, n in counts.items() if a[r] == "dev")
    assert 0.4 <= dev / sum(counts.values()) < 0.6
    assert set(a.values()) == {"dev", "test"}


def test_cap_and_audit_sample():
    tasks = [task("o/a", i) for i in range(30)] + [task("o/b", i) for i in range(3)]
    capped = cap(tasks[:30], 20, "s")
    assert len(capped) == 20 and capped == cap(tasks[:30], 20, "s")
    picked = audit.sample(tasks, 2, seed=0)
    assert {t.repo for t in picked} == {"o/a", "o/b"}  # one per repo first


def test_render_diff_marks_defect_lines():
    text = "diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
    out = audit.render_diff(text, {"x.py": {2}})
    assert '<div class="add defect"><span class="n">2</span>+c</div>' in out


def test_long_diff_keeps_marked_lines():
    n = audit.MAX_DIFF_LINES * 2
    head = f"diff --git a/x.py b/x.py\n@@ -0,0 +1,{n} @@\n"
    text = head + "".join(f"+l{i}\n" for i in range(n))
    out = audit.render_diff(text, {"x.py": {n}})
    assert f'<div class="add defect"><span class="n">{n}</span>+l{n - 1}</div>' in out
    assert "lines cut here" in out
    assert out.count("\n") < audit.MAX_DIFF_LINES + 50


def test_clean_until_is_n_months_before_snapshot():
    assert CFG.clean_until_ts == day_ts("2026-06-21")


def test_bics_of_dropped_fixes_are_not_candidates():
    commit_rec = {
        "n_parents": 1,
        "author_ts": CFG.time_cut_ts,
        "commit_ts": CFG.time_cut_ts,
        "subject": "Add x",
        "n_files": 1,
        "n_lines": 2,
        "n_renames": 0,
        "reverts": None,
        "n_source_files": 1,
        "n_test_files": 0,
        "source_code_lines": 2,
        "cosmetic_source_lines": 0,
        "source_paths": ["a.py"],
    }
    shas = [f"{i:040d}" for i in range(5)]
    mined = {
        "commits": {s: dict(commit_rec) for s in shas},
        "outside": {},
        "fixes": [  # blames 4 commits: more than max_bics_per_fix, so dropped as diffuse
            {
                "sha": "f" * 40,
                "commit_ts": CFG.time_cut_ts + 10,
                "status": "ok",
                "source_paths": ["a.py"],
                "blamed": [[s, "a.py", 1, False] for s in shas[:4]],
            },
        ],
    }
    counts = Counter()
    bugs, _ = build_repo("o/r", mined, CFG, counts)
    assert bugs == [] and counts["fix_drop_diffuse"] == 1
    assert counts["bic_candidates"] == 0 and counts["bic_drop_cosmetic_blame_only"] == 0
