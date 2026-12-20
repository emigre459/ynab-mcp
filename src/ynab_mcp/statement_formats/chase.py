"""Chase single-account statements."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime

from ynab_mcp.statement_formats.base import (
    StatementFormat,
    StatementInfo,
    StatementParseError,
    money,
)


def _parse(text: str, account_tail: str | None = None) -> StatementInfo:
    # Single-account statement: the tail comes from the statement itself, so the
    # caller's account_tail is not needed.
    del account_tail
    period = re.search(
        r"([A-Z][a-z]+ \d{1,2}, \d{4})\s+through\s+([A-Z][a-z]+ \d{1,2}, \d{4})", text
    )
    # The PDF text often leaves the "Account Number:" label empty and prints the
    # number as a standalone ~15-digit line that recurs on every page, while a
    # transaction reference number appears once -- so the most frequent 12-17 digit run
    # is the account number. (Anchoring off the label is fragile: its trailing
    # whitespace spans the newline into the next line's transaction ref.)
    runs = re.findall(r"\b(\d{12,17})\b", text)
    account_number = Counter(runs).most_common(1)[0][0] if runs else None
    beg = re.search(r"Beginning Balance\s*\$?([\d,]+\.\d\d)", text)
    end = re.search(r"Ending Balance\s*\$?([\d,]+\.\d\d)", text)
    if not (period and account_number and beg and end):
        raise StatementParseError(
            "Chase statement missing period, account, or balances."
        )
    return StatementInfo(
        bank="chase",
        account_tail=account_number[-4:],
        period_start=datetime.strptime(period.group(1), "%B %d, %Y").date(),
        period_end=datetime.strptime(period.group(2), "%B %d, %Y").date(),
        beginning_balance=money(beg.group(1)),
        ending_balance=money(end.group(1)),
    )


FORMAT = StatementFormat(
    id="chase",
    display_name="Chase",
    issuer_markers=("jpmorgan chase",),
    combined=False,
    parse=_parse,
)
