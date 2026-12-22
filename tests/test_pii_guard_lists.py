"""Tests for pii_guard findings, allowlist and denylist."""

import hashlib
import os
import sys
from pathlib import Path

import pytest

from pii_guard.findings import Finding, format_finding
from pii_guard.lists import (
    ListError,
    load_allowlist,
    load_denylist,
    parse_allowlist,
    parse_denylist,
)
from pii_seeds import account_number, assert_no_leak, card_number, person_name


def test_allowlist_parses_literals_paths_and_comments(tmp_path: Path) -> None:
    f = tmp_path / ".pii-allowlist"
    f.write_text(
        "xxxxxx4444  # synthetic fixture\n"
        "path:.gitleaks.toml  # guard config\n"
        "\n"
        "# comment\n"
    )
    allow = load_allowlist(f)
    assert allow.literals == ("xxxxxx4444",)
    assert allow.allows_path(".gitleaks.toml")
    assert not allow.allows_path("src/x.py")


def test_allowlist_missing_file_is_empty(tmp_path: Path) -> None:
    allow = load_allowlist(tmp_path / "nope")
    assert allow.literals == () and allow.path_globs == ()


def test_allowlist_value_match_is_case_and_whitespace_insensitive() -> None:
    allow = parse_allowlist("Jane   Example\n")
    assert allow.allows_value("  jane example ")
    assert not allow.allows_value("jane examples")


def test_denylist_matches_case_insensitive_and_collapsed_whitespace() -> None:
    deny = parse_denylist("Jane  Q Example\n")
    text = "hi jane q   example!"
    spans = deny.find(text)
    assert len(spans) == 1
    assert text[spans[0].start : spans[0].end] == "jane q   example"
    assert spans[0].rule == "denylist"
    assert deny.find("jane q examples") == []


@pytest.mark.parametrize("text", ["1234-5678 9012", "1234 5678 9012", "123456789012"])
def test_denylist_digit_entry_matches_with_separators(text: str) -> None:
    deny = parse_denylist("123456789012\n")
    spans = deny.find(f"x {text} y")
    assert len(spans) == 1
    assert (spans[0].start, spans[0].end) == (2, 2 + len(text))


def test_denylist_digit_entry_does_not_match_across_newline() -> None:
    acct = account_number()
    deny = parse_denylist(acct)
    assert deny.find(f"{acct[:4]}\n{acct[4:]}") == []
    assert len(deny.find(f"{acct[:4]}\t{acct[4:]}")) == 1


def test_denylist_digit_entry_not_inside_longer_number() -> None:
    assert parse_denylist("123456789012").find("91234567890123") == []


def test_denylist_ignores_comments_and_blanks() -> None:
    assert len(parse_denylist("# c\n\n  \nfoo\nFOO\n")) == 1


def test_fingerprint_is_order_and_duplicate_independent() -> None:
    assert (
        parse_denylist("b\na\na").fingerprint() == parse_denylist("a\nb").fingerprint()
    )
    assert parse_denylist("a\nb").fingerprint() == hashlib.sha256(b"a\nb").hexdigest()


def test_format_finding_never_contains_value() -> None:
    card, name = card_number(), person_name()
    f = Finding("tests/x.py", 12, "card-luhn", "checksum", len(card))
    assert format_finding(f) == "tests/x.py:12 [checksum/card-luhn] (16 chars)"
    nb = Finding("nb.ipynb", 2, "denylist", "denylist", len(name), cell=3)
    assert format_finding(nb).startswith("nb.ipynb:cell 3:line 2 [denylist/denylist]")
    assert_no_leak(format_finding(f) + format_finding(nb), card, name)


def test_load_denylist_unreadable_raises_without_contents(tmp_path: Path) -> None:
    secret = account_number()
    bad = tmp_path / "deny.txt"
    bad.write_bytes(secret.encode() + b"\n\xff\xfe")
    with pytest.raises(ListError) as exc:
        load_denylist(bad)
    assert str(bad) in str(exc.value)
    assert_no_leak(str(exc.value) + repr(exc.value), secret)
    assert exc.value.__cause__ is None and exc.value.__suppress_context__

    with pytest.raises(ListError):
        load_denylist(tmp_path / "missing.txt")


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0, reason="needs chmod semantics"
)
def test_load_denylist_permission_error(tmp_path: Path) -> None:
    f = tmp_path / "deny.txt"
    f.write_text("x")
    f.chmod(0)
    with pytest.raises(ListError):
        load_denylist(f)
