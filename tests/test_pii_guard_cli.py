"""Tests for scan targets, ``run_scan`` and the ``pii_guard`` CLI."""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from pii_guard import cli
from pii_guard.findings import Finding
from pii_guard.gitleaks_layer import GitleaksMissing
from pii_guard.lists import Allowlist
from pii_guard.targets import ScanTarget, parse_added_lines, text_target
from pii_seeds import account_number, assert_no_leak, card_number, routing_number

REPO_GITLEAKS = Path(__file__).resolve().parent.parent / ".gitleaks.toml"

GitleaksStub = list[dict[str, str]]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _commit(repo: Path, message: str) -> str:
    _git(repo, "commit", "-q", "--no-verify", "-m", message)
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a temp git repo with ``.gitleaks.toml`` committed; chdir into it."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.name", "Test")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "commit.gpgsign", "false")
    shutil.copy(REPO_GITLEAKS, root / ".gitleaks.toml")
    _git(root, "add", ".gitleaks.toml")
    _commit(root, "init")
    monkeypatch.chdir(root)
    monkeypatch.delenv("PII_DENYLIST", raising=False)
    monkeypatch.delenv("PII_DENYLIST_FILE", raising=False)
    monkeypatch.delenv("CI", raising=False)
    return root


@pytest.fixture
def gitleaks(monkeypatch: pytest.MonkeyPatch) -> GitleaksStub:
    """Stub ``run_gitleaks``; record the files it was handed (no binary here)."""
    calls: GitleaksStub = []

    def fake(
        files: Mapping[str, str], allowlist: Allowlist, **kwargs: Any
    ) -> list[Finding]:
        calls.append(dict(files))
        return []

    monkeypatch.setattr(cli, "run_gitleaks", fake)
    return calls


