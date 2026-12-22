import json
import os
import re
import shutil
import subprocess
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pii_guard.gitleaks_layer import (
    GitleaksMissing,
    _glob_to_regex,
    build_config,
    run_gitleaks,
)
from pii_guard.lists import Allowlist
from pii_seeds import account_number, assert_no_leak

BASE = Path(__file__).resolve().parent.parent / ".gitleaks.toml"
FAKE_BIN = "python3"  # any binary that exists on PATH


Runner = Callable[..., subprocess.CompletedProcess[str]]


def _fake_runner(
    report: object, returncode: int = 0, calls: list[Any] | None = None
) -> Runner:
    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if calls is not None:
            calls.append((cmd, kwargs))
        out = Path(cmd[cmd.index("-r") + 1])
        out.write_text(json.dumps(report), encoding="utf-8")
        return subprocess.CompletedProcess(cmd, returncode, "", "")

    return runner


def test_build_config_escapes_literals_and_paths() -> None:
    allow = Allowlist(literals=("a.b+c",), path_globs=("docs/*.md", "x?[ab]"))
    cfg = tomllib.loads(build_config(Path("/abs/base.toml"), allow))
    assert cfg["extend"]["path"] == "/abs/base.toml"
    (block,) = cfg["allowlists"]
    assert block["regexTarget"] == "match"
    assert block["regexes"] == [re.escape("a.b+c")]
    assert block["paths"] == [r"^docs/.*\.md$", "^x.[ab]$"]


def test_build_config_anchors_paths_to_root() -> None:
    allow = Allowlist(path_globs=("tests/*",))
    cfg = tomllib.loads(build_config(Path("/b.toml"), allow, root=Path("/t.mp/s")))
    (pattern,) = cfg["allowlists"][0]["paths"]
    assert re.search(pattern, "/t.mp/s/tests/a.py")
    assert not re.search(pattern, "/tXmp/s/tests/a.py")


def test_build_config_empty_allowlist_is_valid_toml() -> None:
    cfg = tomllib.loads(build_config(Path("/b.toml"), Allowlist()))
    assert cfg == {"extend": {"path": "/b.toml"}}


def test_build_config_omits_empty_keys() -> None:
    only_lit = tomllib.loads(build_config(Path("/b"), Allowlist(literals=("v",))))
    assert "paths" not in only_lit["allowlists"][0]
    only_path = tomllib.loads(build_config(Path("/b"), Allowlist(path_globs=("a",))))
    assert "regexes" not in only_path["allowlists"][0]


def test_build_config_handles_astral_control_and_del_chars() -> None:
    lit = 'e\U0001f600\x7f\x01"\\\n'
    cfg = tomllib.loads(build_config(Path("/b"), Allowlist(literals=(lit,))))
    assert cfg["allowlists"][0]["regexes"] == [re.escape(lit)]


def test_run_gitleaks_missing_report_with_zero_exit_is_clean() -> None:
    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, "", "")

    assert (
        run_gitleaks(
            {"a.txt": "x"},
            Allowlist(),
            base_config=BASE,
            binary=FAKE_BIN,
            runner=runner,
        )
        == []
    )


@pytest.mark.parametrize(
    ("glob", "path", "expected"),
    [
        ("tests/*", "tests/a/b.py", True),
        ("tests/*", "src/tests/a.py", False),
        ("*.md", "docs/a.md", True),
        ("a?c", "abc", True),
        ("a?c", "abbc", False),
        ("[!a]x", "bx", True),
        ("[!a]x", "ax", False),
        ("a[", "a[", True),
    ],
)
def test_glob_regex_agrees_with_allowlist(glob: str, path: str, expected: bool) -> None:
    regex = "^" + _glob_to_regex(glob) + "$"
    assert bool(re.search(regex, path)) is expected
    assert Allowlist(path_globs=(glob,)).allows_path(path) is expected


def test_repo_config_has_exactly_two_rules_and_uses_no_lookaround() -> None:
    cfg = tomllib.loads(BASE.read_text(encoding="utf-8"))
    assert cfg["extend"]["useDefault"] is True
    assert [r["id"] for r in cfg["rules"]] == [
        "pii-long-digit-run",
        "pii-account-context",
    ]
    for rule in cfg["rules"]:
        assert "(?=" not in rule["regex"]
        assert "(?!" not in rule["regex"]
        assert "(?<" not in rule["regex"]
    digit = cfg["rules"][0]
    assert digit["secretGroup"] == 1
    assert re.search(digit["regex"], "x " + account_number() + ";")


