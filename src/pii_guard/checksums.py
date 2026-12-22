"""Checksum layer: card numbers (Luhn) and ABA routing numbers.

These are detected here, not by gitleaks, because gitleaks runs with
``--redact`` and the wrapper therefore never sees raw values.
"""

import re

from pii_guard.findings import Span

_CARD_CANDIDATE = re.compile(r"(?<!\d)\d(?:[ -]?\d){12,}(?!\d)")
_ROUTING_CANDIDATE = re.compile(r"(?<!\d)\d{9}(?!\d)")
_ABA_WEIGHTS = (3, 7, 1)


def luhn_valid(digits: str) -> bool:
    """Return whether ``digits`` (ASCII digits only) passes the Luhn check."""
    if not digits or not (digits.isascii() and digits.isdigit()):
        return False
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def aba_valid(digits: str) -> bool:
    """Return whether ``digits`` is a valid 9-digit ABA routing number."""
    if len(digits) != 9 or not (digits.isascii() and digits.isdigit()):
        return False
    prefix = int(digits[:2])
    if not (
        0 <= prefix <= 12 or 21 <= prefix <= 32 or 61 <= prefix <= 72 or prefix == 80
    ):
        return False
    total = sum(int(c) * _ABA_WEIGHTS[i % 3] for i, c in enumerate(digits))
    return total % 10 == 0


def _card_spans_in(candidate: re.Match[str]) -> list[Span]:
    """Find Luhn-valid runs of whole digit groups inside a candidate.

    A candidate can swallow neighbouring digit tokens (an expiry, a CVV, a row
    number), so try every run of consecutive separator-delimited groups
    totalling 13-19 digits, preferring the longest, left to right and without
    overlap.
    """
    base = candidate.start()
    groups = [
        (base + g.start(), base + g.end())
        for g in re.finditer(r"\d+", candidate.group())
    ]
    found: list[Span] = []
    i = 0
    while i < len(groups):
        end_group = None
        digits = ""
        for j in range(i, len(groups)):
            digits += candidate.string[groups[j][0] : groups[j][1]]
            if len(digits) > 19:
                break
            if len(digits) >= 13 and luhn_valid(digits):
                end_group = j
        if end_group is None:
            i += 1
        else:
            found.append(Span(groups[i][0], groups[end_group][1], "card-luhn"))
            i = end_group + 1
    return found


def find_checksum_spans(text: str) -> list[Span]:
    """Return spans of Luhn-valid card numbers and ABA-valid routing numbers.

    Card numbers are 13-19 digits, optionally separated by single spaces or
    dashes. Routing numbers are exactly nine contiguous digits.
    """
    spans: list[Span] = []
    for m in _CARD_CANDIDATE.finditer(text):
        spans.extend(_card_spans_in(m))
    for m in _ROUTING_CANDIDATE.finditer(text):
        if aba_valid(m.group()):
            spans.append(Span(m.start(), m.end(), "aba-routing"))
    return sorted(spans, key=lambda s: (s.start, s.end))
