"""GitHub REST calls through the `gh` CLI, so its existing login is used and no token is
ever read, stored or printed here."""

from __future__ import annotations

import json
import subprocess
import time


class GitHubError(RuntimeError):
    pass


def gh_api(path: str, params: dict[str, str | int] | None = None, retries: int = 4) -> object:
    """GET `path` and return the parsed JSON. Waits and retries when rate limited."""
    cmd = ["gh", "api", "-X", "GET", path]
    for key, value in (params or {}).items():
        cmd += ["-f", f"{key}={value}"]
    for attempt in range(retries + 1):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            return json.loads(r.stdout) if r.stdout.strip() else None
        err = (r.stderr + r.stdout).lower()
        rate_limited = "rate limit" in err or "secondary" in err
        if not rate_limited or attempt == retries:
            raise GitHubError(f"gh api {path}: {r.stderr.strip()[:300]}")
        time.sleep(min(60 * 2**attempt, 900))
    raise AssertionError("unreachable")