def _json(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    out = capsys.readouterr().out
    result: list[dict[str, Any]] = json.loads(out)
    return result


# --- hunk parsing -----------------------------------------------------------


def test_parse_added_lines_hunk_headers() -> None:
    diff = "\n".join(
        [
            "diff --git a.py a.py",
            "--- a.py",
            "+++ a.py",
            "@@ -1,0 +2,3 @@",
            "+x",
            "@@ -9 +12 @@",
            "@@ -20,2 +30,0 @@",
            "diff --git b.py b.py",
            "--- /dev/null",
            "+++ b.py",
            "@@ -0,0 +1,2 @@",
        ]
    )
    assert parse_added_lines(diff) == {
        "a.py": frozenset({2, 3, 4, 12}),
        "b.py": frozenset({1, 2}),
    }


def test_parse_added_lines_unquotes_special_paths() -> None:
    diff = 'diff --git x y\n+++ "we\\"ird\\tname.py"\n@@ -0,0 +1 @@\n'
    assert parse_added_lines(diff) == {'we"ird\tname.py': frozenset({1})}


def test_parse_added_lines_ignores_plus_lines_in_hunk_bodies() -> None:
    diff = "diff --git a.py a.py\n+++ a.py\n@@ -0,0 +1,2 @@\n+++ b.py\n+x\n"
    assert parse_added_lines(diff) == {"a.py": frozenset({1, 2})}


# --- staged mode --------------------------------------------------------------


def test_staged_reports_only_added_lines(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    old_card, new_card = card_number(), card_number()
    (repo / "old.py").write_text(f"a = 1\n{old_card}\n", encoding="utf-8")
    _git(repo, "add", "old.py")
    _commit(repo, "old")
    with (repo / "old.py").open("a", encoding="utf-8") as fh:
        fh.write(f"b = 2\n{new_card}\n")
    _git(repo, "add", "old.py")

    assert cli.main(["scan", "--staged", "--format", "json"]) == 1
    findings = _json(capsys)
    assert [(f["path"], f["line"], f["rule"]) for f in findings] == [
        ("old.py", 4, "card-luhn")
    ]
    assert gitleaks and "old.py" in gitleaks[0]


def test_staged_output_has_file_line_rule_and_no_value(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    card = card_number()
    (repo / "new.py").write_text(f"x = 1\n{card}\n", encoding="utf-8")
    _git(repo, "add", "new.py")

    assert cli.main(["scan", "--staged"]) == 1
    captured = capsys.readouterr()
    assert "new.py:2 [checksum/card-luhn] (16 chars)" in captured.err
    assert "1 finding" in captured.err
    assert_no_leak(captured.out + captured.err, card)


def test_clean_stage_exits_zero(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "clean.py").write_text("print('hello')\n", encoding="utf-8")
    _git(repo, "add", "clean.py")
    assert cli.main(["scan", "--staged"]) == 0
    assert "0 findings" in capsys.readouterr().err


def test_missing_gitleaks_exits_two_with_hint(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    git = shutil.which("git")
    assert git is not None
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "git").symlink_to(git)
    (repo / "clean.py").write_text("print('hello')\n", encoding="utf-8")
    _git(repo, "add", "clean.py")
    monkeypatch.setenv("PATH", str(bindir))

    assert cli.main(["scan", "--staged"]) == 2
    assert "brew install gitleaks" in capsys.readouterr().err


def test_deleted_and_renamed_files(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    old_card, doomed_card, new_card = card_number(), card_number(), card_number()
    body = "".join(f"line_{i} = {i}\n" for i in range(10))
    (repo / "before.py").write_text(f"{body}{old_card}\n", encoding="utf-8")
    (repo / "doomed.py").write_text(f"{doomed_card}\n", encoding="utf-8")
    _git(repo, "add", "before.py", "doomed.py")
    _commit(repo, "seed")

    _git(repo, "mv", "before.py", "after.py")
    with (repo / "after.py").open("a", encoding="utf-8") as fh:
        fh.write(f"{new_card}\n")
    _git(repo, "add", "after.py")
    _git(repo, "rm", "-q", "doomed.py")
    status = _git(repo, "diff", "--cached", "--name-status", "-M")
    assert status.startswith("R")

    assert cli.main(["scan", "--staged", "--format", "json"]) == 1
    findings = _json(capsys)
    assert [(f["path"], f["line"]) for f in findings] == [("after.py", 12)]
    assert set(gitleaks[0]) == {"after.py"}


def test_binary_file_skipped_and_listed(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    card = card_number()
    (repo / "stmt.pdf").write_bytes(b"%PDF\x00\n" + card.encode() + b"\n")
    (repo / "latin.txt").write_bytes(b"caf\xe9\n" + card.encode() + b"\n")
    _git(repo, "add", "stmt.pdf", "latin.txt")

    assert cli.main(["scan", "--staged"]) == 0
    err = capsys.readouterr().err
    assert err.count("skipped (binary): stmt.pdf") == 1
    assert err.count("skipped (binary): latin.txt") == 1
    assert_no_leak(err, card)
    assert not gitleaks


def test_invalid_notebook_scanned_as_raw_text(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    card = card_number()
    (repo / "bad.ipynb").write_text(f"{{not json\n{card}\n", encoding="utf-8")
    _git(repo, "add", "bad.ipynb")

    assert cli.main(["scan", "--staged"]) == 1
    err = capsys.readouterr().err
    assert err.count("invalid notebook, scanned as text: bad.ipynb") == 1
    assert "bad.ipynb:2 [checksum/card-luhn] (16 chars)" in err
    assert_no_leak(err, card)
    assert "bad.ipynb" in gitleaks[0]


def test_gitattributes_binary_text_file_still_scanned(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / ".gitattributes").write_text("*.csv -diff\n", encoding="utf-8")
    _git(repo, "add", ".gitattributes")
    _commit(repo, "attrs")
    card = card_number()
    (repo / "s.csv").write_text(f"date,amount\n{card}\n", encoding="utf-8")
    _git(repo, "add", "s.csv")

    assert cli.main(["scan", "--staged", "--format", "json"]) == 1
    findings = _json(capsys)
    assert [(f["path"], f["line"]) for f in findings] == [("s.csv", 2)]


def test_type_change_is_scanned(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / "target.txt").write_text("x\n", encoding="utf-8")
    (repo / "link.txt").symlink_to("target.txt")
    _git(repo, "add", "target.txt", "link.txt")
    _commit(repo, "link")
    card = card_number()
    (repo / "link.txt").unlink()
    (repo / "link.txt").write_text(f"{card}\n", encoding="utf-8")
    _git(repo, "add", "link.txt")
    assert _git(repo, "diff", "--cached", "--name-status").startswith("T")

    assert cli.main(["scan", "--staged", "--format", "json"]) == 1
    assert [(f["path"], f["line"]) for f in _json(capsys)] == [("link.txt", 1)]


def test_notebook_cell_finding_reported_for_changed_notebook(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    card = card_number()
    nb = {
        "cells": [
            {"cell_type": "code", "source": "x = 1\n", "outputs": []},
            {"cell_type": "markdown", "source": ["intro\n", f"{card}\n"]},
        ]
    }
    (repo / "nb.ipynb").write_text(json.dumps(nb, indent=1), encoding="utf-8")
    _git(repo, "add", "nb.ipynb")

    assert cli.main(["scan", "--staged", "--format", "json"]) == 1
    findings = _json(capsys)
    assert [(f["path"], f["cell"], f["line"]) for f in findings] == [("nb.ipynb", 1, 2)]


# --- diff / all / text modes --------------------------------------------------


def test_diff_mode_uses_head_content(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _git(repo, "rev-parse", "HEAD").strip()
    card = card_number()
    (repo / "feature.py").write_text(f"y = 2\n{card}\n", encoding="utf-8")
    _git(repo, "add", "feature.py")
    head = _commit(repo, "feature")
    # The working tree and index now differ from head; only head counts.
    (repo / "feature.py").write_text("y = 2\n", encoding="utf-8")
    _git(repo, "add", "feature.py")

    assert cli.main(["scan", "--diff", f"{base}...{head}", "--format", "json"]) == 1
    findings = _json(capsys)
    assert [(f["path"], f["line"]) for f in findings] == [("feature.py", 2)]


def test_diff_mode_rejects_range_without_three_dots(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["scan", "--diff", "main"]) == 2
    assert "BASE...HEAD" in capsys.readouterr().err


@pytest.mark.parametrize("rng", ["--output=x...HEAD", "HEAD...-p", "nosuchrev...HEAD"])
def test_diff_mode_rejects_option_like_or_unknown_revs(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str], rng: str
) -> None:
    assert cli.main(["scan", f"--diff={rng}"]) == 2
    assert "not a commit" in capsys.readouterr().err
    assert not (repo / "x...HEAD").exists()


def test_all_mode_skips_tracked_symlinks(
    repo: Path,
    tmp_path: Path,
    gitleaks: GitleaksStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text(f"{card_number()}\n", encoding="utf-8")
    (repo / "escape.txt").symlink_to(outside)
    _git(repo, "add", "escape.txt")
    _commit(repo, "symlink")

    assert cli.main(["scan", "--all", "--format", "json"]) == 0
    assert _json(capsys) == []
    assert "escape.txt" not in gitleaks[0]


def test_all_mode_reports_every_line(
    repo: Path, gitleaks: GitleaksStub, capsys: pytest.CaptureFixture[str]
) -> None:
    card = card_number()
    (repo / "tracked.py").write_text(f"{card}\n", encoding="utf-8")
    _git(repo, "add", "tracked.py")
    _commit(repo, "tracked")

    assert cli.main(["scan", "--all", "--format", "json"]) == 1
    findings = _json(capsys)
    assert [(f["path"], f["line"]) for f in findings] == [("tracked.py", 1)]
    assert set(gitleaks[0]) == {".gitleaks.toml", "tracked.py"}


def test_text_mode_json_output_shape(
    repo: Path,
    tmp_path: Path,
    gitleaks: GitleaksStub,
    capsys: pytest.CaptureFixture[str],
) -> None:
    card, routing = card_number(), routing_number()
    body = tmp_path / "body.txt"
    body.write_bytes(f"hello\r\nthere\r\n{card}\r\n".encode())
    title = tmp_path / "title.txt"
    title.write_text(f"{routing}\n", encoding="utf-8")

    rc = cli.main(
        ["scan", "--text", str(body), "--title", str(title), "--format", "json"]
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert_no_leak(out, card, routing)
    assert json.loads(out) == [
        {
            "path": "body",
            "line": 3,
            "cell": None,
            "rule": "card-luhn",
            "layer": "checksum",
            "length": 16,
        },
        {
            "path": "title",
            "line": 1,
            "cell": None,
            "rule": "aba-routing",
            "layer": "checksum",
            "length": 9,
        },
    ]


def test_text_target_normalizes_crlf(tmp_path: Path) -> None:
    file = tmp_path / "b.txt"
    file.write_bytes(b"a\r\nb\r\n")
    assert text_target(file) == ScanTarget("text", "a\nb\n", None)
    assert text_target(file, label="body").path == "body"


# --- denylist sources ---------------------------------------------------------


def test_denylist_from_env_content_and_file(
    repo: Path,
    tmp_path: Path,
    gitleaks: GitleaksStub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    acct = account_number()
    body = tmp_path / "body.txt"
    body.write_text(f"ref\n{acct}\n", encoding="utf-8")
    argv = ["scan", "--text", str(body), "--format", "json"]

    # Neither set: denylist layer off, no error.
    assert cli.main(argv) == 0
    assert _json(capsys) == []

    monkeypatch.setenv("PII_DENYLIST", f"# comment\n{acct}\n")
    assert cli.main(argv) == 1
    out = capsys.readouterr().out
    assert_no_leak(out, acct)
    assert [(f["layer"], f["line"]) for f in json.loads(out)] == [("denylist", 2)]
    monkeypatch.delenv("PII_DENYLIST")

    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    (home / ".config" / "deny.txt").write_text(f"{acct}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PII_DENYLIST_FILE", "~/.config/deny.txt")
    assert cli.main(argv) == 1
    assert [f["layer"] for f in _json(capsys)] == ["denylist"]

    # Both set: the content variable wins over the file.
    monkeypatch.setenv("PII_DENYLIST", "something-else-entirely\n")
    assert cli.main(argv) == 0
    assert _json(capsys) == []


def test_unreadable_denylist_file_exits_two(
    repo: Path,
    tmp_path: Path,
    gitleaks: GitleaksStub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("PII_DENYLIST_FILE", str(tmp_path / "missing.txt"))
    body = tmp_path / "body.txt"
    body.write_text("hi\n", encoding="utf-8")
    assert cli.main(["scan", "--text", str(body)]) == 2
    assert "cannot read denylist file" in capsys.readouterr().err


def test_ci_without_denylist_prints_one_notice(
    repo: Path,
    tmp_path: Path,
    gitleaks: GitleaksStub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("PII_DENYLIST", "")
    body = tmp_path / "body.txt"
    body.write_text("hi\n", encoding="utf-8")
    assert cli.main(["scan", "--text", str(body)]) == 0
    assert capsys.readouterr().err.count("denylist layer skipped") == 1


# --- error mapping and run_scan details ---------------------------------------


def _raising(exc: Exception) -> Callable[..., list[Finding]]:
    def fake(*args: Any, **kwargs: Any) -> list[Finding]:
        raise exc

    return fake


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (GitleaksMissing("x"), "brew install gitleaks"),
        (RuntimeError("gitleaks failed with exit code 3"), "exit code 3"),
    ],
)
def test_gitleaks_errors_exit_two(
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: Exception,
    expected: str,
) -> None:
    monkeypatch.setattr(cli, "run_gitleaks", _raising(exc))
    body = tmp_path / "body.txt"
    body.write_text("hi\n", encoding="utf-8")
    assert cli.main(["scan", "--text", str(body)]) == 2
    assert expected in capsys.readouterr().err


def test_presidio_unavailable_exits_two(
    repo: Path,
    tmp_path: Path,
    gitleaks: GitleaksStub,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def no_presidio(allowlist: Allowlist) -> Callable[[ScanTarget], list[Finding]]:
        raise ImportError("no presidio")

    monkeypatch.setattr(cli, "_build_presidio", no_presidio)
    body = tmp_path / "body.txt"
    body.write_text("hi\n", encoding="utf-8")
    assert cli.main(["scan", "--text", str(body), "--presidio"]) == 2
    assert "uv sync --group pii" in capsys.readouterr().err


def test_run_scan_keeps_distinct_rules_and_dedupes_identical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    card = card_number()
    dup = Finding("f.py", 1, "pii-long-digit-run", "gitleaks", 16)
    monkeypatch.setattr(cli, "run_gitleaks", lambda *a, **k: [dup, dup])
    target = ScanTarget("f.py", f"{card}\n", None)
    denylist = cli.parse_denylist(f"{card}\n")
    presidio_hits = [Finding("f.py", 1, "person", "presidio", 5)] * 2

    findings = cli.run_scan(
        [target],
        denylist=denylist,
        allowlist=Allowlist(),
        base_config=REPO_GITLEAKS,
        presidio=lambda t: list(presidio_hits),
    )
    assert sorted((f.layer, f.rule) for f in findings) == [
        ("checksum", "card-luhn"),
        ("denylist", "denylist"),
        ("gitleaks", "pii-long-digit-run"),
        ("presidio", "person"),
    ]


def test_run_scan_filters_gitleaks_and_presidio_to_added_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli,
        "run_gitleaks",
        lambda *a, **k: [
            Finding("f.py", 1, "r", "gitleaks", 3),
            Finding("f.py", 2, "r", "gitleaks", 3),
        ],
    )
    target = ScanTarget("f.py", "a\nb\n", frozenset({2}))
    findings = cli.run_scan(
        [target],
        denylist=None,
        allowlist=Allowlist(),
        base_config=REPO_GITLEAKS,
        presidio=lambda t: [Finding("f.py", 1, "person", "presidio", 4)],
    )
    assert [(f.layer, f.line) for f in findings] == [("gitleaks", 2)]


def test_module_entry_point_runs(repo: Path) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("PII_")}
    proc = subprocess.run(
        [sys.executable, "-m", "pii_guard", "--help"],
        cwd=repo,
        env={**env, "PYTHONPATH": str(Path(cli.__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert "scan" in proc.stdout
