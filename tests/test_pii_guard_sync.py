# ruff: noqa: F811
"""Tests for the denylist push, drift check and their CLI wiring."""

import subprocess
from pathlib import Path
from typing import Any

import pytest

from pii_guard import cli, sync
from pii_guard.lists import parse_denylist
from pii_seeds import account_number

from test_pii_guard_cli import (  # noqa: F401  (fixtures)
    GitleaksStub,
    _git,
    gitleaks,
    repo,
)


class FakeRunner:
    """Record ``gh`` calls instead of running them."""

    def __init__(self, stdout: str = "", fail: bool = False) -> None:
        self.calls: list[tuple[list[str], dict[str, Any]]] = []
        self.stdout = stdout
        self.fail = fail

    def __call__(self, args: list[str], **kwargs: Any) -> Any:
        self.calls.append((args, kwargs))
        if self.fail:
            raise subprocess.CalledProcessError(1, args)
        return subprocess.CompletedProcess(args, 0, self.stdout, "")


def test_push_sends_secret_on_stdin_not_argv() -> None:
    entry = account_number()
    raw = f"# c\n{entry}\n"
    deny = parse_denylist(raw)
    runner = FakeRunner()
    sync.push_denylist(raw, deny, repo=None, runner=runner)
    (secret_args, secret_kw), (var_args, _) = runner.calls
    assert secret_args[:4] == ["gh", "secret", "set", "PII_DENYLIST"]
    assert secret_kw["input"] == raw
    assert "--repo" not in secret_args
    assert var_args == [
        "gh",
        "variable",
        "set",
        "PII_DENYLIST_SHA256",
        "--body",
        deny.fingerprint(),
    ]
    for args, _ in runner.calls:
        assert all(entry not in a for a in args)


def test_push_passes_repo_when_given() -> None:
    deny = parse_denylist("x\n")
    runner = FakeRunner()
    sync.push_denylist("x\n", deny, repo="o/r", runner=runner)
    assert all(args[-2:] == ["--repo", "o/r"] for args, _ in runner.calls)


def _drift(
    tmp_path: Path, remote: str | None, now: float = 1000.0
) -> tuple[sync.DriftResult, list[int]]:
    deny = parse_denylist(f"{account_number()}\n")
    fetches: list[int] = []

    def fetch() -> str | None:
        fetches.append(1)
        return remote if remote is not None else None

    result = sync.check_drift(
        deny, fetch_remote=fetch, cache_file=tmp_path / "c" / "fp", now=now
    )
    return result, fetches


def test_drift_ok_when_fingerprints_match(tmp_path: Path) -> None:
    deny = parse_denylist("abc\n")
    result = sync.check_drift(
        deny,
        fetch_remote=lambda: deny.fingerprint(),
        cache_file=tmp_path / "fp",
        now=5.0,
    )
    assert result.ok


def test_drift_mismatch_message(tmp_path: Path) -> None:
    result, _ = _drift(tmp_path, "0" * 64)
    assert not result.ok
    assert "denylist changed; run `make pii-denylist-push`" in result.reason


def test_drift_uses_fresh_cache_without_fetch(tmp_path: Path) -> None:
    deny = parse_denylist("abc\n")
    cache = tmp_path / "fp"
    sync.check_drift(
        deny, fetch_remote=lambda: deny.fingerprint(), cache_file=cache, now=100.0
    )

    def boom() -> str | None:
        raise AssertionError("fetched despite fresh cache")

    fresh = sync.check_drift(deny, fetch_remote=boom, cache_file=cache, now=200.0)
    assert fresh.ok
    stale_unreachable = sync.check_drift(
        deny, fetch_remote=lambda: None, cache_file=cache, now=100.0 + 90000
    )
    assert stale_unreachable.ok


def test_drift_unreachable_without_cache_fails_with_escape_hatch(
    tmp_path: Path,
) -> None:
    result, fetches = _drift(tmp_path, None)
    assert fetches and not result.ok
    assert "PII_GUARD_SKIP_SYNC_CHECK=1" in result.reason


def test_fetch_remote_fingerprint_failure_is_none() -> None:
    assert sync.fetch_remote_fingerprint(None, FakeRunner(fail=True)) is None
    runner = FakeRunner(stdout="abc\n")
    assert sync.fetch_remote_fingerprint("o/r", runner) == "abc"
    assert runner.calls[0][0][-2:] == ["--repo", "o/r"]


def test_check_secret_matches() -> None:
    raw = f"{account_number()}\n"
    good = parse_denylist(raw).fingerprint()
    assert sync.check_secret_matches(raw, good).ok
    bad = sync.check_secret_matches(raw, "0" * 64)
    assert not bad.ok and raw.strip() not in bad.reason


# --- CLI ----------------------------------------------------------------------


