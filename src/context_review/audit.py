"""The human audit of SZZ labels: a seeded sample and a one-file HTML labelling sheet.

The sheet shows code from the mined repositories, so it is written under data/ (never
committed). Labels are exported from the page as CSV and committed under labels/.
"""

from __future__ import annotations

import hashlib
import html
import json
import random
import re
from pathlib import Path

from context_review.classify import is_source_path
from context_review.dataset import Task
from context_review.gitutil import git

MAX_DIFF_LINES = 400  # per commit shown; the GitHub link has the rest


def sample(bugs: list[Task], n: int, seed: int) -> list[Task]:
    """n bug tasks, at most one per repo while repos last, seeded. Dev and test both: this
    checks the labels, it tunes nothing."""
    order = sorted(bugs, key=lambda t: t.id)
    random.Random(f"{seed}:audit").shuffle(order)
    picked: list[Task] = []
    seen: set[str] = set()
    for t in order:
        if len(picked) < n and t.repo not in seen:
            picked.append(t)
            seen.add(t.repo)
    for t in order:  # fewer repos than n: allow a second task per repo
        if len(picked) < n and t not in picked:
            picked.append(t)
    return sorted(picked, key=lambda t: t.id)


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def render_diff(text: str, marked: dict[str, set[int]] | None = None) -> str:
    """A diff as HTML rows: new-side line numbers, +/- colours, `marked` lines highlighted."""
    rows: list[tuple[str, str]] = []  # (class, html row)
    path, new_no = "", 0
    for line in text.splitlines():
        cls, num = "", ""
        if line.startswith("diff --git"):
            path = line.split(" b/", 1)[-1]
            cls = "file"
        elif line.startswith(
            ("+++", "---", "index ", "new file", "deleted file", "similarity", "rename ")
        ):
            cls = "meta"
        elif line.startswith("@@"):
            m = _HUNK.match(line)
            new_no = int(m.group(1)) if m else 0
            cls = "hunk"
        elif line.startswith("+"):
            num, cls = str(new_no), "add"
            if marked and new_no in marked.get(path, set()):
                cls = "add defect"
            new_no += 1
        elif line.startswith("-"):
            cls = "del"
        else:
            num = str(new_no)
            new_no += 1
        row = f'<div class="{cls}"><span class="n">{num}</span>{html.escape(line)}</div>'
        rows.append((cls, row))
    return "\n".join(_shorten(rows))


CUT = '<div class="cut">… lines cut here; see the commit on GitHub</div>'


def _shorten(rows: list[tuple[str, str]]) -> list[str]:
    """At most MAX_DIFF_LINES rows. Past that, keep file headers and the rows near marked
    lines first, so a long diff never hides what the labeller must judge."""
    if len(rows) <= MAX_DIFF_LINES:
        return [r for _, r in rows]
    keep = {i for i, (c, _) in enumerate(rows) if c == "file"}
    for i, (c, _) in enumerate(rows):
        if c == "add defect":
            keep.update(range(max(0, i - 15), min(len(rows), i + 16)))
    keep.update(range(MAX_DIFF_LINES - min(len(keep), MAX_DIFF_LINES)))
    out, last = [], -1
    for i in sorted(keep):
        if i != last + 1:
            out.append(CUT)
        out.append(rows[i][1])
        last = i
    if last != len(rows) - 1:
        out.append(CUT)
    return out


def _show(repo_dir: Path, sha: str, paths: list[str]) -> str:
    return git(repo_dir, "show", "-U3", "-M", "--no-color", "--format=", sha, "--", *paths)


