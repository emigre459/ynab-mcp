"""Ally combined statements (several accounts in one PDF)."""

from __future__ import annotations

import re
from datetime import datetime

from ynab_mcp.statement_formats.base import (
    StatementFormat,
    StatementInfo,
    StatementParseError,
    money,
)


def _parse(text: str, account_tail: str | None) -> StatementInfo:
    # Each account's detail block carries its own tail + dated begin/end balances.
    block = re.compile(
        r"Account Number:\s*x*(\d{4}).*?"
        r"Beginning Balance, as of (\d{2}/\d{2}/\d{4})\s*\$?([\d,]+\.\d\d).*?"
        r"Ending Balance, as of (\d{2}/\d{2}/\d{4})\s*\$?([\d,]+\.\d\d)",
        re.DOTALL,
    )
    matches = list(block.finditer(text))
    if not matches:
        raise StatementParseError("Ally statement: no account-detail blocks found.")
    if account_tail is None:
        if len(matches) > 1:
            raise StatementParseError(
                "Ally combined statement has multiple accounts; "
                "account_tail is required."
            )
        m = matches[0]
    else:
        chosen = [m for m in matches if m.group(1) == account_tail]
        if not chosen:
            raise StatementParseError(
                f"Ally statement has no account ending in {account_tail}."
            )
        m = chosen[0]
    return StatementInfo(
        bank="ally",
        account_tail=m.group(1),
        period_start=datetime.strptime(m.group(2), "%m/%d/%Y").date(),
        period_end=datetime.strptime(m.group(4), "%m/%d/%Y").date(),
        beginning_balance=money(m.group(3)),
        ending_balance=money(m.group(5)),
    )


def _claims_filename(filename: str) -> bool:
    name = filename.lower()
    return "ally" in name or bool(re.match(r"[a-z]{3}_\d{1,2}_20\d{2}_statement", name))


FORMAT = StatementFormat(
    id="ally",
    display_name="Ally",
    issuer_markers=("ally bank",),
    combined=True,
    parse=_parse,
    claims_filename=_claims_filename,
)
