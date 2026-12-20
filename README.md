# context-review

Code review for pull requests that reads the surrounding repository, not just the diff.

Work in progress.

## Data

`dataset/` holds commit ids and line numbers only, never code. It is built from
permissively licensed Python repositories on GitHub (`dataset/repos.csv` lists each
repository, its license and the commit it was read at).

- `bugs.jsonl`: commits that introduced a bug, found with SZZ: the lines a later fix
  changed are blamed back to the commit that wrote them.
- `clean.jsonl`: commits that no later fix touched.
- `funnel.json`: how many candidates each filter dropped.

Limits:
- Bug commits run to December 2026, but a bug counts only once it is fixed, so late bug
  commits are the quickly fixed ones.
- Clean commits stop at 2026-06-20 (six months with no fix before the snapshot), so the bug
  and clean sets cover different months. Six months catches about 70% of first fixes
  (`dataset/lag.json`), so some clean commits hold bugs not fixed yet; their false-alarm
  rate is an upper bound.

The study, its filters and its metrics are fixed in `study.toml`.

```sh
uv sync
uv run crev repos      # find and clone repositories
uv run crev mine       # SZZ over each repository
uv run crev build      # filters, caps, dev/test split
uv run pytest
```
