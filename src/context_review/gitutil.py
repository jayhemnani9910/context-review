"""Thin git helpers: run a command, parse a zero-context diff, blame lines."""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path


class GitError(RuntimeError):
    pass


def git(repo: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, errors="replace"
    )
    if r.returncode != 0:
        raise GitError(f"git {' '.join(args[:3])}: {r.stderr.strip()[:300]}")
    return r.stdout


@dataclass
class FileDiff:
    old_path: str | None  # None when the file was added
    new_path: str | None  # None when the file was deleted
    deleted: list[tuple[int, str]] = field(default_factory=list)  # (old line no, text)
    added: list[tuple[int, str]] = field(default_factory=list)  # (new line no, text)


_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def parse_diff(text: str) -> list[FileDiff]:
    """Parse `git show/diff -U0` output into per-file deleted and added lines."""
    files: list[FileDiff] = []
    cur: FileDiff | None = None
    old_no = new_no = 0
    for line in text.splitlines():
        if line.startswith("diff --git "):
            cur = FileDiff(None, None)
            files.append(cur)
        elif cur is None:
            continue
        elif line.startswith("--- "):
            cur.old_path = None if line[4:] == "/dev/null" else line[6:]
        elif line.startswith("+++ "):
            cur.new_path = None if line[4:] == "/dev/null" else line[6:]
        elif line.startswith("@@"):
            m = _HUNK.match(line)
            if m:
                old_no, new_no = int(m.group(1)), int(m.group(2))
        elif line.startswith("-"):
            cur.deleted.append((old_no, line[1:]))
            old_no += 1
        elif line.startswith("+"):
            cur.added.append((new_no, line[1:]))
            new_no += 1
    # a rename with no content change has no ---/+++ lines; it carries no lines either
    return [f for f in files if f.old_path or f.new_path]


def commit_diff(repo: Path, sha: str, ignore_whitespace: bool = True) -> list[FileDiff]:
    """Zero-context diff of a commit against its first parent, with rename detection."""
    args = ["show", "-U0", "-M", "--no-color", "--no-ext-diff", "--format="]
    if ignore_whitespace:
        args.append("-w")
    return parse_diff(git(repo, *args, sha))


@dataclass(frozen=True)
class BlameLine:
    sha: str  # commit that last changed the line
    orig_path: str  # path of the file in that commit
    orig_line: int  # line number in that commit's version of the file
    boundary: bool  # the line goes back to the root or past a shallow boundary


def blame(repo: Path, rev: str, path: str, lines: list[int]) -> dict[int, BlameLine]:
    """Blame `lines` of `path` at `rev`, ignoring whitespace and following moved or copied
    lines (-w -M -C), so cosmetic edits and moves are looked through."""
    if not lines:
        return {}
    ranges: list[str] = []
    for n in sorted(set(lines)):
        ranges += ["-L", f"{n},{n}"]
    out = git(repo, "blame", "--line-porcelain", "-w", "-M", "-C", *ranges, rev, "--", path)
    result: dict[int, BlameLine] = {}
    head: list[str] | None = None
    info: dict[str, str] = {}
    for line in out.splitlines():
        if line.startswith("\t"):
            if head:
                result[int(head[2])] = BlameLine(
                    head[0], info.get("filename", path), int(head[1]), "boundary" in info
                )
            head, info = None, {}
        elif head is None:
            head = line.split()
        else:
            key, _, value = line.partition(" ")
            info[key] = value
    return result
