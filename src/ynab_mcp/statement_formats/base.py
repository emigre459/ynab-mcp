"""Shared types for statement formats: parsed result, parse error, format spec."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

MONTHS = {
    m[:3].lower(): i
    for i, m in enumerate(
        [
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ],
        start=1,
    )
}


class StatementParseError(ValueError):
    """Raised when statement text can't be parsed into a :class:`StatementInfo`."""


@dataclass(frozen=True)
class StatementInfo:
    """The facts a reconcile needs from one account's statement period.

    Attributes
    ----------
    bank : str
        The id of the :class:`StatementFormat` that parsed it (e.g. ``"chase"``).
    account_tail : str
        The last four of the account number (e.g. ``"1111"``).
    period_start, period_end : datetime.date
        The statement period's inclusive bounds.
    beginning_balance, ending_balance : float
        The statement's opening and closing balances, in dollars.
    """

    bank: str
    account_tail: str
    period_start: date
    period_end: date
    beginning_balance: float
    ending_balance: float

    @property
    def statement_net(self) -> float:
        """The statement's net change over the period (``ending - beginning``)."""
        return round(self.ending_balance - self.beginning_balance, 2)


@dataclass(frozen=True)
class StatementFormat:
    """One supported statement format: how to recognize it and how to parse it.

    Attributes
    ----------
    id : str
        Stable identifier, reported as :attr:`StatementInfo.bank`.
    display_name : str
        Human-readable issuer name for docs and error messages.
    issuer_markers : tuple of str
        Lower-case strings the issuer prints on its own statements. Detection counts
        their occurrences; the format with the uniquely highest count wins.
    combined : bool
        ``True`` when one PDF holds several accounts: parsing needs an account tail and
        filenames carry no tail, so files are matched with :attr:`claims_filename`.
    parse : callable
        ``parse(text, account_tail) -> StatementInfo``.
    claims_filename : callable, optional
        ``claims_filename(name) -> bool``: recognizes this format's files by name alone.
        Required for ``combined`` formats; single-account formats match by tail instead.
    """

    id: str
    display_name: str
    issuer_markers: tuple[str, ...]
    combined: bool
    parse: Callable[[str, str | None], StatementInfo]
    claims_filename: Callable[[str], bool] | None = None

    def __post_init__(self) -> None:
        """Reject a combined format that can't recognize its own files."""
        if self.combined and self.claims_filename is None:
            raise ValueError(
                f"Combined statement format {self.id!r} needs claims_filename."
            )

    def detection_score(self, lowered_text: str) -> int:
        """Count this issuer's markers in already-lower-cased statement text."""
        return sum(lowered_text.count(marker) for marker in self.issuer_markers)


def money(raw: str) -> float:
    """Parse a statement amount like ``"1,234.56"`` into dollars."""
    return float(raw.replace(",", ""))
