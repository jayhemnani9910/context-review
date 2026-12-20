"""The pre-registered study settings in study.toml."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True)
class DataConfig:
    time_cut: str
    snapshot: str
    licenses: list[str]
    min_stars: int
    max_repo_size_mb: int
    repos_per_license: int
    min_py_files: int
    min_commits_after_cut: int
    exclude_repos: list[str]
    max_files: int
    max_changed_lines: int
    mass_rename_min: int
    max_fix_files: int
    max_bics_per_fix: int
    max_tasks_per_repo: int
    clean_months: int
    dev_share: float
    seed: int
    audit_size: int

    @property
    def time_cut_ts(self) -> int:
        return day_ts(self.time_cut)

    @property
    def snapshot_ts(self) -> int:
        return day_ts(self.snapshot)

    @property
    def clean_until_ts(self) -> int:
        """Clean candidates must be committed before this: snapshot minus N months."""
        snap = datetime.fromtimestamp(self.snapshot_ts, UTC)
        month = snap.month - self.clean_months
        year = snap.year + (month - 1) // 12
        month = (month - 1) % 12 + 1
        return int(snap.replace(year=year, month=month).timestamp())


def day_ts(day: str) -> int:
    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC).timestamp())


def load_study(path: Path = Path("study.toml")) -> dict:
    return tomllib.loads(Path(path).read_text())


def data_config(study: dict) -> DataConfig:
    raw = study["data"]
    known = {f.name for f in fields(DataConfig)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(f"study.toml [data]: unknown keys {sorted(unknown)}")
    return DataConfig(**raw)