def item_html(t: Task, repo_dir: Path, index: int) -> str:
    subject = git(repo_dir, "show", "-s", "--format=%s%n%n%b", t.sha).strip()
    marked = {p: set(ls) for p, ls in t.defect_lines.items()}
    bic_diff = render_diff(_show(repo_dir, t.sha, sorted(t.defect_lines)), marked)
    fixes = []
    for sha in t.fixes:
        msg = git(repo_dir, "show", "-s", "--format=%s%n%n%b", sha).strip()
        names = git(repo_dir, "show", "--name-only", "--format=", sha).split()
        diff = render_diff(_show(repo_dir, sha, [p for p in names if is_source_path(p)]))
        fixes.append(
            f'<h4>Later fix <a href="https://github.com/{t.repo}/commit/{sha}" '
            f'target="_blank">{sha[:12]}</a></h4><pre class="msg">{html.escape(msg[:1500])}</pre>'
            f'<div class="diff">{diff}</div>'
        )
    n_lines = sum(len(v) for v in t.defect_lines.values())
    radios = "".join(
        f'<div class="q"><b>{label}</b> '
        + "".join(
            f'<label><input type="radio" name="{key}-{index}" value="{v}"> {v}</label> '
            for v in ("yes", "no", "unsure")
        )
        + "</div>"
        for key, label in (
            (
                "fix_is_bugfix",
                "1. Is the later commit a fix of a real bug (not a feature, "
                "refactor or tooling change)?",
            ),
            (
                "bic_introduced_bug",
                "2. Did this commit introduce (part of) that bug, at or "
                "near the highlighted lines?",
            ),
        )
    )
    return f"""
<section class="item" data-id="{html.escape(t.id)}" data-index="{index}">
<h2>{index + 1}. {html.escape(t.repo)}
  <a href="https://github.com/{t.repo}/commit/{t.sha}" target="_blank">{t.sha[:12]}</a></h2>
<p class="hint">Highlighted: the {n_lines} line(s) of this commit that the later fix changed
(SZZ). Fix scope: {t.fix_scope}.</p>
<h4>Commit under review</h4><pre class="msg">{html.escape(subject[:1500])}</pre>
<div class="diff">{bic_diff}</div>
{"".join(fixes)}
<div class="answers">{radios}
<div class="q"><b>Notes</b> <input type="text" class="notes" size="80"></div></div>
</section>"""


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>SZZ audit</title>
<style>
body {{ font: 14px/1.4 system-ui, sans-serif; margin: 0 auto; max-width: 1100px;
  padding: 1rem; color: #1b1b1b; }}
header {{ position: sticky; top: 0; background: #fff; padding: .5rem 0;
  border-bottom: 1px solid #ccc; z-index: 1; }}
.item {{ border-bottom: 3px solid #888; padding: 1rem 0 2rem; }}
.diff {{ font: 12px/1.35 ui-monospace, monospace; border: 1px solid #ddd;
  overflow-x: auto; white-space: pre; }}
.diff div {{ padding: 0 .4rem; }}
.n {{ display: inline-block; width: 3.5em; color: #999; user-select: none; }}
.add {{ background: #e6ffec; }} .del {{ background: #ffebe9; }}
.defect {{ background: #ffe08a; font-weight: bold; }}
.file {{ background: #eee; font-weight: bold; }} .meta {{ color: #888; }}
.hunk {{ color: #0550ae; background: #f3f7ff; }} .cut {{ color: #b00; }}
.msg {{ background: #f6f6f6; padding: .4rem; white-space: pre-wrap; }}
.answers {{ background: #f3f7ff; padding: .6rem; margin-top: .8rem; }}
.q {{ margin: .3rem 0; }} .hint {{ color: #555; }}
</style></head><body>
<header><b>SZZ audit</b>: {n} items. Answer both questions per item; answers are kept in this
browser. <span id="done"></span>
<button onclick="exportCsv()">Export CSV</button></header>
<p>Each item is a commit that SZZ says introduced a bug, and the later commit(s) that fixed
it. Read the fix first, then decide whether the highlighted lines in the commit under review
are where that bug came from. "unsure" is a fine answer.</p>
{items}
<script>
const KEY = "szz-audit-{key}";
const saved = JSON.parse(localStorage.getItem(KEY) || "{{}}");
const items = [...document.querySelectorAll(".item")];
function rowOf(sec) {{
  const i = sec.dataset.index;
  const get = n => {{
    const el = sec.querySelector(`input[name="${{n}}-${{i}}"]:checked`);
    return el ? el.value : "";
  }};
  return {{ id: sec.dataset.id, fix_is_bugfix: get("fix_is_bugfix"),
    bic_introduced_bug: get("bic_introduced_bug"), notes: sec.querySelector(".notes").value }};
}}
function save() {{
  items.forEach(s => saved[s.dataset.id] = rowOf(s));
  localStorage.setItem(KEY, JSON.stringify(saved));
  const n = items.filter(s => {{
    const r = rowOf(s);
    return r.fix_is_bugfix && r.bic_introduced_bug;
  }}).length;
  document.getElementById("done").textContent = `${{n}}/${{items.length}} done.`;
}}
items.forEach(s => {{
  const r = saved[s.dataset.id], i = s.dataset.index;
  if (r) {{
    for (const k of ["fix_is_bugfix", "bic_introduced_bug"]) {{
      const el = s.querySelector(`input[name="${{k}}-${{i}}"][value="${{r[k]}}"]`);
      if (el) el.checked = true;
    }}
    s.querySelector(".notes").value = r.notes || "";
  }}
  s.addEventListener("change", save); s.addEventListener("input", save);
}});
save();
function exportCsv() {{
  const q = v => `"${{String(v).replace(/"/g, '""')}}"`;
  const lines = ["id,fix_is_bugfix,bic_introduced_bug,notes"].concat(
    items.map(s => {{
      const r = rowOf(s);
      return [r.id, r.fix_is_bugfix, r.bic_introduced_bug, r.notes].map(q).join(",");
    }}));
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([lines.join("\\n") + "\\n"], {{ type: "text/csv" }}));
  a.download = "szz_audit.csv"; a.click();
}}
</script></body></html>
"""


def write_sheet(tasks: list[Task], repos_dir: Path, out: Path) -> Path:
    parts = [
        item_html(t, repos_dir / f"{t.repo.replace('/', '__')}.git", i) for i, t in enumerate(tasks)
    ]
    # stable across runs, so answers saved in the browser survive a regenerated sheet
    key = hashlib.sha256(json.dumps([t.id for t in tasks]).encode()).hexdigest()[:12]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(PAGE.format(n=len(tasks), items="".join(parts), key=key))
    return out
