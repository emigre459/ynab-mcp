"""Tests for the statement-format registry (``ynab_mcp.statement_formats``)."""

from __future__ import annotations

import re
from datetime import date

import pytest

from ynab_mcp import statement_formats
from ynab_mcp.reconcile import (
    StatementInfo,
    StatementParseError,
    parse_statement_text,
    resolve_statement_file,
)
from ynab_mcp.statement_formats import (
    FORMATS,
    StatementFormat,
    detect_format,
    get_format,
)


def _parse_toy(text: str, account_tail: str | None) -> StatementInfo:
    m = re.search(r"acct (\d{4}) (\d+\.\d\d) -> (\d+\.\d\d)", text)
    if not m:
        raise StatementParseError("Toy statement: no account line.")
    return StatementInfo(
        bank="toy",
        account_tail=m.group(1),
        period_start=date(2026, 1, 1),
        period_end=date(2026, 1, 31),
        beginning_balance=float(m.group(2)),
        ending_balance=float(m.group(3)),
    )


TOY = StatementFormat(
    id="toy",
    display_name="Toy Credit Union",
    issuer_markers=("toy credit union",),
    combined=False,
    parse=_parse_toy,
)


class TestRegistry:
    def test_ships_two_formats_with_unique_ids(self) -> None:
        ids = [f.id for f in FORMATS]
        assert ids == ["chase", "ally"]
        assert len(set(ids)) == len(ids)

    def test_get_format_returns_registered_format(self) -> None:
        assert get_format("ally").combined is True
        assert get_format("chase").combined is False

    def test_get_format_unknown_id_names_supported_ids(self) -> None:
        with pytest.raises(ValueError, match="chase, ally"):
            get_format("nope")


class TestDetection:
    def test_no_markers_raises_listing_supported_formats(self) -> None:
        with pytest.raises(StatementParseError, match="Supported formats: chase, ally"):
            detect_format("nothing recognizable here")

    def test_tie_raises(self) -> None:
        with pytest.raises(StatementParseError):
            detect_format("Ally Bank ... JPMorgan Chase")

    def test_a_new_format_is_detected_and_parsed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(statement_formats, "FORMATS", (*FORMATS, TOY))
        text = "Toy Credit Union\nacct 9999 100.00 -> 75.50\nToy Credit Union"
        assert detect_format(text) is TOY
        info = parse_statement_text(text)
        assert (info.bank, info.account_tail, info.statement_net) == (
            "toy",
            "9999",
            -24.5,
        )


class TestResolveStatementFile:
    def test_unknown_format_id_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown statement format"):
            resolve_statement_file(
                "nope", "1111", ["1111 - Checking - Jun 30, 2026.pdf"]
            )

    def test_new_single_account_format_matches_by_tail(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(statement_formats, "FORMATS", (*FORMATS, TOY))
        files = ["toy-9999-2026-01-31.pdf", "toy-9999-2026-02-28.pdf"]
        assert resolve_statement_file("toy", "9999", files) == "toy-9999-2026-02-28.pdf"
