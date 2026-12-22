"""Scan targets: what to scan (staged, a diff range, the tree, a text file).

Each target holds a file's whole text plus the line numbers that count. Files
that are not UTF-8 text (a NUL byte or a decode failure) are returned as
skipped paths rather than targets.
"""

import codecs
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_GITLINK_MODE = "160000"


@dataclass(frozen=True)
class ScanTarget:
    """One text to scan.

    Attributes
    ----------
        path: Repo-relative path (or a label such as ``body``).
        text: The whole text, LF line endings for text targets.
        added_lines: 1-based line numbers to report on; ``None`` reports all.
    """

    path: str
    text: str
    added_lines: frozenset[int] | None


def _git(repo: Path, *args: str) -> bytes:
    """Run a git command in ``repo`` and return its raw stdout.

    Raises
    ------
        subprocess.CalledProcessError: If git exits non-zero.
    """
    return subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    ).stdout


def _decode_text(data: bytes) -> str | None:
    """Return ``data`` as text, or ``None`` if it is binary or not UTF-8."""
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _unquote(path: str) -> str:
    """Undo git's C-style quoting of a diff header path."""
    if len(path) >= 2 and path[0] == path[-1] == '"':
        raw = codecs.escape_decode(path[1:-1].encode("utf-8"))[0]
        return bytes(raw).decode("utf-8", errors="surrogateescape")
    return path


def parse_added_lines(diff: str) -> dict[str, frozenset[int]]:
    """Map each new-side path in a ``-U0 --no-prefix`` diff to its added lines.

    A hunk header ``@@ -a,b +c,d @@`` adds lines ``c..c+d-1``; ``d`` defaults
    to 1 and ``d == 0`` adds nothing. ``+++`` is read only in a file header
    (between ``diff --git`` and the first hunk), so an added line whose text
    starts with ``++`` is never taken for a path.
    """
    added: dict[str, set[int]] = {}
    current: str | None = None
    in_header = False
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            in_header, current = True, None
            continue
        if in_header and line.startswith("+++ "):
            name = _unquote(line[4:].rstrip("\t"))
            current = None if name == "/dev/null" else name
            if current is not None:
                added.setdefault(current, set())
            continue
        match = _HUNK.match(line)
        if match:
            in_header = False
        if match and current is not None:
            start = int(match.group(1))
            count = int(match.group(2)) if match.group(2) is not None else 1
            added[current].update(range(start, start + count))
    return {path: frozenset(lines) for path, lines in added.items()}


def _changed_paths(repo: Path, diff_args: list[str]) -> list[str]:
    """New-side paths of added/modified/renamed/type-changed files, no gitlinks."""
    raw = _git(repo, "diff", *diff_args, "--raw", "-z", "-M", "--diff-filter=AMRT")
    fields = raw.decode("utf-8", errors="surrogateescape").split("\0")
    paths: list[str] = []
    i = 0
    while i < len(fields) and fields[i]:
        meta = fields[i].lstrip(":").split()
        new_mode, status = meta[1], meta[4]
        is_rename = status.startswith(("R", "C"))
        path = fields[i + 2] if is_rename else fields[i + 1]
        i += 3 if is_rename else 2
        if new_mode != _GITLINK_MODE:
            paths.append(path)
    return paths


def _diff_targets(
    repo: Path, diff_args: list[str], rev_prefix: str
) -> tuple[list[ScanTarget], list[str]]:
    """Build targets for the files a diff adds, modifies or renames."""
    diff = _git(
        repo,
        "diff",
        *diff_args,
        "-U0",
        "-M",
        "--text",
        "--diff-filter=AMRT",
        "--no-prefix",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
    ).decode("utf-8", errors="surrogateescape")
    added = parse_added_lines(diff)
    targets: list[ScanTarget] = []
    skipped: list[str] = []
    for path in _changed_paths(repo, diff_args):
        text = _decode_text(_git(repo, "show", f"{rev_prefix}:{path}"))
        if text is None:
            skipped.append(path)
        else:
            targets.append(ScanTarget(path, text, added.get(path, frozenset())))
    return targets, skipped


def staged_targets(repo: Path) -> tuple[list[ScanTarget], list[str]]:
    """Return targets for staged changes and the skipped (binary) paths.

    Content comes from the index; only added lines are reported. The ``-U0``
    diff runs with ``--text`` so a file marked ``-diff``/``binary`` in
    gitattributes still yields hunks; the NUL/UTF-8 check alone decides
    binary. Deleted files are not targets; renamed files are scanned under
    their new path.
    """
    return _diff_targets(repo, ["--cached"], "")


class RevisionError(Exception):
    """A ``--diff`` revision is not a commit; the message names it only."""


def _verify_commit(repo: Path, rev: str) -> None:
    """Raise ``RevisionError`` unless ``rev`` names a commit (never an option)."""
    if not rev or rev.startswith("-"):
        raise RevisionError(f"not a commit: {rev!r}")
    try:
        _git(
            repo,
            "rev-parse",
            "--verify",
            "--quiet",
            "--end-of-options",
            rev + "^{commit}",
        )
    except subprocess.CalledProcessError:
        raise RevisionError(f"not a commit: {rev!r}") from None


def diff_targets(
    repo: Path, base: str, head: str
) -> tuple[list[ScanTarget], list[str]]:
    """Return targets for ``base...head`` and the skipped (binary) paths.

    Content comes from ``head``; only lines added in the range are reported.

    Raises
    ------
        RevisionError: If ``base`` or ``head`` is not a commit or looks like
            an option (so it can never be parsed as a git flag).
    """
    _verify_commit(repo, base)
    _verify_commit(repo, head)
    return _diff_targets(repo, [f"{base}...{head}"], head)


def all_targets(repo: Path) -> tuple[list[ScanTarget], list[str]]:
    """Return a target per tracked file (working-tree content, every line).

    Tracked paths missing from the working tree, symlinks (which may point
    outside the repo) and non-regular files (submodules) are left out.
    """
    listing = _git(repo, "ls-files", "-z").decode("utf-8", errors="surrogateescape")
    targets: list[ScanTarget] = []
    skipped: list[str] = []
    for path in filter(None, listing.split("\0")):
        file = repo / path
        if file.is_symlink() or not file.is_file():
            continue
        text = _decode_text(file.read_bytes())
        if text is None:
            skipped.append(path)
        else:
            targets.append(ScanTarget(path, text, None))
    return targets, skipped


def text_target(file: Path, *, label: str = "text") -> ScanTarget:
    """Return a target for a standalone text file (an issue body, say).

    CRLF line endings become LF so line numbers match what a reader sees.

    Raises
    ------
        OSError: If the file cannot be read.
        UnicodeDecodeError: If the file is not UTF-8.
    """
    text = file.read_bytes().decode("utf-8").replace("\r\n", "\n")
    return ScanTarget(label, text, None)