def test_run_gitleaks_maps_report_to_findings() -> None:
    secret = account_number()
    report: list[dict[str, Any]] = [
        {
            "File": "PLACEHOLDER",
            "StartLine": 3,
            "StartColumn": 1,
            "EndColumn": 20,
            "RuleID": "pii-account-context",
            "Secret": "REDACTED",
            "Match": "REDACTED",
        }
    ]
    calls: list[Any] = []

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        scan = cmd[cmd.index("dir") + 1]
        assert (Path(scan) / "tests" / "a.py").read_text() == "Account: " + secret
        report[0]["File"] = str(Path(scan) / "tests" / "a.py")
        return _fake_runner(report, calls=calls)(cmd, **kwargs)

    found = run_gitleaks(
        {"tests/a.py": "Account: " + secret},
        Allowlist(),
        base_config=BASE,
        binary=FAKE_BIN,
        runner=runner,
    )
    assert [(f.path, f.line, f.rule, f.layer, f.length) for f in found] == [
        ("tests/a.py", 3, "pii-account-context", "gitleaks", 20)
    ]
    cmd = calls[0][0]
    for flag in ("--redact", "--no-banner", "--exit-code", "-f", "json"):
        assert flag in cmd
    assert cmd[cmd.index("--exit-code") + 1] == "0"
    assert_no_leak(repr(found), secret)


def test_run_gitleaks_config_extends_repo_config() -> None:
    seen: dict[str, str] = {}

    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen["cfg"] = Path(cmd[cmd.index("-c") + 1]).read_text()
        return _fake_runner([])(cmd, **kwargs)

    run_gitleaks(
        {"a.txt": "x"},
        Allowlist(literals=("v",)),
        base_config=BASE,
        binary=FAKE_BIN,
        runner=runner,
    )
    cfg = tomllib.loads(seen["cfg"])
    assert cfg["extend"]["path"] == str(BASE.resolve())


def test_run_gitleaks_empty_report_and_null_report() -> None:
    reports: list[object] = [[], None]
    for report in reports:
        assert (
            run_gitleaks(
                {"a.txt": "x"},
                Allowlist(),
                base_config=BASE,
                binary=FAKE_BIN,
                runner=_fake_runner(report),
            )
            == []
        )


def test_run_gitleaks_nonzero_exit_raises_without_output() -> None:
    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 2, "SECRETOUT", "SECRETERR")

    with pytest.raises(RuntimeError) as exc:
        run_gitleaks(
            {"a.txt": "x"},
            Allowlist(),
            base_config=BASE,
            binary=FAKE_BIN,
            runner=runner,
        )
    assert "SECRET" not in str(exc.value)


def test_run_gitleaks_unreadable_report_raises() -> None:
    def runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        Path(cmd[cmd.index("-r") + 1]).write_text("{not json")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    with pytest.raises(RuntimeError, match="unreadable"):
        run_gitleaks(
            {"a.txt": "x"},
            Allowlist(),
            base_config=BASE,
            binary=FAKE_BIN,
            runner=runner,
        )


def test_run_gitleaks_missing_binary_raises() -> None:
    with pytest.raises(GitleaksMissing, match="brew install gitleaks"):
        run_gitleaks(
            {"a.txt": "x"},
            Allowlist(),
            base_config=BASE,
            binary="definitely-not-gitleaks",
        )


@pytest.mark.pii
def test_real_gitleaks_catches_seeded_account_context() -> None:
    if shutil.which("gitleaks") is None:
        if os.environ.get("PII_GUARD_REQUIRE_GITLEAKS") == "1":
            pytest.fail("gitleaks not on PATH but PII_GUARD_REQUIRE_GITLEAKS=1")
        pytest.skip("gitleaks not on PATH")
    seed = account_number()
    found = run_gitleaks(
        {"tests/a.py": "Account number: " + seed + "\n"},
        Allowlist(),
        base_config=BASE,
    )
    assert [f.rule for f in found].count("pii-account-context") == 1
    assert_no_leak(repr(found), seed)
