"""Report issue/PR text-scan findings on GitHub via ``gh``.

On findings it adds the ``possible-pii`` label and posts (or updates) one
comment per scanned source that @-mentions the maintainer. On a later clean
scan it marks that comment resolved and drops the label once no other source
is still open. It never edits the user's text, and a comment carries only a
finding's source, line, layer, rule and length, never a matched value.
"""

import json
import re
import subprocess
from collections.abc import Callable
from typing import Any

MARKER = "<!-- pii-guard -->"
LABEL = "possible-pii"

_LABEL_COLOR = "d93f0b"
_LABEL_DESCRIPTION = "pii-guard flagged possible personal financial data"
_RESOLVED = "<!-- pii-guard:resolved -->"
_SOURCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_KIND_NOUN = {"issue": "issue", "pr": "pull request"}

_STDERR_LIMIT = 500

Runner = Callable[..., Any]


class GhError(RuntimeError):
    """A ``gh`` call failed; the message carries argv, exit code and stderr.

    Neither can hold a matched value: comment bodies go on stdin, never argv,
    and they hold no values to begin with.
    """


def _gh(runner: Runner, argv: list[str], *, stdin: str | None = None) -> str:
    """Run one ``gh`` command and return its stdout.

    Raises
    ------
        GhError: If the command exits non-zero (stderr kept, max 500 chars).
    """
    try:
        result = runner(argv, input=stdin, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        stderr = str(exc.stderr or "").strip()[:_STDERR_LIMIT]
        detail = f": {stderr}" if stderr else ""
        raise GhError(
            f"{' '.join(argv)} failed (exit {exc.returncode}){detail}"
        ) from None
    return str(result.stdout or "")


def _source_marker(source: str) -> str:
    """Return the hidden line tying a report comment to one scanned source.

    Raises
    ------
        ValueError: If ``source`` could break out of the HTML comment.
    """
    if not _SOURCE_RE.fullmatch(source):
        raise ValueError(f"invalid source label: {source!r}")
    return f"<!-- pii-guard:source={source} -->"


def _bullet(finding: dict[str, Any]) -> str:
    """Render one finding from its location and rule fields only."""
    where = f"`{finding['path']}`"
    if finding.get("cell") is not None:
        where += f" / cell {int(finding['cell'])}"
    return (
        f"- {where} / line {int(finding['line'])}: "
        f"{finding['layer']}/{finding['rule']} ({int(finding['length'])} chars)"
    )


def render_comment(
    findings: list[dict[str, Any]],
    *,
    maintainer: str,
    source: str,
    kind: str = "issue",
) -> str:
    """Render the report comment for a source with findings.

    Args:
        findings: ``scan --format json`` findings (``path`` is ``title`` or
            ``body``); any other keys are ignored, so no value is echoed.
        maintainer: GitHub login to @-mention.
        source: Which text was scanned (``body``, ``comment-123``, ...).
        kind: ``issue`` or ``pr``, for wording only.

    Returns
    -------
        Markdown starting with :data:`MARKER`.

    Raises
    ------
        ValueError: If ``source`` is not a plain label.
    """
    noun = _KIND_NOUN.get(kind, "issue")
    where = "the title or body" if source == "body" else f"`{source}`"
    lines = [
        MARKER,
        _source_marker(source),
        f"@{maintainer} pii-guard found possible personal financial data in "
        f"{where} of this {noun}:",
        "",
        *(_bullet(f) for f in findings),
        "",
        "Please edit the text to remove it. This check re-runs on every edit and "
        "updates this comment once the text is clean. pii-guard never edits your "
        "text and never shows the matched value; only its length is listed.",
        "",
        "GitHub keeps earlier versions in the edit history; the maintainer can "
        "delete the flagged revision there.",
    ]
    return "\n".join(lines)


def render_resolved(source: str) -> str:
    """Render the comment that replaces a report once its source is clean.

    Raises
    ------
        ValueError: If ``source`` is not a plain label.
    """
    return "\n".join(
        [
            MARKER,
            _source_marker(source),
            _RESOLVED,
            f"Resolved: pii-guard no longer finds personal data in `{source}`.",
        ]
    )


def _list(repo: str, number: int, what: str, runner: Runner) -> list[dict[str, Any]]:
    """Read every page of an issue's comments or labels, one JSON per line."""
    out = _gh(
        runner,
        ["gh", "api", f"repos/{repo}/issues/{number}/{what}", "--paginate"]
        + ["--jq", ".[]"],
    )
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def _ours(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep bot comments that start with the marker (not a human quoting it)."""
    return [
        c
        for c in comments
        if (c.get("user") or {}).get("type") == "Bot"
        and str(c.get("body") or "").startswith(MARKER)
    ]


def _write_comment(
    repo: str, endpoint: str, method: str, body: str, runner: Runner
) -> None:
    """POST or PATCH a comment body, sent on stdin rather than argv."""
    _gh(
        runner,
        ["gh", "api", "--method", method, f"repos/{repo}/{endpoint}"]
        + ["-F", "body=@-"],
        stdin=body,
    )


def upsert_report(
    repo: str,
    number: int,
    findings: list[dict[str, Any]],
    *,
    maintainer: str,
    source: str,
    kind: str = "issue",
    runner: Runner = subprocess.run,
) -> None:
    """Create, update or resolve this source's report on an issue or PR.

    Comments and labels go through the issues REST API, which serves PRs too.
    It never edits the issue/PR itself: the only PATCH is to a comment.

    Args:
        repo: ``OWNER/NAME``.
        number: Issue or PR number.
        findings: ``scan --format json`` findings; empty means clean.
        maintainer: GitHub login to @-mention.
        source: Which text was scanned; one report comment per source.
        kind: ``issue`` or ``pr``, for wording only.
        runner: ``subprocess.run`` stand-in, injected by tests.

    Raises
    ------
        ValueError: If ``source`` is not a plain label.
        GhError: If a ``gh`` call fails.
    """
    tag = _source_marker(source)
    ours = _ours(_list(repo, number, "comments", runner))
    mine = next((c for c in ours if tag in str(c["body"])), None)
    if findings:
        # Render first: malformed findings fail before any write to GitHub.
        body = render_comment(findings, maintainer=maintainer, source=source, kind=kind)
        _gh(
            runner,
            ["gh", "label", "create", LABEL, "--force"]
            + ["--color", _LABEL_COLOR, "--description", _LABEL_DESCRIPTION]
            + ["--repo", repo],
        )
        _gh(
            runner,
            ["gh", "api", "--method", "POST", f"repos/{repo}/issues/{number}/labels"]
            + ["-f", f"labels[]={LABEL}"],
        )
        if mine is None:
            _write_comment(repo, f"issues/{number}/comments", "POST", body, runner)
        else:
            _write_comment(repo, f"issues/comments/{mine['id']}", "PATCH", body, runner)
        return
    if mine is None or _RESOLVED in str(mine["body"]):
        return
    _write_comment(
        repo, f"issues/comments/{mine['id']}", "PATCH", render_resolved(source), runner
    )
    still_open = [c for c in ours if c is not mine and _RESOLVED not in str(c["body"])]
    labels = {str(lbl.get("name")) for lbl in _list(repo, number, "labels", runner)}
    if still_open or LABEL not in labels:
        return
    _gh(
        runner,
        ["gh", "api", "--method", "DELETE"]
        + [f"repos/{repo}/issues/{number}/labels/{LABEL}"],
    )
