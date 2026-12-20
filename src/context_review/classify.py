"""Rules that sort paths, commit messages and diffs. Every rule here is a filter in the data
funnel, so each one is simple enough to state in a sentence."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import PurePosixPath

from context_review.gitutil import FileDiff

# A fix commit's subject names a fix, a bug or a failure...
FIX_RE = re.compile(
    r"\b(fix(es|ed|ing)?|bug(s|fix)?|hotfix|regression|crash(es|ed)?|incorrect|wrong)\b",
    re.IGNORECASE,
)
# ...and is not one of the "fixes" that repair tooling, docs or tests, not code behaviour.
NOT_A_BUG_RE = re.compile(
    r"\bfix(es|ed)?\s+(a\s+|the\s+|some\s+)?(typos?|spelling|lint(ing)?|linter|mypy|pyright|"
    r"ruff|flake8|pre-?commit|ci|docs?|documentation|docstrings?|tests?|type\s*hints?|"
    r"typing|types|formatting|format|style|warnings?|links?|readme|changelog|build|"
    r"release|version)\b",
    re.IGNORECASE,
)
# Commits that only run a formatter or a tooling bump.
FORMAT_RE = re.compile(
    r"\b(reformat(ted|ting)?|black|isort|ruff\s+format|autopep8|yapf|pre-?commit\s+"
    r"(autoupdate|auto-update)|apply\s+(code\s+)?format(ting|ter)?|format\s+code|"
    r"code\s+style|whitespace)\b",
    re.IGNORECASE,
)

TEST_DIRS = {"test", "tests", "testing", "unittests", "unit_tests", "integration_tests"}
DOC_DIRS = {"doc", "docs", "documentation"}


def is_fix_subject(subject: str) -> bool:
    return bool(FIX_RE.search(subject)) and not NOT_A_BUG_RE.search(subject)


def is_format_subject(subject: str) -> bool:
    return bool(FORMAT_RE.search(subject))


def is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    name = p.name
    return (
        any(part.lower() in TEST_DIRS for part in p.parts[:-1])
        or name.startswith("test_")
        or name.endswith("_test.py")
        or name == "conftest.py"
    )


def is_source_path(path: str | None) -> bool:
    """Python code that ships: not a test, not under docs."""
    if not path or not path.endswith(".py"):
        return False
    parts = {part.lower() for part in PurePosixPath(path).parts[:-1]}
    return not is_test_path(path) and not parts & DOC_DIRS


def is_code_line(text: str) -> bool:
    """A line that can carry behaviour: not blank and not a comment."""
    s = text.strip()
    return bool(s) and not s.startswith("#")


def normalize(text: str) -> str:
    """Line content with formatting noise removed: whitespace, quote style, trailing commas
    and backslash continuations. Two lines that match here differ only cosmetically."""
    s = re.sub(r"\s+", "", text).replace('"', "'")
    return s.rstrip(",\\")


def cosmetic_lines(files: list[FileDiff]) -> set[tuple[str, int]]:
    """Added lines (path, new line no) whose normalized text was deleted somewhere in the same
    commit: lines that a reformat, a move or a rename only touched."""
    deleted = Counter(normalize(t) for f in files for _, t in f.deleted if is_code_line(t))
    out = set()
    for f in files:
        for n, t in f.added:
            key = normalize(t)
            if is_code_line(t) and deleted[key] > 0:
                deleted[key] -= 1
                out.add((f.new_path or "", n))
    return out
