"""Allowlist and denylist handling.

The denylist holds the user's real identifiers (names, account numbers). Its
contents must never reach output, so errors here name the file only.
"""

import hashlib
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from pii_guard.findings import Span

_WS = re.compile(r"\s+")
_INLINE_COMMENT = re.compile(r"\s+#.*$")
_PATH_PREFIX = "path:"


class ListError(Exception):
    """A list file could not be read; the message names the path only."""


def _normalize(text: str) -> str:
    """Casefold and collapse whitespace runs to a single space."""
    return _WS.sub(" ", text.casefold()).strip()


def _normalize_with_map(text: str) -> tuple[str, list[int], list[int]]:
    """Normalize ``text`` while recording original offsets per output char.

    Returns
    -------
        The normalized text plus, for each normalized character, the start and
        end offsets of the original characters it came from.
    """
    out: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    i = 0
    n = len(text)
    while i < n:
        if text[i].isspace():
            j = i
            while j < n and text[j].isspace():
                j += 1
            out.append(" ")
            starts.append(i)
            ends.append(j)
            i = j
            continue
        for ch in text[i].casefold():
            out.append(ch)
            starts.append(i)
            ends.append(i + 1)
        i += 1
    return "".join(out), starts, ends


@dataclass(frozen=True)
class Allowlist:
    """Known-safe values and paths (``.pii-allowlist``)."""

    literals: tuple[str, ...] = ()
    path_globs: tuple[str, ...] = ()

    def allows_value(self, value: str) -> bool:
        """Return whether ``value`` equals an allowlisted literal."""
        wanted = _normalize(value)
        return any(_normalize(lit) == wanted for lit in self.literals)

    def allows_path(self, path: str) -> bool:
        """Return whether ``path`` matches an allowlisted path glob."""
        return any(fnmatchcase(path, glob) for glob in self.path_globs)


def parse_allowlist(text: str) -> Allowlist:
    """Parse allowlist text: one literal or ``path:GLOB`` per line."""
    literals: list[str] = []
    globs: list[str] = []
    for raw in text.splitlines():
        line = _INLINE_COMMENT.sub("", raw).strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(_PATH_PREFIX):
            globs.append(line[len(_PATH_PREFIX) :].strip())
        else:
            literals.append(line)
    return Allowlist(literals=tuple(literals), path_globs=tuple(globs))


def load_allowlist(path: Path) -> Allowlist:
    """Load an allowlist file; a missing file yields an empty allowlist.

    Raises
    ------
        ListError: If the file exists but cannot be read.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return Allowlist()
    except (OSError, UnicodeDecodeError):
        raise ListError(f"cannot read allowlist file: {path}") from None
    return parse_allowlist(text)


def _is_digit_entry(entry: str) -> bool:
    stripped = re.sub(r"[\s-]", "", entry)
    return stripped.isascii() and stripped.isdigit()


def _compile(entry: str) -> re.Pattern[str]:
    """Compile a normalized entry into a search pattern."""
    if _is_digit_entry(entry):
        digits = re.sub(r"[\s-]", "", entry)
        body = r"[ \t-]?".join(re.escape(d) for d in digits)
        return re.compile(rf"(?<!\d){body}(?!\d)")
    return re.compile(rf"(?<!\w){re.escape(entry)}(?!\w)")


class Denylist:
    """The user's real identifiers, matched without regard to case or spacing."""

    def __init__(self, entries: frozenset[str]) -> None:
        """Build from already-normalized, de-duplicated entries."""
        self._entries = tuple(sorted(entries))
        self._text_patterns = [
            _compile(e) for e in self._entries if not _is_digit_entry(e)
        ]
        self._digit_patterns = [
            _compile(e) for e in self._entries if _is_digit_entry(e)
        ]

    def __len__(self) -> int:
        """Return the number of distinct entries."""
        return len(self._entries)

    def find(self, text: str) -> list[Span]:
        """Return spans (original offsets) of every denylisted entry in ``text``."""
        spans: list[Span] = []
        for pattern in self._digit_patterns:
            spans.extend(
                Span(m.start(), m.end(), "denylist") for m in pattern.finditer(text)
            )
        if self._text_patterns:
            norm, starts, ends = _normalize_with_map(text)
            for pattern in self._text_patterns:
                for m in pattern.finditer(norm):
                    spans.append(Span(starts[m.start()], ends[m.end() - 1], "denylist"))
        return sorted(spans, key=lambda s: (s.start, s.end))

    def fingerprint(self) -> str:
        """SHA-256 hex of the sorted, de-duplicated normalized entries."""
        return hashlib.sha256("\n".join(self._entries).encode("utf-8")).hexdigest()


def parse_denylist(text: str) -> Denylist:
    """Parse denylist text: one entry per line, ``#`` lines and blanks ignored."""
    entries: set[str] = set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entries.add(_normalize(line))
    return Denylist(frozenset(entries))


def load_denylist(path: Path) -> Denylist:
    """Load a denylist file.

    Raises
    ------
        ListError: If the file cannot be read; the message names the path only.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise ListError(f"cannot read denylist file: {path}") from None
    return parse_denylist(text)
