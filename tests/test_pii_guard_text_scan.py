"""Tests for the checksum layer and text/notebook scanning."""

import json
import re
import time

import pytest

from pii_guard.checksums import aba_valid, find_checksum_spans, luhn_valid
from pii_guard.lists import Allowlist, parse_denylist
from pii_guard.text_scan import notebook_segments, scan_text
from pii_seeds import (
    account_number,
    assert_no_leak,
    card_number,
    person_name,
    routing_number,
)


def _flip_last_digit(number: str) -> str:
    return number[:-1] + str((int(number[-1]) + 1) % 10)


def test_luhn_valid_seed_and_rejects_off_by_one() -> None:
    card = card_number()
    assert luhn_valid(card)
    assert not luhn_valid(_flip_last_digit(card))


def test_aba_valid_seed() -> None:
    routing = routing_number()
    assert aba_valid(routing)
    assert not aba_valid(_flip_last_digit(routing))
    assert not aba_valid(routing[:-1])


def test_aba_rejects_invalid_prefix() -> None:
    # Prefix 13 is outside every allowed range; fix the check digit anyway.
    partial = "13" + "000000"
    weights = (3, 7, 1, 3, 7, 1, 3, 7)
    total = sum(int(c) * w for c, w in zip(partial, weights, strict=True))
    assert not aba_valid(partial + str((10 - total % 10) % 10))


def test_card_with_separators_is_found() -> None:
    card = card_number()
    spaced = " ".join(card[i : i + 4] for i in range(0, 16, 4))
    dashed = "-".join(card[i : i + 4] for i in range(0, 16, 4))
    for text in (f"pay {spaced} now", f"pay {dashed} now"):
        spans = find_checksum_spans(text)
        assert [s.rule for s in spans] == ["card-luhn"]
        assert text[spans[0].start : spans[0].end] in (spaced, dashed)


def _card_without_valid_longer_window(template: str) -> str:
    """Return a card whose wider neighbour-including windows fail Luhn.

    The longest Luhn-valid window wins by design, so a random card plus a
    neighbouring group is itself valid about one time in ten; skip those.
    """
    while True:
        card = card_number()
        groups = re.findall(r"\d+", template.format(c=card))
        windows = (
            "".join(groups[i : j + 1])
            for i in range(len(groups))
            for j in range(i, len(groups))
        )
        if not any(
            w != card and card in w and 13 <= len(w) <= 19 and luhn_valid(w)
            for w in windows
        ):
            return card


@pytest.mark.parametrize(
    "template",
    ["{c} 12 25", "{c} 123", "1 {c}", "{c} 2026", "{c}-12-25", "7 {c} 12 25 123"],
)
def test_card_found_next_to_other_digit_groups(template: str) -> None:
    card = _card_without_valid_longer_window(template)
    text = template.format(c=card)
    spans = find_checksum_spans(text)
    assert [(s.rule, text[s.start : s.end]) for s in spans] == [("card-luhn", card)]


def test_two_cards_in_one_candidate_are_both_found() -> None:
    a, b = card_number(), card_number()
    spans = find_checksum_spans(f"{a} {b}")
    assert [s.rule for s in spans] == ["card-luhn", "card-luhn"]


def test_long_run_of_digit_groups_is_linear(monkeypatch: pytest.MonkeyPatch) -> None:
    import pii_guard.checksums as checksums

    calls = 0
    real = checksums.luhn_valid

    def counting(digits: str) -> bool:
        nonlocal calls
        calls += 1
        return real(digits)

    monkeypatch.setattr(checksums, "luhn_valid", counting)
    groups = 2000
    start = time.perf_counter()
    checksums.find_checksum_spans("12 " * groups)
    elapsed = time.perf_counter() - start
    assert calls <= 19 * groups
    # Generous bound: the cubic version took minutes at this size.
    assert elapsed < 2.0


def test_scan_text_reports_card_routing_and_denylist_with_lines() -> None:
    card, routing, name = card_number(), routing_number(), person_name()
    text = f"card {card}\nrouting {routing}\nowner {name}\n"
    findings = scan_text(
        "docs/x.md",
        text,
        denylist=parse_denylist(name),
        allowlist=Allowlist(),
    )
    assert [(f.line, f.rule, f.layer) for f in findings] == [
        (1, "card-luhn", "checksum"),
        (2, "aba-routing", "checksum"),
        (3, "denylist", "denylist"),
    ]
    assert [f.length for f in findings] == [len(card), len(routing), len(name)]
    assert_no_leak(repr(findings), card, routing, name)


def test_allowlisted_span_dropped_but_neighbour_kept() -> None:
    safe, real = card_number(), card_number()
    text = f"{safe} and {real}\n"
    findings = scan_text(
        "a.txt", text, denylist=None, allowlist=Allowlist(literals=(safe,))
    )
    assert len(findings) == 1
    assert findings[0].length == len(real)
    assert findings[0].line == 1


def test_scan_text_skips_allowlisted_path() -> None:
    text = f"{card_number()}\n"
    allow = Allowlist(path_globs=("tests/fixtures/*",))
    assert scan_text("tests/fixtures/a.txt", text, denylist=None, allowlist=allow) == []
    assert scan_text("tests/other.txt", text, denylist=None, allowlist=allow)


def test_existing_fixture_values_are_not_flagged() -> None:
    text = "xxxxxx4444\nVisa ...1234\n2026-12-21\n"
    assert find_checksum_spans(text) == []
    assert scan_text("a.md", text, denylist=None, allowlist=Allowlist()) == []


@pytest.mark.parametrize("digits", ["12345678", "1" * 20])
def test_wrong_length_digit_runs_are_ignored(digits: str) -> None:
    assert find_checksum_spans(f"x {digits} y") == []


def test_digits_split_across_lines_are_not_a_card() -> None:
    card = card_number()
    assert find_checksum_spans(f"{card[:8]}\n{card[8:]}") == []


def test_account_number_is_not_misread_as_routing() -> None:
    acct = account_number()
    # 12 contiguous digits: never exactly nine, so no aba-routing finding.
    assert all(s.rule != "aba-routing" for s in find_checksum_spans(acct))


def _notebook(*cells: dict[str, object]) -> str:
    return json.dumps({"cells": list(cells), "nbformat": 4, "nbformat_minor": 5})


def test_notebook_segments_include_outputs() -> None:
    card = card_number()
    raw = _notebook(
        {"cell_type": "markdown", "source": ["# title\n", "text"]},
        {
            "cell_type": "code",
            "source": "print(1)",
            "outputs": [
                {"output_type": "stream", "name": "stdout", "text": [f"{card}\n"]},
                {
                    "output_type": "display_data",
                    "data": {"text/plain": "plain", "image/png": "AAAA"},
                },
            ],
        },
    )
    segments = notebook_segments(raw)
    assert (0, "# title\ntext") in segments
    assert (1, "print(1)") in segments
    assert (1, f"{card}\n") in segments
    assert (1, "plain") in segments
    assert all("AAAA" not in text for _, text in segments)
    findings = [
        f
        for cell, text in segments
        for f in scan_text(
            "nb.ipynb", text, denylist=None, allowlist=Allowlist(), cell=cell
        )
    ]
    assert [(f.cell, f.rule) for f in findings] == [(1, "card-luhn")]
    assert_no_leak(repr(findings), card)


def test_notebook_segments_invalid_json_raises_without_content() -> None:
    secret = card_number()
    with pytest.raises(ValueError) as exc:
        notebook_segments(f"{secret} not json")
    assert_no_leak(str(exc.value), secret)
