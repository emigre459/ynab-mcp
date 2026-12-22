"""Push the local denylist to GitHub and detect drift against it.

The local denylist file is the single source of truth. The Actions secret
``PII_DENYLIST`` is only ever written from it, and the repo variable
``PII_DENYLIST_SHA256`` holds its fingerprint. Nothing here prints or passes
denylist entries in argv or in messages.
"""

import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pii_guard.lists import Denylist, parse_denylist

SECRET_NAME = "PII_DENYLIST"
VARIABLE_NAME = "PII_DENYLIST_SHA256"
SKIP_ENV = "PII_GUARD_SKIP_SYNC_CHECK"
_TTL = 86400.0


@dataclass(frozen=True)
class DriftResult:
    """Outcome of a sync check; ``reason`` never contains denylist entries."""

    ok: bool
    reason: str


def _repo_args(repo: str | None) -> list[str]:
    return ["--repo", repo] if repo else []


def push_denylist(
    raw: str,
    denylist: Denylist,
    *,
    repo: str | None,
    runner: Callable[..., Any] = subprocess.run,
) -> None:
    """Write the secret (content on stdin) and the fingerprint variable.

    Args:
        raw: The denylist file's text, sent only on stdin.
        denylist: The parsed denylist, for its fingerprint.
        repo: ``OWNER/NAME``, or ``None`` for the current repo.
        runner: ``subprocess.run`` stand-in, injected by tests.

    Raises
    ------
        subprocess.CalledProcessError: If a ``gh`` call fails.
    """
    runner(
        ["gh", "secret", "set", SECRET_NAME, *_repo_args(repo)],
        input=raw,
        text=True,
        check=True,
        capture_output=True,
    )
    runner(
        [
            "gh",
            "variable",
            "set",
            VARIABLE_NAME,
            "--body",
            denylist.fingerprint(),
            *_repo_args(repo),
        ],
        text=True,
        check=True,
        capture_output=True,
    )


def fetch_remote_fingerprint(
    repo: str | None, runner: Callable[..., Any] = subprocess.run
) -> str | None:
    """Return the repo variable's value, or ``None`` if unreachable or unset."""
    try:
        result = runner(
            ["gh", "variable", "get", VARIABLE_NAME, *_repo_args(repo)],
            text=True,
            check=True,
            capture_output=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    value = str(result.stdout).strip()
    return value or None


def _read_cache(cache_file: Path) -> tuple[float, str] | None:
    try:
        stamp, value = cache_file.read_text(encoding="utf-8").split()
        return float(stamp), value
    except (OSError, ValueError):
        return None


def write_cache(cache_file: Path, now: float, value: str) -> None:
    """Record a remote fingerprint (also called after a successful push)."""
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(f"{now} {value}\n", encoding="utf-8")
    except OSError:
        pass  # a cache is an optimization; failing to write it is harmless


def _compare(local: str, remote: str) -> DriftResult:
    if local == remote:
        return DriftResult(True, "denylist matches the GitHub secret")
    return DriftResult(False, "denylist changed; run `make pii-denylist-push`")


def check_drift(
    denylist: Denylist,
    *,
    fetch_remote: Callable[[], str | None],
    cache_file: Path,
    now: float,
    ttl: float = _TTL,
) -> DriftResult:
    """Compare the local fingerprint with the repo variable.

    A cached remote fingerprint younger than ``ttl`` seconds is used instead
    of calling ``fetch_remote``. When the remote is unreachable a stale cache
    is still used; with no cache at all the check fails.
    """
    cached = _read_cache(cache_file)
    local = denylist.fingerprint()
    fresh = cached is not None and 0 <= now - cached[0] < ttl
    if cached is not None and fresh and cached[1] == local:
        return _compare(local, cached[1])
    # Stale cache, or a fresh one that disagrees (a push from another machine
    # may have landed): ask GitHub once before failing.
    remote = fetch_remote()
    if remote is None:
        if cached is not None:
            return _compare(local, cached[1])
        return DriftResult(
            False,
            "cannot read PII_DENYLIST_SHA256 from GitHub (not pushed yet, or "
            f"offline); set {SKIP_ENV}=1 to skip this check once",
        )
    write_cache(cache_file, now, remote)
    return _compare(local, remote)


def check_secret_matches(secret_content: str, expected: str) -> DriftResult:
    """Check that the secret's content has the fingerprint in the variable."""
    actual = parse_denylist(secret_content).fingerprint()
    if actual == expected.strip():
        return DriftResult(True, "PII_DENYLIST secret matches the variable")
    return DriftResult(
        False,
        "PII_DENYLIST secret does not match PII_DENYLIST_SHA256; "
        "run `make pii-denylist-push`",
    )


def cache_file_for(git_dir: Path) -> Path:
    """Return the remote-fingerprint cache path under a git dir."""
    return git_dir / "pii-guard" / "remote-fingerprint"


def now() -> float:
    """Return the current epoch seconds."""
    return time.time()
