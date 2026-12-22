"""Scan text (and notebook cells) for personal data, without echoing values."""

import json

from pii_guard.checksums import find_checksum_spans
from pii_guard.findings import Finding, Layer, Span
from pii_guard.lists import Allowlist, Denylist

_NOTEBOOK_MIME_KEYS = ("text/plain", "text/markdown")


def _as_text(value: object) -> str:
    """Join a notebook multiline field (``str`` or list of ``str``)."""
    if isinstance(value, list):
        return "".join(str(part) for part in value)
    return value if isinstance(value, str) else ""


def notebook_segments(raw: str) -> list[tuple[int, str]]:
    """Split notebook JSON into ``(cell_index, text)`` segments.

    Each cell contributes its source plus every output's ``text`` (streams)
    and ``text/plain`` / ``text/markdown`` data. Binary data such as images
    is not scanned.

    Raises
    ------
        ValueError: If ``raw`` is not a notebook JSON document; the message
            never includes any of ``raw``.
    """
    try:
        doc = json.loads(raw)
    except ValueError:
        raise ValueError("invalid notebook JSON") from None
    cells = doc.get("cells") if isinstance(doc, dict) else None
    if not isinstance(cells, list):
        raise ValueError("invalid notebook JSON")
    segments: list[tuple[int, str]] = []
    for index, cell in enumerate(cells):
        if not isinstance(cell, dict):
            continue
        segments.append((index, _as_text(cell.get("source"))))
        for output in cell.get("outputs") or []:
            if not isinstance(output, dict):
                continue
            segments.append((index, _as_text(output.get("text"))))
            data = output.get("data")
            if isinstance(data, dict):
                for key in _NOTEBOOK_MIME_KEYS:
                    segments.append((index, _as_text(data.get(key))))
    return [(i, t) for i, t in segments if t]


def scan_text(
    path: str,
    text: str,
    *,
    denylist: Denylist | None,
    allowlist: Allowlist,
    cell: int | None = None,
) -> list[Finding]:
    """Scan ``text`` with the denylist and checksum layers.

    Spans whose text is allowlisted are dropped individually, so a safe value
    never hides a real one on the same line. Nothing is reported for an
    allowlisted ``path``.

    Returns
    -------
        Findings ordered by position; each carries a line number and length,
        never the matched text.
    """
    if allowlist.allows_path(path):
        return []
    spans: list[Span] = []
    if denylist is not None:
        spans.extend(denylist.find(text))
    spans.extend(find_checksum_spans(text))
    findings: list[Finding] = []
    for span in sorted(spans, key=lambda s: (s.start, s.end)):
        if allowlist.allows_value(text[span.start : span.end]):
            continue
        layer: Layer = "denylist" if span.rule == "denylist" else "checksum"
        findings.append(
            Finding(
                path=path,
                line=text.count("\n", 0, span.start) + 1,
                rule=span.rule,
                layer=layer,
                length=span.end - span.start,
                cell=cell,
            )
        )
    return findings
