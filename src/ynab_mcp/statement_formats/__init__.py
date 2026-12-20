"""Registry of supported bank statement formats.

To add a bank: write one module here exporting a ``FORMAT`` (a
:class:`StatementFormat`), add it to :data:`FORMATS`, and add a synthetic-text fixture
test. Nothing in
``ynab_mcp.reconcile`` needs to change.
"""

from __future__ import annotations

from ynab_mcp.statement_formats import ally, chase
from ynab_mcp.statement_formats.base import (
    StatementFormat,
    StatementInfo,
    StatementParseError,
)

FORMATS: tuple[StatementFormat, ...] = (chase.FORMAT, ally.FORMAT)
"""Every supported format, in display order."""


def _supported_ids() -> str:
    return ", ".join(f.id for f in FORMATS)


def get_format(format_id: str) -> StatementFormat:
    """Return the registered format with this id.

    Raises
    ------
    ValueError
        If no registered format has this id.
    """
    for fmt in FORMATS:
        if fmt.id == format_id:
            return fmt
    raise ValueError(
        f"Unknown statement format {format_id!r}. Supported: {_supported_ids()}."
    )


def detect_format(text: str) -> StatementFormat:
    """Identify which supported format produced this statement text.

    Each issuer names itself throughout its own statement (header and every page
    footer) but may mention another bank once, in a single transaction line (a transfer
    to or from an account there). So the format whose markers occur most often wins.
    Counting names, rather than testing for a domain substring, avoids that
    cross-mention trap.

    Raises
    ------
    StatementParseError
        If no format's markers appear, or two formats tie for the most.
    """
    lowered = text.lower()
    scores = sorted(
        ((fmt.detection_score(lowered), fmt) for fmt in FORMATS),
        key=lambda pair: pair[0],
        reverse=True,
    )
    best_score, best = scores[0]
    runner_up = scores[1][0] if len(scores) > 1 else 0
    if best_score == 0 or best_score == runner_up:
        raise StatementParseError(
            "Unrecognized statement format. " f"Supported formats: {_supported_ids()}."
        )
    return best


__all__ = [
    "FORMATS",
    "StatementFormat",
    "StatementInfo",
    "StatementParseError",
    "detect_format",
    "get_format",
]