def _stage_clean(repo: Path) -> None:
    (repo / "ok.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "ok.py")


def _deny_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    entry = account_number()
    path = tmp_path / "deny.txt"
    path.write_text(f"{entry}\n", encoding="utf-8")
    monkeypatch.setenv("PII_DENYLIST_FILE", str(path))
    return entry


def test_staged_scan_exits_two_on_drift(
    repo: Path,
    gitleaks: GitleaksStub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = _deny_file(tmp_path, monkeypatch)
    monkeypatch.delenv("PII_GUARD_SKIP_SYNC_CHECK", raising=False)
    monkeypatch.setattr(cli, "fetch_remote_fingerprint", lambda r: "0" * 64)
    _stage_clean(repo)
    assert cli.main(["scan", "--staged"]) == 2
    err = capsys.readouterr().err
    assert "make pii-denylist-push" in err and entry not in err


def test_skip_env_bypasses_drift_in_cli(
    repo: Path,
    gitleaks: GitleaksStub,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _deny_file(tmp_path, monkeypatch)
    monkeypatch.setenv("PII_GUARD_SKIP_SYNC_CHECK", "1")

    def boom(r: str | None) -> str | None:
        raise AssertionError("drift check ran")

    monkeypatch.setattr(cli, "fetch_remote_fingerprint", boom)
    _stage_clean(repo)
    assert cli.main(["scan", "--staged"]) == 0
    assert capsys.readouterr().err.count("sync check skipped") == 1


def test_denylist_check_and_verify_secret_cli(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = _deny_file(tmp_path, monkeypatch)
    fp = parse_denylist(f"{entry}\n").fingerprint()
    monkeypatch.setattr(cli, "fetch_remote_fingerprint", lambda r: fp)
    assert cli.main(["denylist", "check"]) == 0
    monkeypatch.setattr(cli, "fetch_remote_fingerprint", lambda r: "0" * 64)
    assert cli.main(["denylist", "check"]) == 2

    monkeypatch.setenv("PII_DENYLIST", f"{entry}\n")
    monkeypatch.setenv("PII_DENYLIST_SHA256", fp)
    assert cli.main(["denylist", "verify-secret"]) == 0
    monkeypatch.setenv("PII_DENYLIST_SHA256", "0" * 64)
    assert cli.main(["denylist", "verify-secret"]) == 2
    monkeypatch.delenv("PII_DENYLIST_SHA256")
    assert cli.main(["denylist", "verify-secret"]) == 2
    assert entry not in capsys.readouterr().err


def test_denylist_push_cli_uses_runner(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _deny_file(tmp_path, monkeypatch)
    runner = FakeRunner()
    real = sync.push_denylist
    monkeypatch.setattr(
        cli,
        "push_denylist",
        lambda raw, d, *, repo: real(raw, d, repo=repo, runner=runner),
    )
    assert cli.main(["denylist", "push"]) == 0
    assert runner.calls[0][1]["input"] == f"{entry}\n"


def test_push_then_check_with_fresh_cache_passes(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = _deny_file(tmp_path, monkeypatch)
    old = parse_denylist("old-entry\n").fingerprint()
    cache = sync.cache_file_for(cli._git_dir())
    sync.write_cache(cache, sync.now(), old)
    monkeypatch.setattr(cli, "push_denylist", lambda raw, d, *, repo: None)
    assert cli.main(["denylist", "push"]) == 0

    def boom() -> str | None:
        raise AssertionError("fetched despite fresh matching cache")

    deny = parse_denylist(f"{entry}\n")
    result = sync.check_drift(deny, fetch_remote=boom, cache_file=cache, now=sync.now())
    assert result.ok


def test_fresh_mismatching_cache_refetches_once(tmp_path: Path) -> None:
    deny = parse_denylist("abc\n")
    cache = tmp_path / "fp"
    sync.write_cache(cache, 100.0, "0" * 64)
    fetches: list[int] = []

    def fetch() -> str | None:
        fetches.append(1)
        return deny.fingerprint()

    assert sync.check_drift(deny, fetch_remote=fetch, cache_file=cache, now=200.0).ok
    assert len(fetches) == 1


def test_stale_cache_unreachable_edited_list_fails(tmp_path: Path) -> None:
    old = parse_denylist("abc\n")
    cache = tmp_path / "fp"
    sync.write_cache(cache, 100.0, old.fingerprint())
    edited = parse_denylist("abc\ndef\n")
    result = sync.check_drift(
        edited, fetch_remote=lambda: None, cache_file=cache, now=100.0 + 90000
    )
    assert not result.ok


def test_gh_failure_message_is_gh_specific(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    entry = _deny_file(tmp_path, monkeypatch)
    monkeypatch.setattr(
        cli,
        "push_denylist",
        lambda raw, d, *, repo: sync.push_denylist(
            raw, d, repo=repo, runner=FakeRunner(fail=True)
        ),
    )
    assert cli.main(["denylist", "push"]) == 2
    err = capsys.readouterr().err
    assert "gh secret set failed (exit 1)" in err and entry not in err
