"""Pure, zero-I/O reconciliation logic for the ``refresh-accounts`` skill.

Statement parsing and drift computation live here (mirroring ``amazon_matching.py``'s
pure-and-fixture-testable design) so the skill's ``reconcile_report.py`` script can own
the PDF + YNAB I/O and call these functions. Nothing here touches the filesystem, the
network, or the ``ynab`` SDK.

The drift check is deliberately the **anchor-independent monthly-net-diff** method: it
compares the statement's own net change to YNAB's cleared net over the same period, and
the statement's ending balance to YNAB's cleared balance *as of the statement
close date*. It never uses ``current_cleared_balance - Σ(register)``, which is
contaminated by phantom / externally-generated composite-id entries.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from ynab_mcp import statement_formats
from ynab_mcp.statement_formats.base import (
    MONTHS as _MONTHS,
)
from ynab_mcp.statement_formats.base import (
    StatementInfo,
    StatementParseError,
)

__all__ = [
    "DriftResult",
    "StatementInfo",
    "StatementParseError",
    "account_drift_from_transactions",
    "compute_drift",
    "parse_statement_text",
    "resolve_statement_file",
]


@dataclass(frozen=True)
class DriftResult:
    """Drift between YNAB and a statement, via the monthly-net-diff method.

    Attributes
    ----------
    statement_net : float
        The statement's ``ending - beginning``.
    activity_drift : float
        ``ynab_net_over_period - statement_net`` — how far YNAB's recorded *activity*
        diverges from the bank's over the same period. Immune to balance-anchor
        contamination.
    balance_drift : float
        ``ynab_cleared_as_of_close - statement_ending`` — how far YNAB's cleared
        balance as of the statement close date sits above (+) or below (-) the
        statement.
    expected_adjustment : float
        The reconciliation adjustment the user should expect (``-balance_drift``): the
        amount to move YNAB by so its cleared balance matches the statement.
    """

    statement_net: float
    activity_drift: float
    balance_drift: float
    expected_adjustment: float


def parse_statement_text(text: str, account_tail: str | None = None) -> StatementInfo:
    """Parse extracted statement text into a :class:`StatementInfo`.

    The issuer is detected from the text (see
    :func:`ynab_mcp.statement_formats.detect_format`), then that format's parser runs.

    Parameters
    ----------
    text : str
        The statement's extracted text (e.g. via ``pypdf``).
    account_tail : str, optional
        Required for *combined* statements (several accounts in one PDF) to pick the
        right account; ignored for single-account statements.

    Raises
    ------
    StatementParseError
        If the format can't be detected, the requested account isn't found, a combined
        statement is ambiguous (multiple accounts, no ``account_tail``), or required
        fields are missing.
    """
    fmt = statement_formats.detect_format(text)
    return fmt.parse(text, account_tail)


def compute_drift(
    statement: StatementInfo,
    ynab_net_over_period: float,
    ynab_cleared_as_of_close: float,
) -> DriftResult:
    """Compute drift via the monthly-net-diff method.

    Parameters
    ----------
    statement : StatementInfo
        The parsed statement.
    ynab_net_over_period : float
        Sum of YNAB *cleared* transaction amounts dated within
        ``[period_start, period_end]``.
    ynab_cleared_as_of_close : float
        YNAB's cleared balance as of ``period_end`` (cleared entries dated on or
        before the close). NOT "now" — using the live balance is what import-lag
        poisons.
    """
    statement_net = statement.statement_net
    balance_drift = round(ynab_cleared_as_of_close - statement.ending_balance, 2)
    return DriftResult(
        statement_net=statement_net,
        activity_drift=round(ynab_net_over_period - statement_net, 2),
        balance_drift=balance_drift,
        expected_adjustment=round(-balance_drift, 2),
    )


def account_drift_from_transactions(
    statement: StatementInfo,
    cleared_transactions: list[tuple[date, float]],
    current_cleared_balance: float,
) -> DriftResult:
    """Compute an account's drift from cleared transactions + current cleared balance.

    Thin, pure adapter over :func:`compute_drift` so the ``reconcile_report.py``
    script only has to fetch ``(date, amount)`` pairs and the account's current
    cleared balance from YNAB.

    Parameters
    ----------
    statement : StatementInfo
        The parsed statement for this account.
    cleared_transactions : list of (datetime.date, float)
        Every *cleared* (or reconciled) transaction's date and dollar amount.
    current_cleared_balance : float
        The account's cleared balance right now.

    Notes
    -----
    ``activity_drift`` (the monthly-net-diff over the statement period) is the
    trustworthy signal — it only sums in-period transactions, so it flags real
    per-period divergence. ``balance_drift`` derives ``cleared_as_of_close`` by
    backing post-close cleared entries out of the current balance; that back-out is
    still balance-anchored, so pre-close phantom entries can bias it. Treat
    ``activity_drift`` as the red flag and let the YNAB app compute the authoritative
    adjustment when the user enters the statement balance.
    """
    ynab_net_over_period = round(
        sum(
            amt
            for d, amt in cleared_transactions
            if statement.period_start <= d <= statement.period_end
        ),
        2,
    )
    cleared_after_close = round(
        sum(amt for d, amt in cleared_transactions if d > statement.period_end), 2
    )
    ynab_cleared_as_of_close = round(current_cleared_balance - cleared_after_close, 2)
    return compute_drift(statement, ynab_net_over_period, ynab_cleared_as_of_close)


def _extract_date(filename: str) -> date | None:
    if m := re.search(r"(20\d{2})(\d{2})(\d{2})", filename):  # 20YYMMDD run
        y, mo, d = (int(g) for g in m.groups())
    elif m := re.search(r"(20\d{2})-(\d{2})-(\d{2})", filename):  # 20YY-MM-DD
        y, mo, d = (int(g) for g in m.groups())
    elif m := re.search(
        r"([A-Z][a-z]{2}) (\d{1,2}), (20\d{2})", filename
    ):  # Mon DD, YYYY
        y, mo, d = int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2))
    elif m := re.search(
        r"([a-z]{3})_(\d{1,2})_(20\d{2})", filename.lower()
    ):  # mon_dd_yyyy
        y, mo, d = int(m.group(3)), _MONTHS[m.group(1)], int(m.group(2))
    else:
        return None
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def resolve_statement_file(
    bank: str,
    account_tail: str,
    filenames: list[str],
    override: str | None = None,
) -> str | None:
    """Pick the newest statement file for an account from a candidate list.

    Single-account formats carry the account tail in the filename. A *combined* format
    emits one statement per period with no tail, so its files are recognized by name
    instead (its accounts are split apart later by :func:`parse_statement_text`).
    Tolerant of several filename date conventions.

    Parameters
    ----------
    bank : str
        The statement format's id (see ``ynab_mcp.statement_formats.FORMATS``).

    Returns
    -------
    str | None
        The newest matching filename, ``override`` if given, or ``None`` when nothing
        matches (→ the skill skips that account with reason "awaiting statement").

    Raises
    ------
    ValueError
        If ``bank`` is not a supported format id.
    """
    fmt = statement_formats.get_format(bank)
    if override is not None:
        return override
    combined_claims = [
        f.claims_filename
        for f in statement_formats.FORMATS
        if f.combined and f.claims_filename is not None
    ]

    # Match the tail only when it is NOT embedded in a longer digit run -- otherwise a
    # tail like "0131" would match the date in "20250131-statements-2222-.pdf" and pick
    # the wrong account's statement.
    tail_re = re.compile(rf"(?<!\d){re.escape(account_tail)}(?!\d)")

    def matches(fn: str) -> bool:
        if fmt.combined and fmt.claims_filename is not None:
            return fmt.claims_filename(fn)
        return bool(tail_re.search(fn)) and not any(
            claim(fn) for claim in combined_claims
        )

    dated = [
        (d, fn)
        for fn in filenames
        if matches(fn) and (d := _extract_date(fn)) is not None
    ]
    if not dated:
        return None
    return max(dated, key=lambda pair: pair[0])[1]
