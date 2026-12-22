"""Finding and span value types.

Neither type stores matched text, only offsets and lengths, so a finding can
never leak the value it describes.
"""

from dataclasses import dataclass
from typing import Literal

Layer = Literal["denylist", "checksum", "gitleaks", "presidio"]


@dataclass(frozen=True)
class Finding:
    """One detected piece of personal data, described without its value."""

    path: str
    line: int
    rule: str
    layer: Layer
    length: int
    cell: int | None = None


@dataclass(frozen=True)
class Span:
    """A half-open ``[start, end)`` range of offsets into the scanned text."""

    start: int
    end: int
    rule: str


def format_finding(f: Finding) -> str:
    """Render a finding for humans; never includes the matched value.

    Args:
        f: The finding to render.

    Returns
    -------
        A line such as ``tests/x.py:12 [checksum/card-luhn] (16 chars)``, or
        ``nb.ipynb:cell 3:line 2 [...] (...)`` for a notebook cell.
    """
    if f.cell is None:
        where = f"{f.path}:{f.line}"
    else:
        where = f"{f.path}:cell {f.cell}:line {f.line}"
    return f"{where} [{f.layer}/{f.rule}] ({f.length} chars)"
