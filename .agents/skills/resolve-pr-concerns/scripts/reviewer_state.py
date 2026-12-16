#!/usr/bin/env python3
"""Authoritative state of the configured PR reviewer for a PR's current head SHA.

The active reviewer is declared in ``.github/pr-reviewer.json``: its check name,
trigger comment, bot logins, summary marker, and verdict patterns all live there,
so this script names no vendor. Vendor quirks that don't fit a config field live
in the resolve-pr-concerns skill's ``references/reviewers/<key>.md``.

A reviewer's verdict lives in its *review*, which is decoupled from its status
check: the check can read skipping/neutral/pending while a complete review with
findings already exists. Findings never appear in issue-comments, so reading
those always looks empty.

Also returns ``merge_state_status``, despite the module's name, so one call hands an
agent everything it needs to decide its next step (a ``BEHIND`` base is one of them).
``UNKNOWN`` means "not computed yet, or already merged" -- never "not BEHIND".
``base_ref`` is the PR's base branch, whose rules decide whether review threads must
resolve. ``unindexed_threads`` counts the reviewer's review comments that GraphQL's
thread index doesn't list yet: REST has them as soon as the review is submitted, the
index seconds later, so ``open_findings`` can't count them until it catches up.

Also returns ``final_review_outcome``: the reviewer's one final full review, requested
with the adapter's ``final_review_comment`` once incremental reviews are clean. It is
judged from the reviewer's reply to that command (``command_reply_marker``), which the
reviewer edits in place when the review ends -- never from its status check.
When no reply decides, the adapter's ``completion_signals`` do: GitHub's own records
of the review rather than its wording. A ``review`` signal is a submitted reviewer
review with text; a ``check`` signal is the reviewer's check run on a PR commit
(``success`` finished, ``failure`` failed, ``skipped`` or a title matching
``not_reviewed_pattern`` not reviewed). They are on by default, so a reviewer that
posts no "finished" reply still finishes; ``[]`` turns the completion signals off,
and the thread-count verdict below with them (the pre-#156 behavior). A
request's signal window runs to the next request of either kind. A skipped check
whose title (a status's description) matches the optional ``auto_skip_pattern``
skipped an automatic review (a PR opening or push with automatic reviews off), so
no window counts it. When the earliest check in a window ended failed, not
reviewed or neutral, only reviews submitted before that check completed can finish
the request. A review submitted while a check that
started before the window was still running on its commit belongs to that earlier
run, not this request. When another command's request is still unanswered just
before this one, or another command's reply is in the window, signals don't decide
and the request stays pending (``final_review_ambiguous`` /
``incremental_review_ambiguous``); re-posting the same command breaks the tie.

Also returns ``rate_limit``: whether the reviewer refused the newest review request
(trigger or final-review comment) for its rate limit, and when to retry. Such a
request never ran: it is waited out and re-posted unchanged, never escalated.

Also returns ``local_review``: for a reviewer whose adapter declares ``local_review``
(a command-line review of the committed changes, run on the developer's machine
against an allowance separate from the PR quota), the fix rounds run locally through
``local_review.py`` and are budgeted here from the records it leaves on the PR
(``review_rounds`` in the config). Such a reviewer never needs a PR trigger: the PR's
one review request is the final full review. Each human ``CHANGES_REQUESTED`` review
submitted after that request adds ``local_rounds_per_change_request`` rounds to the
after-final cap (``after_final.from_change_requests`` counts them).

Also returns ``incremental_review_outcome``: the reviewer's answer to the newest
trigger comment (``finished``, ``no_changes``, ``failed``, ``not_completed``,
``pending``, or ``not_requested`` / ``not_tracked``), read from its command replies.
``incremental_review_on_head`` says whether that request covered the current head
(it was posted once the head reached the PR, by ``head_committed_at`` and
``head_first_status_at``; before the head has any commit status, timing can't place
it, and only a verdict review of the head posted after the request does), and
``review_running`` that it is still running on this head, so ``needs_trigger`` stays
false instead of stacking a second request.
Its signals count only reviews and checks on the current head commit.

Also returns ``round_budget``: the PR's incremental review rounds (exact trigger
comments) counted before and after its first final full review, against the caps in
``review_rounds`` (or ``--max-rounds-before-final`` / ``--max-rounds-after-final``
for one run). A request that failed, was refused for the rate limit, or (when a
verdict carried) was answered "no files to review" spends no round. A reviewer with
a local review gets no PR incremental rounds.

Also returns ``verdict_carried_from`` / ``verdict_carry_reason``: a head with no
verdict of its own inherits the newest reviewed commit's verdict when the reviewer
replied "no files to review" to a request that covered it (``no_changes``), or when
the head's own diff is the same patch that commit was reviewed on (``same_patch``)
-- a rebase or a merge from the base that changed nothing in the PR's own diff.

Also returns ``check_signal``: whether the reviewer's check runs could be read
(``off`` when the adapter has no check signal, ``available``, or ``unavailable`` with
the ``error`` and a ``remedy``). One GraphQL query with small page sizes reads them,
to stay cheap on a workflow token's rate budget. Without ``checks: read`` the check
signal is dropped (never a failure) and the review signal and replies still decide.

When no summary pattern matches the head's review, ``verdict`` still reads a head
reviewed through the signals from GitHub data: ``findings`` with the count of open
reviewer threads plus unthreaded findings, or ``pass`` when there are none.
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import re
import subprocess  # nosec B404 -- fixed gh argv, no shell
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, NamedTuple
from urllib.parse import quote

# scripts/ -> resolve-pr-concerns/ -> skills/ -> .agents/ -> repo root
DEFAULT_CONFIG_PATH = (
    Path(__file__).resolve().parents[4] / ".github" / "pr-reviewer.json"
)
# The fallback repo root for a relative ``notes`` path, when the config doesn't sit
# at ``<repo>/.github/pr-reviewer.json`` (e.g. ``--config /tmp/x.json``).
_REPO_ROOT = DEFAULT_CONFIG_PATH.parents[1]


class NoActiveReviewer(Exception):
    """The config sets ``"active": null``: the repo has no PR reviewer.

    Deliberately not a ``ValueError``: callers report a bad config as a usage error,
    while no reviewer is a supported setup (resolve-pr-concerns, "The configured
    reviewer").
    """


_REQUIRED_STRINGS = (
    "display_name",
    "check_name",
    "trigger_comment",
    "clean_pattern",
    "findings_pattern",
)
# Present-but-nullable: an absent key is a typo, not a deliberate null.
_NULLABLE_STRINGS = ("summary_marker",)
# The final full review: all set, or all null for a reviewer agents can't ask for one.
_FINAL_REVIEW_FIELDS = (
    "final_review_comment",
    "command_reply_marker",
    "final_review_done_pattern",
    "final_review_failed_pattern",
    "final_review_partial_pattern",
)
# The reviewer's replies to the trigger comment: all set, or all null for a reviewer
# that doesn't reply to it (then no incremental outcome is tracked).
_INCREMENTAL_REVIEW_FIELDS = (
    "incremental_review_done_pattern",
    "incremental_review_no_changes_pattern",
    "incremental_review_failed_pattern",
    "incremental_review_partial_pattern",
)


class PreflightSpec(NamedTuple):
    """A local, read-only command that reports the local review's remaining capacity.

    ``review_preflight.py`` runs it before every local review round, so a round never
    starts while the local allowance is spent. It reads the local pool only, never
    the PR quota. The paths are dotted keys into the command's JSON. When the command
    can't be read, ``auth_command`` tells a logged-out CLI from a broken one, and
    ``remedies`` holds what to tell the user for each cause. ``min_remaining``
    (optional) is the fewest reviews a round needs: below it the preflight reports
    the allowance exhausted even though its state is available, because a deep round
    can cost more than one review.
    """

    command: tuple[str, ...]
    state_path: str
    available_states: frozenset[str]
    remaining_path: str
    full_capacity_ms_path: str
    max_recheck_seconds: int
    auth_command: tuple[str, ...]
    authenticated_path: str
    remedies: dict[str, str]
    #: Fewest reviews that must remain for a round to start; one means any review
    #: left will do.
    min_remaining: int = 1


_PREFLIGHT_PATHS = (
    "state_path",
    "remaining_path",
    "full_capacity_ms_path",
    "authenticated_path",
)
_PREFLIGHT_REQUIRED_KEYS = frozenset(
    {
        "command",
        "auth_command",
        "available_states",
        "max_recheck_seconds",
        "remedies",
        *_PREFLIGHT_PATHS,
    }
)
#: Optional ``local_preflight`` keys: absent means the documented default.
_PREFLIGHT_OPTIONAL_KEYS = frozenset({"min_remaining"})
_PREFLIGHT_KEYS = _PREFLIGHT_REQUIRED_KEYS | _PREFLIGHT_OPTIONAL_KEYS
#: Why a preflight couldn't be read; each needs its own remedy text.
PREFLIGHT_FAILURES = ("not_installed", "not_authenticated", "failed")


def _argv(value: Any) -> bool:
    """Return whether ``value`` is a non-empty list of non-empty string arguments."""
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(arg, str) and arg for arg in value)
    )


def _notes_root(config_path: Path) -> Path:
    """Return the repo a relative ``notes`` path belongs to.

    The config's own repo when it sits at ``<repo>/.github/pr-reviewer.json``;
    otherwise the repo the script was installed in.
    """
    resolved = config_path.resolve()
    if resolved.parent.name == ".github":
        return resolved.parents[1]
    return _REPO_ROOT.resolve()


def _load_notes(path: Path, key: str, value: Any) -> str | None:
    """Validate one adapter's ``notes`` as written (``_load_repo_path``)."""
    return _load_repo_path(path, key, "notes", value, "a notes file")


def _load_repo_path(
    path: Path, key: str, field: str, value: Any, what: str
) -> str | None:
    """Validate a file field as written: null, or a literal repo-relative path.

    No ``~``, environment variables, absolute path, ``..`` or stray whitespace. Every
    loader applies this; whether the file exists is ``_check_repo_file``'s job.

    Parameters
    ----------
    path : Path
        The config file, for the message.
    key : str
        The reviewer key.
    field : str
        The field the value is for (``notes``, ``fallback_prompt``).
    value : Any
        The value as written.
    what : str
        What the file is, for the message.

    Returns
    -------
    str or None
        The value, or ``None`` for null.

    Raises
    ------
    ValueError
        If the value is not null or a literal repo-relative path.
    """
    if value is None:
        return None
    problem = None
    if not isinstance(value, str) or not value:
        problem = "must be null or a non-empty path"
    elif (
        value != value.strip()
        or value.startswith("~")
        or any(char in value for char in "$%")
        or PurePosixPath(value).is_absolute()
        or PureWindowsPath(value).drive
        or PureWindowsPath(value).root
        or ".." in PurePosixPath(value).parts
        or ".." in PureWindowsPath(value).parts
    ):
        problem = (
            "must be a literal repo-relative path (no absolute path, ~, $, %, "
            "'..' or stray spaces)"
        )
    if problem:
        raise ValueError(
            f"{path}: reviewers.{key}.{field} {problem}. Point it at {what} "
            "inside the repo, or set it to null."
        )
    return value


def _check_notes_file(path: Path, key: str, notes: str) -> str:
    """Resolve ``notes`` to a file inside the repo (``_check_repo_file``)."""
    return str(_check_repo_file(path, key, "notes", notes, "a notes file"))


def _check_repo_file(path: Path, key: str, field: str, value: str, what: str) -> Path:
    """Resolve a file field (symlinks included) and require a file inside the repo.

    Only the agent-facing paths call this: the agent opens the returned absolute
    path. The merge gate never reads these files, so a renamed one mustn't block PRs.

    Parameters
    ----------
    path : Path
        The config file: its ``.github`` parent is the repo root.
    key : str
        The reviewer key.
    field : str
        The field the value is for.
    value : str
        The repo-relative path.
    what : str
        What the file is, for the message.

    Returns
    -------
    Path
        The resolved absolute file.

    Raises
    ------
    ValueError
        If it resolves outside the repo or names no file.
    """
    root = _notes_root(path)
    target = (root / value).resolve()
    if not target.is_relative_to(root):
        problem = "resolves outside the repo (check for a symlink)"
    elif not target.is_file():
        problem = f"names no file in the repo ({root / value})"
    else:
        return target
    raise ValueError(
        f"{path}: reviewers.{key}.{field} {problem}. Point it at {what} inside "
        "the repo, or set it to null."
    )


def _positive_int(value: Any) -> bool:
    """Return whether ``value`` is a positive integer (``true`` is not a number)."""
    return not isinstance(value, bool) and isinstance(value, int) and value >= 1


def _load_preflight(path: Path, key: str, value: Any) -> PreflightSpec | None:
    """Validate one adapter's ``local_preflight`` block; ``None`` means no gate."""
    if value is None:
        return None
    where = f"{path}: reviewers.{key}.local_preflight"
    if (
        not isinstance(value, dict)
        or not _PREFLIGHT_REQUIRED_KEYS <= set(value) <= _PREFLIGHT_KEYS
    ):
        raise ValueError(
            f"{where} must be null or an object with the keys "
            f"{sorted(_PREFLIGHT_REQUIRED_KEYS)} (optional: "
            f"{sorted(_PREFLIGHT_OPTIONAL_KEYS)})."
        )
    for field in ("command", "auth_command"):
        if not _argv(value[field]):
            raise ValueError(f"{where}.{field} must be a non-empty list of arguments.")
    remedies = value["remedies"]
    if (
        not isinstance(remedies, dict)
        or set(remedies) != set(PREFLIGHT_FAILURES)
        or not all(isinstance(text, str) and text for text in remedies.values())
    ):
        raise ValueError(
            f"{where}.remedies must map each of {list(PREFLIGHT_FAILURES)} to the "
            "instruction the user needs."
        )
    for field in _PREFLIGHT_PATHS:
        if not isinstance(value[field], str) or not value[field]:
            raise ValueError(f"{where}.{field} must be a non-empty dotted path.")
    if not _argv(value["available_states"]):
        raise ValueError(f"{where}.available_states must be a non-empty list.")
    if not _positive_int(value["max_recheck_seconds"]):
        raise ValueError(f"{where}.max_recheck_seconds must be a positive integer.")
    minimum = value.get("min_remaining", 1)
    if not _positive_int(minimum):
        raise ValueError(f"{where}.min_remaining must be a positive integer.")
    return PreflightSpec(
        command=tuple(value["command"]),
        state_path=value["state_path"],
        available_states=frozenset(value["available_states"]),
        remaining_path=value["remaining_path"],
        full_capacity_ms_path=value["full_capacity_ms_path"],
        max_recheck_seconds=value["max_recheck_seconds"],
        auth_command=tuple(value["auth_command"]),
        authenticated_path=value["authenticated_path"],
        remedies=dict(remedies),
        min_remaining=minimum,
    )


class LocalReviewSpec(NamedTuple):
    """A local command-line review of the committed changes against a base.

    A PR review request spends the developer's scarce PR quota; a local review draws
    on a separate allowance, so fix rounds run here and the PR gets one final full
    review. ``command`` is the argv, with ``{base}`` standing for the base commit.
    The command prints one JSON event per line: the event type sits at
    ``event_type_path``, findings are ``finding_event`` lines whose fields
    ``finding_fields`` maps (``severity``, ``path``, ``line``, ``title``, ``body``),
    and a ``complete_event`` line ends a finished review. ``start_failure_pattern``
    (optional) matches the command's output when it could not start a review at all,
    which an exhausted allowance can cause; ``None`` means a start failure is never
    read as exhaustion.
    """

    command: tuple[str, ...]
    event_type_path: str
    finding_event: str
    complete_event: str
    finding_fields: dict[str, str]
    timeout_seconds: int
    start_failure_pattern: re.Pattern[str] | None = None


_LOCAL_REVIEW_REQUIRED_KEYS = frozenset(
    {
        "command",
        "event_type_path",
        "finding_event",
        "complete_event",
        "finding_fields",
        "timeout_seconds",
    }
)
#: Optional ``local_review`` keys: absent means the documented default.
_LOCAL_REVIEW_OPTIONAL_KEYS = frozenset({"start_failure_pattern"})
_LOCAL_REVIEW_KEYS = _LOCAL_REVIEW_REQUIRED_KEYS | _LOCAL_REVIEW_OPTIONAL_KEYS
#: The normalised finding fields every local review must map.
LOCAL_FINDING_FIELDS = ("severity", "path", "line", "title", "body")
#: Stands for the base commit in ``LocalReviewSpec.command``.
BASE_PLACEHOLDER = "{base}"


def _load_local_review(path: Path, key: str, value: Any) -> LocalReviewSpec | None:
    """Validate one adapter's ``local_review`` block; ``None`` means no local review."""
    if value is None:
        return None
    where = f"{path}: reviewers.{key}.local_review"
    if (
        not isinstance(value, dict)
        or not _LOCAL_REVIEW_REQUIRED_KEYS <= set(value) <= _LOCAL_REVIEW_KEYS
    ):
        raise ValueError(
            f"{where} must be null or an object with the keys "
            f"{sorted(_LOCAL_REVIEW_REQUIRED_KEYS)} (optional: "
            f"{sorted(_LOCAL_REVIEW_OPTIONAL_KEYS)})."
        )
    command = value["command"]
    if not _argv(command):
        raise ValueError(f"{where}.command must be a non-empty list of arguments.")
    if not any(BASE_PLACEHOLDER in arg for arg in command):
        raise ValueError(
            f"{where}.command must name the base commit as {BASE_PLACEHOLDER}."
        )
    for field in ("event_type_path", "finding_event", "complete_event"):
        if not isinstance(value[field], str) or not value[field]:
            raise ValueError(f"{where}.{field} must be a non-empty string.")
    fields = value["finding_fields"]
    if (
        not isinstance(fields, dict)
        or set(fields) != set(LOCAL_FINDING_FIELDS)
        or not all(isinstance(p, str) and p for p in fields.values())
    ):
        raise ValueError(
            f"{where}.finding_fields must map each of {list(LOCAL_FINDING_FIELDS)} "
            "to a dotted path in a finding event."
        )
    if not _positive_int(value["timeout_seconds"]):
        raise ValueError(f"{where}.timeout_seconds must be a positive integer.")
    start_failure = None
    if "start_failure_pattern" in value:
        text = value["start_failure_pattern"]
        if not isinstance(text, str) or not text:
            raise ValueError(
                f"{where}.start_failure_pattern must be a non-empty regex."
            )
        try:
            start_failure = re.compile(text, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(
                f"{where}.start_failure_pattern is not a valid regex: {exc}"
            ) from exc
    return LocalReviewSpec(
        command=tuple(command),
        event_type_path=value["event_type_path"],
        finding_event=value["finding_event"],
        complete_event=value["complete_event"],
        finding_fields=dict(fields),
        timeout_seconds=value["timeout_seconds"],
        start_failure_pattern=start_failure,
    )


#: What a reviewer's check run or status says when it ran but did not review.
DEFAULT_NOT_REVIEWED = r"(?i)\b(?:skipped|rate[- ]limited)\b"

_SIGNAL_SOURCES = frozenset({"check_run", "status"})


class CheckSignalSpec(NamedTuple):
    """A reviewer's check run or commit status, read as a completion signal.

    ``name`` is the check or status context, ``sources`` which GitHub records to
    read it from, and ``not_reviewed_pattern`` matches the title or description of a
    run that finished without reviewing (skipped, rate limited).
    ``auto_skip_pattern`` (optional; ``None`` marks nothing) matches the text of a
    skip of an *automatic* review, such as one a PR opening or push starts when the
    repo turned automatic reviews off: that check never answers a review request.
    """

    name: str
    sources: frozenset[str]
    not_reviewed_pattern: re.Pattern[str]
    auto_skip_pattern: re.Pattern[str] | None = None


class CompletionSignals(NamedTuple):
    """The GitHub records that show a reviewer finished, besides its reply comment."""

    check: CheckSignalSpec | None
    review: bool


#: Signals off: no completion signal; the reviewer's reply comment decides a request.
NO_SIGNALS = CompletionSignals(None, False)


def _signals_error(path: Path, key: str, why: str) -> ValueError:
    return ValueError(f"{path}: reviewers.{key}.completion_signals {why}")


def _load_check_signal(
    path: Path, key: str, entry: Mapping[str, Any], default_name: str
) -> CheckSignalSpec:
    unknown = set(entry) - {
        "type",
        "name",
        "sources",
        "not_reviewed_pattern",
        "auto_skip_pattern",
    }
    if unknown:
        raise _signals_error(
            path, key, f"check entry has unknown keys: {sorted(unknown)}."
        )
    name = entry.get("name", default_name)
    if not (isinstance(name, str) and name):
        raise _signals_error(path, key, "check name must be a non-empty string.")
    sources = entry.get("sources", ["check_run"])
    if (
        not isinstance(sources, list)
        or not sources
        or not all(isinstance(s, str) and s in _SIGNAL_SOURCES for s in sources)
    ):
        raise _signals_error(
            path,
            key,
            f"check sources must be a non-empty list drawn from {sorted(_SIGNAL_SOURCES)}.",
        )
    pattern = entry.get("not_reviewed_pattern")
    if pattern is None and "status" in sources:
        raise _signals_error(
            path,
            key,
            "a check read from `status` needs a not_reviewed_pattern: a status has "
            "no title to tell skipped from reviewed.",
        )
    text = DEFAULT_NOT_REVIEWED if pattern is None else pattern
    if not (isinstance(text, str) and text):
        raise _signals_error(
            path, key, "not_reviewed_pattern must be a non-empty regex."
        )
    try:
        compiled = re.compile(text)
    except re.error as exc:
        raise _signals_error(
            path, key, f"not_reviewed_pattern is not a valid regex: {exc}"
        ) from exc
    return CheckSignalSpec(
        name, frozenset(sources), compiled, _load_auto_skip(path, key, entry)
    )


def _load_auto_skip(
    path: Path, key: str, entry: Mapping[str, Any]
) -> re.Pattern[str] | None:
    """Compile the check entry's optional ``auto_skip_pattern`` (absent/null: none)."""
    text = entry.get("auto_skip_pattern")
    if text is None:
        return None
    if not (isinstance(text, str) and text):
        raise _signals_error(path, key, "auto_skip_pattern must be a non-empty regex.")
    try:
        return re.compile(text)
    except re.error as exc:
        raise _signals_error(
            path, key, f"auto_skip_pattern is not a valid regex: {exc}"
        ) from exc


def _load_completion_signals(
    path: Path, key: str, raw: Mapping[str, Any]
) -> CompletionSignals:
    """Parse ``completion_signals``: absent is the default, ``[]`` turns it off."""
    default_check = CheckSignalSpec(
        raw["check_name"], frozenset({"check_run"}), re.compile(DEFAULT_NOT_REVIEWED)
    )
    if "completion_signals" not in raw:
        return CompletionSignals(default_check, True)
    entries = raw["completion_signals"]
    if not isinstance(entries, list):
        raise _signals_error(path, key, "must be a list of signal objects.")
    check: CheckSignalSpec | None = None
    review = False
    seen: set[str] = set()
    for entry in entries:
        kind = entry.get("type") if isinstance(entry, dict) else None
        if kind not in ("check", "review"):
            raise _signals_error(
                path, key, "entries must be objects with type `check` or `review`."
            )
        if kind in seen:
            raise _signals_error(path, key, f"has a duplicate `{kind}` entry.")
        seen.add(kind)
        if kind == "check":
            check = _load_check_signal(path, key, entry, raw["check_name"])
        else:
            if set(entry) != {"type"}:
                raise _signals_error(path, key, "review entry takes no other keys.")
            review = True
    return CompletionSignals(check, review)


class ReviewSkill(NamedTuple):
    """The review skill a local adapter's rounds use when the harness has it."""

    name: str
    #: Where to install it from: shown to the user when it isn't installed.
    install_url: str | None


class ReviewerAdapter(NamedTuple):
    """One reviewer's entry from ``.github/pr-reviewer.json``, validated + compiled."""

    key: str
    display_name: str
    check_name: str
    trigger_comment: str
    bot_logins: frozenset[str]
    summary_marker: str | None
    clean_pattern: re.Pattern[str]
    findings_pattern: re.Pattern[str]
    reviewed_sha_patterns: tuple[re.Pattern[str], ...]
    self_resolves_threads: bool
    summary_in_issue_comments: bool
    final_review_comment: str | None
    command_reply_marker: str | None
    final_review_done_pattern: re.Pattern[str] | None
    final_review_failed_pattern: re.Pattern[str] | None
    final_review_partial_pattern: re.Pattern[str] | None
    # The reviewer's replies to the trigger comment (all four set, or all null for a
    # reviewer that doesn't reply to it).
    incremental_review_done_pattern: re.Pattern[str] | None
    incremental_review_no_changes_pattern: re.Pattern[str] | None
    incremental_review_failed_pattern: re.Pattern[str] | None
    incremental_review_partial_pattern: re.Pattern[str] | None
    # Findings the reviewer states with no thread to reply on; each pattern has one
    # capture group holding the finding's text.
    unthreaded_finding_patterns: tuple[re.Pattern[str], ...]
    # A command reply saying the request was refused for the rate limit (it never
    # ran, so it is a wait, not a review), the wait it states (one group, minutes),
    # the wait to assume when it states none, and the notice comment the reviewer
    # edits in place on a refused attempt (it can state the wait when the reply
    # doesn't).
    rate_limited_pattern: re.Pattern[str] | None
    rate_limit_wait_pattern: re.Pattern[str] | None
    rate_limit_default_wait_minutes: int | None
    rate_limit_notice_marker: str | None
    # The capacity check for ``local_review``'s allowance, run before every local
    # round (it reads the local pool, not the PR quota), and the local review itself.
    local_preflight: PreflightSpec | None
    local_review: LocalReviewSpec | None
    # A repo-owned notes file (repo-relative) read after the bundled
    # ``references/reviewers/<key>.md``; it adds to the bundled notes, never replaces
    # them. Lets a consuming repo document a reviewer without editing the skill.
    notes: str | None = None
    # The absolute file ``notes`` resolved to, set only when the loader was asked to
    # check it (``check_notes=True``): the file the agent opens.
    notes_file: str | None = None
    # Which GitHub records besides the reply comment show a review finished.
    completion_signals: CompletionSignals = NO_SIGNALS
    # ``"pr"``: a bot that reviews the PR on GitHub. ``"local"``: a reviewer run
    # in-session by the coding agent itself, so every bot field is empty.
    kind: str = "pr"
    # A local adapter's review engine: the skill a round uses (``None``: always the
    # prompt), and a repo-relative file replacing the bundled fallback prompt
    # (``None``: the one in ``references/reviewers/harness.md``).
    review_skill: ReviewSkill | None = None
    fallback_prompt: str | None = None


class RoundCaps(NamedTuple):
    """How many review rounds a PR gets around its final full review.

    Set in ``.github/pr-reviewer.json`` under ``review_rounds`` (raise the PR caps
    for one run with ``--max-rounds-before-final`` / ``--max-rounds-after-final``).
    ``before_final`` and ``after_final`` count incremental PR reviews (the trigger
    comment) before and after the final full review; ``fix_iterations`` is the fix
    loop's outer safety net (the agent counts its passes, this is only the limit).
    The ``local_*`` caps apply only to a reviewer that declares ``local_review``: its
    fix rounds run locally, before the PR's one final full review and after it, and
    ``pr_round_caps`` gives it no PR incremental rounds. ``local_per_change_request``
    is how many after-final local rounds each human ``CHANGES_REQUESTED`` review
    submitted after the final full review adds (``local_review_state``).
    """

    before_final: int = 1
    after_final: int = 3
    fix_iterations: int = 5
    local_before_final: int = 3
    local_after_final: int = 3
    local_per_change_request: int = 2


DEFAULT_ROUND_CAPS = RoundCaps()
_ROUND_CAP_KEYS = {
    "max_incremental_before_final": "before_final",
    "max_incremental_after_final": "after_final",
    "max_fix_iterations": "fix_iterations",
    "max_local_before_final": "local_before_final",
    "max_local_after_final": "local_after_final",
    "local_rounds_per_change_request": "local_per_change_request",
}


def load_round_caps(config_path: Path | None = None) -> RoundCaps:
    """Read ``review_rounds`` from the reviewer config; absent means the defaults.

    Parameters
    ----------
    config_path : Path or None
        Reviewer config path, or ``None`` for the default.

    Returns
    -------
    RoundCaps
        The configured caps, or ``DEFAULT_ROUND_CAPS`` when ``review_rounds`` is
        absent.

    Raises
    ------
    ValueError
        An unknown key (a misspelled knob must not fall back silently) or a value
        that is not a non-negative integer.
    """
    path = config_path or DEFAULT_CONFIG_PATH
    config = json.loads(path.read_text())
    block = config.get("review_rounds") if isinstance(config, dict) else None
    if block is None:
        return DEFAULT_ROUND_CAPS
    if not isinstance(block, dict):
        raise ValueError(f"{path}: review_rounds must be an object.")
    unknown = sorted(set(block) - set(_ROUND_CAP_KEYS))
    if unknown:
        raise ValueError(
            f"{path}: unknown review_rounds key(s) {unknown}; "
            f"expected {sorted(_ROUND_CAP_KEYS)}."
        )
    values = DEFAULT_ROUND_CAPS._asdict()
    for key, field in _ROUND_CAP_KEYS.items():
        if key not in block:
            continue
        value = block[key]
        # bool is an int subclass; `true` is not a round count.
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(
                f"{path}: review_rounds.{key} must be a non-negative integer, "
                f"got {value!r}."
            )
        values[field] = value
    return RoundCaps(**values)


def _compile(path: Path, key: str, field: str, pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error as exc:
        raise ValueError(
            f"{path}: reviewers.{key}.{field} is not a valid regex: {exc}"
        ) from exc


def _one_group(path: Path, key: str, field: str, compiled: re.Pattern[str]) -> None:
    if compiled.groups != 1:
        raise ValueError(
            f"{path}: reviewers.{key}.{field} must have exactly one capture group "
            f"(found {compiled.groups})."
        )


def _pattern_list(
    path: Path, key: str, field: str, value: Any, *, allow_empty: bool
) -> tuple[re.Pattern[str], ...]:
    """Compile a list of regexes, each with exactly one capture group."""
    if (
        not isinstance(value, list)
        or not (value or allow_empty)
        or not all(isinstance(p, str) and p for p in value)
    ):
        raise ValueError(
            f"{path}: reviewers.{key}.{field} must be a list of non-empty regexes"
            + ("." if allow_empty else " (at least one), a single regex, or null.")
        )
    compiled = tuple(_compile(path, key, field, p) for p in value)
    for pattern in compiled:
        _one_group(path, key, field, pattern)
    return compiled


# The only keys a ``kind: "local"`` adapter may carry; the bot keys are rejected.
LOCAL_ADAPTER_KEYS = frozenset(
    {"kind", "display_name", "notes", "review_skill", "fallback_prompt"}
)
#: The per-developer overlay, beside the committed config (``harness_review.py``).
LOCAL_CONFIG_NAME = "pr-reviewer.local.json"
#: What a fallback prompt must leave for the round to fill in.
PROMPT_PLACEHOLDERS = ("{range}", "{issue}")
_HTTPS_RE = re.compile(r"https://\S+")
#: A skill or CLI name, as a round record's ``engine`` may carry it: it goes into an
#: HTML comment and a code span, so nothing that could close either.
ENGINE_NAME = r"[\w.:/@+-]+"


def _load_review_skill(path: Path, key: str, value: Any) -> ReviewSkill | None:
    """Validate a local adapter's ``review_skill``: null, or a name and install URL.

    Parameters
    ----------
    path : Path
        The config file, for the message.
    key : str
        The reviewer key.
    value : Any
        The value as written.

    Returns
    -------
    ReviewSkill or None
        The skill, or ``None`` for null.

    Raises
    ------
    ValueError
        If it is not null or ``{"name", "install_url"}`` with valid values.
    """
    if value is None:
        return None
    if isinstance(value, dict) and set(value) == {"name", "install_url"}:
        name, url = value["name"], value["install_url"]
        if (
            isinstance(name, str)
            and re.fullmatch(ENGINE_NAME, name)
            and (url is None or (isinstance(url, str) and _HTTPS_RE.fullmatch(url)))
        ):
            return ReviewSkill(name, url)
    raise ValueError(
        f"{path}: reviewers.{key}.review_skill must be null or "
        '{"name": "<skill>", "install_url": "https://..." or null}, with a name made '
        "of letters, digits and . : / @ + - _ only."
    )


def fallback_prompt_path(config_path: Path, adapter: ReviewerAdapter) -> Path | None:
    """Return the repo's own fallback prompt file, or ``None`` for the bundled one.

    Parameters
    ----------
    config_path : Path
        The config the adapter was loaded from.
    adapter : ReviewerAdapter
        The local adapter.

    Returns
    -------
    Path or None
        The resolved file.

    Raises
    ------
    ValueError
        If the file is missing, outside the repo, or lacks a placeholder.
    """
    if adapter.fallback_prompt is None:
        return None
    found = _check_repo_file(
        config_path,
        adapter.key,
        "fallback_prompt",
        adapter.fallback_prompt,
        "a prompt file",
    )
    text = found.read_text()
    missing = [p for p in PROMPT_PLACEHOLDERS if p not in text]
    if missing:
        raise ValueError(
            f"{config_path}: reviewers.{adapter.key}.fallback_prompt: "
            f"{adapter.fallback_prompt} has no {' or '.join(missing)} placeholder, "
            "so the reviewer wouldn't know what to review."
        )
    return found


# Matches nothing: the placeholder for the bot-only patterns a local adapter lacks.
_NEVER = re.compile(r"(?!x)x")


def _load_local_adapter(
    path: Path, key: str, raw: Mapping[str, Any], *, check_notes: bool = False
) -> ReviewerAdapter:
    """Build the adapter for a ``kind: "local"`` entry, rejecting any bot key."""
    if "cli" in raw:
        raise ValueError(
            f"{path}: reviewers.{key}.cli is per-developer (a teammate may not have "
            f"that CLI): move it to .github/{LOCAL_CONFIG_NAME}, uncommitted."
        )
    extra = sorted(set(raw) - LOCAL_ADAPTER_KEYS)
    if extra:
        raise ValueError(
            f"{path}: reviewers.{key} is a local adapter, which takes only "
            f"{sorted(LOCAL_ADAPTER_KEYS)}; remove {extra}."
        )
    display_name = raw.get("display_name")
    if not isinstance(display_name, str) or not display_name:
        raise ValueError(
            f"{path}: reviewers.{key}.display_name must be a non-empty string."
        )
    notes = _load_notes(path, key, raw.get("notes"))
    return ReviewerAdapter(
        key=key,
        display_name=display_name,
        check_name="",
        trigger_comment="",
        bot_logins=frozenset(),
        summary_marker=None,
        clean_pattern=_NEVER,
        findings_pattern=_NEVER,
        reviewed_sha_patterns=(),
        self_resolves_threads=False,
        summary_in_issue_comments=False,
        final_review_comment=None,
        command_reply_marker=None,
        final_review_done_pattern=None,
        final_review_failed_pattern=None,
        final_review_partial_pattern=None,
        incremental_review_done_pattern=None,
        incremental_review_no_changes_pattern=None,
        incremental_review_failed_pattern=None,
        incremental_review_partial_pattern=None,
        unthreaded_finding_patterns=(),
        rate_limited_pattern=None,
        rate_limit_wait_pattern=None,
        rate_limit_default_wait_minutes=None,
        rate_limit_notice_marker=None,
        local_preflight=None,
        local_review=None,
        notes=notes,
        notes_file=(
            _check_notes_file(path, key, notes)
            if check_notes and notes is not None
            else None
        ),
        kind="local",
        review_skill=_load_review_skill(path, key, raw.get("review_skill")),
        fallback_prompt=_load_repo_path(
            path, key, "fallback_prompt", raw.get("fallback_prompt"), "a prompt file"
        ),
    )


def load_reviewer(
    config_path: Path | None = None,
    key: str | None = None,
    *,
    check_notes: bool = False,
) -> ReviewerAdapter:
    """Load and validate one reviewer adapter (the ``active`` one unless ``key``).

    ``check_notes`` also requires the adapter's ``notes`` to resolve to a file inside
    the repo and sets ``notes_file``; the agent-facing CLI asks for it.

    Raises
    ------
    FileNotFoundError
        The config file does not exist.
    NoActiveReviewer
        ``active`` is null and no ``key`` was given.
    ValueError
        Invalid JSON, an unknown reviewer key, or a missing/mistyped field.
    """
    path = config_path or DEFAULT_CONFIG_PATH
    if not path.is_file():
        raise FileNotFoundError(
            f"PR-reviewer config not found at {path}. Create .github/pr-reviewer.json "
            "naming the active reviewer, or pass --config. The resolve-pr-concerns "
            "skill's references/reviewers/ documents the shipped adapters."
        )
    try:
        config = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc

    reviewers = config.get("reviewers") if isinstance(config, dict) else None
    if not isinstance(reviewers, dict) or not reviewers:
        raise ValueError(
            f"{path}: 'reviewers' must be a non-empty object keyed by reviewer name."
        )
    chosen = key if key is not None else config.get("active")
    if chosen is None and "active" in config:
        raise NoActiveReviewer(
            f"{path}: no PR reviewer is active ('active' is null). Set it to one of "
            f"{sorted(reviewers)} once that reviewer is installed on the repo."
        )
    if chosen not in reviewers:
        raise ValueError(
            f"{path}: reviewer {chosen!r} is not configured. "
            f"Expected one of {sorted(reviewers)}."
        )
    raw = reviewers[chosen]
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: reviewers.{chosen} must be an object.")
    kind = raw.get("kind", "pr")
    if kind == "local":
        return _load_local_adapter(path, chosen, raw, check_notes=check_notes)
    if kind != "pr":
        raise ValueError(
            f'{path}: reviewers.{chosen}.kind must be "pr" or "local", '
            f"not {kind!r}."
        )

    for field in _REQUIRED_STRINGS:
        if not isinstance(raw.get(field), str) or not raw[field]:
            raise ValueError(
                f"{path}: reviewers.{chosen}.{field} must be a non-empty string."
            )
    for field in _NULLABLE_STRINGS:
        value = raw.get(field, ...)
        if not (value is None or (isinstance(value, str) and value)):
            raise ValueError(
                f"{path}: reviewers.{chosen}.{field} must be a non-empty string "
                "or null (and must be present)."
            )
    logins = raw.get("bot_logins")
    if (
        not isinstance(logins, list)
        or not logins
        or not all(isinstance(login, str) and login for login in logins)
    ):
        raise ValueError(
            f"{path}: reviewers.{chosen}.bot_logins must be a non-empty list of "
            "logins (list both the `x` and `x[bot]` forms)."
        )
    for field in ("self_resolves_threads", "summary_in_issue_comments"):
        if not isinstance(raw.get(field), bool):
            raise ValueError(
                f"{path}: reviewers.{chosen}.{field} must be true or false."
            )
    for field in _FINAL_REVIEW_FIELDS:
        value = raw.get(field, ...)
        if not (value is None or (isinstance(value, str) and value)):
            raise ValueError(
                f"{path}: reviewers.{chosen}.{field} must be a non-empty string "
                "or null (and must be present)."
            )
    if len({raw[field] is None for field in _FINAL_REVIEW_FIELDS}) != 1:
        raise ValueError(
            f"{path}: reviewers.{chosen}: {', '.join(_FINAL_REVIEW_FIELDS)} must all "
            "be set or all be null."
        )
    final_done, final_failed, final_partial = (
        None if raw[field] is None else _compile(path, chosen, field, raw[field])
        for field in (
            "final_review_done_pattern",
            "final_review_failed_pattern",
            "final_review_partial_pattern",
        )
    )

    for field in _INCREMENTAL_REVIEW_FIELDS:
        value = raw.get(field, ...)
        if not (value is None or (isinstance(value, str) and value)):
            raise ValueError(
                f"{path}: reviewers.{chosen}.{field} must be a non-empty string "
                "or null (and must be present)."
            )
    if len({raw[field] is None for field in _INCREMENTAL_REVIEW_FIELDS}) != 1:
        raise ValueError(
            f"{path}: reviewers.{chosen}: {', '.join(_INCREMENTAL_REVIEW_FIELDS)} must "
            "all be set or all be null."
        )
    if (
        raw[_INCREMENTAL_REVIEW_FIELDS[0]] is not None
        and raw["command_reply_marker"] is None
    ):
        raise ValueError(
            f"{path}: reviewers.{chosen}: the incremental_review_* patterns classify "
            "command replies, so command_reply_marker must be set too."
        )
    incremental = [
        None if raw[field] is None else _compile(path, chosen, field, raw[field])
        for field in _INCREMENTAL_REVIEW_FIELDS
    ]
    rate_limited = raw.get("rate_limited_pattern", ...)
    if not (rate_limited is None or (isinstance(rate_limited, str) and rate_limited)):
        raise ValueError(
            f"{path}: reviewers.{chosen}.rate_limited_pattern must be a non-empty "
            "string or null (and must be present)."
        )
    if rate_limited is not None and raw["command_reply_marker"] is None:
        raise ValueError(
            f"{path}: reviewers.{chosen}: rate_limited_pattern classifies command "
            "replies, so command_reply_marker must be set too."
        )
    wait = raw.get("rate_limit_wait_pattern", ...)
    if not (wait is None or (isinstance(wait, str) and wait)):
        raise ValueError(
            f"{path}: reviewers.{chosen}.rate_limit_wait_pattern must be a non-empty "
            "regex or null (and must be present)."
        )
    if wait is not None and rate_limited is None:
        raise ValueError(
            f"{path}: reviewers.{chosen}: rate_limit_wait_pattern reads a refusal, so "
            "rate_limited_pattern must be set too."
        )
    wait_pattern = None
    if wait is not None:
        wait_pattern = _compile(path, chosen, "rate_limit_wait_pattern", wait)
        _one_group(path, chosen, "rate_limit_wait_pattern", wait_pattern)
    default_wait = raw.get("rate_limit_default_wait_minutes", ...)
    if rate_limited is None:
        if default_wait is not None:
            raise ValueError(
                f"{path}: reviewers.{chosen}.rate_limit_default_wait_minutes must be "
                "null (and present) when rate_limited_pattern is null."
            )
    elif not _positive_int(default_wait):
        raise ValueError(
            f"{path}: reviewers.{chosen}.rate_limit_default_wait_minutes must be a "
            "positive number of minutes: the wait for a refusal that states none."
        )
    notice = raw.get("rate_limit_notice_marker", ...)
    if not (notice is None or (isinstance(notice, str) and notice)):
        raise ValueError(
            f"{path}: reviewers.{chosen}.rate_limit_notice_marker must be a non-empty "
            "string or null (and must be present)."
        )
    if notice is not None and rate_limited is None:
        raise ValueError(
            f"{path}: reviewers.{chosen}: rate_limit_notice_marker reads a refusal's "
            "wait, so rate_limited_pattern must be set too."
        )
    for field in ("local_preflight", "local_review"):
        if field not in raw:
            raise ValueError(
                f"{path}: reviewers.{chosen}.{field} must be present "
                "(an object, or null for a reviewer with no local review)."
            )
    local_review = _load_local_review(path, chosen, raw["local_review"])
    preflight = _load_preflight(path, chosen, raw["local_preflight"])
    if local_review is not None and raw["final_review_comment"] is None:
        raise ValueError(
            f"{path}: reviewers.{chosen}.local_review needs a final full review: the "
            "PR's one review request is final_review_comment, and the gate for a "
            "local reviewer relies on it."
        )
    if preflight is not None and local_review is None:
        raise ValueError(
            f"{path}: reviewers.{chosen}.local_preflight checks the local review's "
            "allowance, so local_review must be set too (or local_preflight null)."
        )

    findings = _compile(path, chosen, "findings_pattern", raw["findings_pattern"])
    _one_group(path, chosen, "findings_pattern", findings)
    # One regex or an ordered list: the reviewer's summary format has changed before,
    # and the first pattern that matches names the reviewed SHA.
    sha_value = raw.get("reviewed_sha_pattern", ...)
    if sha_value is ...:
        raise ValueError(
            f"{path}: reviewers.{chosen}.reviewed_sha_pattern must be present "
            "(a regex, a non-empty list of regexes, or null)."
        )
    reviewed_sha: tuple[re.Pattern[str], ...] = ()
    if sha_value is not None:
        reviewed_sha = _pattern_list(
            path,
            chosen,
            "reviewed_sha_pattern",
            [sha_value] if isinstance(sha_value, str) else sha_value,
            allow_empty=False,
        )
    unthreaded = _pattern_list(
        path,
        chosen,
        "unthreaded_finding_patterns",
        raw.get("unthreaded_finding_patterns"),
        allow_empty=True,
    )

    notes = _load_notes(path, chosen, raw.get("notes"))
    signals = _load_completion_signals(path, chosen, raw)
    return ReviewerAdapter(
        key=chosen,
        display_name=raw["display_name"],
        check_name=raw["check_name"],
        trigger_comment=raw["trigger_comment"],
        bot_logins=frozenset(logins),
        summary_marker=raw["summary_marker"],
        clean_pattern=_compile(path, chosen, "clean_pattern", raw["clean_pattern"]),
        findings_pattern=findings,
        reviewed_sha_patterns=reviewed_sha,
        self_resolves_threads=raw["self_resolves_threads"],
        summary_in_issue_comments=raw["summary_in_issue_comments"],
        final_review_comment=raw["final_review_comment"],
        command_reply_marker=raw["command_reply_marker"],
        final_review_done_pattern=final_done,
        final_review_failed_pattern=final_failed,
        final_review_partial_pattern=final_partial,
        incremental_review_done_pattern=incremental[0],
        incremental_review_no_changes_pattern=incremental[1],
        incremental_review_failed_pattern=incremental[2],
        incremental_review_partial_pattern=incremental[3],
        unthreaded_finding_patterns=unthreaded,
        rate_limited_pattern=(
            None
            if rate_limited is None
            else _compile(path, chosen, "rate_limited_pattern", rate_limited)
        ),
        rate_limit_wait_pattern=wait_pattern,
        rate_limit_default_wait_minutes=default_wait,
        rate_limit_notice_marker=notice,
        local_preflight=preflight,
        local_review=local_review,
        notes=notes,
        notes_file=(
            _check_notes_file(path, chosen, notes)
            if check_notes and notes is not None
            else None
        ),
        completion_signals=signals,
    )


_THREADS_QUERY = """
query($owner:String!, $name:String!, $pr:Int!, $endCursor:String) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$pr) {
      headRefOid
      baseRefName
      mergeStateStatus
      commits(last: 1) {
        nodes { commit { committedDate } }
      }
      # The PR's own commits, so a SHA the checks query already covers (its last
      # _CHECKED_COMMITS of these) is not fetched again as an alias.
      prCommits: commits(last: 100) {
        nodes { commit { oid } }
      }
      # Only reviewThreads may carry pageInfo: gh --paginate follows the first
      # pageInfo it finds, so another connection's would page that one instead.
      reviewThreads(first:100, after:$endCursor) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          comments(first:1) {
            nodes { databaseId author { login } path line body }
          }
        }
      }
    }
  }
}
"""

# Its own query, not part of _THREADS_QUERY: only a head with no verdict needs it.
_BASE_EVENTS_QUERY = """
query($owner:String!, $name:String!, $pr:Int!) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$pr) {
      baseRefOid
      timelineItems(
        last: 100, itemTypes: [BASE_REF_FORCE_PUSHED_EVENT, BASE_REF_CHANGED_EVENT]
      ) {
        pageInfo { hasPreviousPage }
        nodes {
          __typename
          ... on BaseRefForcePushedEvent { createdAt beforeCommit { oid } }
          ... on BaseRefChangedEvent { createdAt }
        }
      }
    }
  }
}
"""


def _is_summary(body: str, adapter: ReviewerAdapter) -> bool:
    """Return whether this review is the summary, not a reply or inline container."""
    if adapter.summary_marker is not None:
        return adapter.summary_marker in body
    # No marker: only a review carrying a verdict counts, so a later reply-style
    # review can't shadow the real summary and flip the verdict to "none".
    return bool(
        adapter.clean_pattern.search(body) or adapter.findings_pattern.search(body)
    )


def _reviewed_sha(body: str, adapter: ReviewerAdapter) -> str | None:
    """Return the SHA a summary body says it reviewed (first matching pattern)."""
    for pattern in adapter.reviewed_sha_patterns:
        match = pattern.search(body)
        if match:
            return match.group(1)
    return None


def _on_head(
    review: Mapping[str, Any], head_sha: str | None, adapter: ReviewerAdapter
) -> bool:
    if head_sha is None or review.get("commit_id") == head_sha:
        return True
    sha = _reviewed_sha(review.get("body") or "", adapter)
    return sha is not None and head_sha.lower().startswith(sha.lower())


def _live(review: Mapping[str, Any]) -> bool:
    """Return whether a review still stands: a dismissed review is not a verdict."""
    return str(review.get("state") or "").upper() != "DISMISSED"


def _bot_reviews_on_head(
    reviews: Iterable[Mapping[str, Any]],
    head_sha: str | None,
    adapter: ReviewerAdapter,
) -> list[Mapping[str, Any]]:
    """Return the live bot reviews that cover ``head_sha``."""
    return [
        r
        for r in reviews
        if (r.get("user") or {}).get("login") in adapter.bot_logins
        and _live(r)
        and _on_head(r, head_sha, adapter)
    ]


def _in_a_window(
    reviews: Iterable[Mapping[str, Any]], windows: Sequence[tuple[str, str]]
) -> bool:
    """Return whether any review was submitted inside one of ``windows``."""
    return any(
        start <= (r.get("submitted_at") or "") <= end
        for r in reviews
        for start, end in windows
    )


def review_comment_counts(
    review_comments: Iterable[Mapping[str, Any]],
) -> dict[int, int]:
    """Return how many top-level review comments each review submitted.

    Keyed by ``pull_request_review_id``. A reply (``in_reply_to_id`` set) is not
    counted: a review that only holds thread replies states no finding of its own.
    These REST records are complete when the review is submitted, unlike the
    GraphQL thread index, which can lag the review by seconds.

    Parameters
    ----------
    review_comments : Iterable[Mapping[str, Any]]
        The PR's review comments (``GET /pulls/{n}/comments``).

    Returns
    -------
    dict[int, int]
        Top-level comment count per review id.
    """
    counts: dict[int, int] = {}
    for comment in review_comments:
        review_id = comment.get("pull_request_review_id")
        if review_id is None or comment.get("in_reply_to_id") is not None:
            continue
        counts[review_id] = counts.get(review_id, 0) + 1
    return counts


def _commented(
    reviews: Iterable[Mapping[str, Any]], comment_counts: Mapping[int, int] | None
) -> int:
    """Return the top-level review comments ``reviews`` submitted.

    Only real reviews (with a ``commit_id``) count: an issue comment shaped by
    ``_comment_as_review`` has no review comments, whatever its id.
    """
    counts = comment_counts or {}
    return sum(
        counts.get(r.get("id"), 0) for r in reviews if r.get("commit_id") is not None
    )


def review_verdict(
    reviews: Iterable[Mapping[str, Any]],
    head_sha: str | None,
    adapter: ReviewerAdapter,
    windows: Sequence[tuple[str, str]] = (),
    comment_counts: Mapping[int, int] | None = None,
) -> tuple[str, int]:
    """Return (verdict, finding_count) for the newest reviewer summary on head_sha.

    A summary carrying a verdict decides -- except that a clean one gives way to
    the findings of reviews submitted after it (their top-level review comments
    plus their ``unthreaded_finding_patterns`` matches). Without one, the top-level
    review comments of the reviewer's reviews on ``head_sha`` (``comment_counts``)
    decide when there are any: ``findings`` with their count, inside a finished
    window or not -- a review in a format the adapter doesn't recognise still
    states its findings there. Otherwise a reviewer review on ``head_sha`` that
    carries no verdict (an empty-body or nitpick-only review; without a
    ``summary_marker``, a summary comment naming ``head_sha``) passes only inside
    one of ``windows`` -- see ``finished_windows``. Outside them it proves nothing:
    the reviewer also posts empty reviews to hold its thread replies, even while
    its review is failing. (With a ``summary_marker``, a marked summary that
    carries no verdict reads ``none`` whatever the windows.)

    Parameters
    ----------
    reviews : Iterable[Mapping[str, Any]]
        PR reviews as returned by the GitHub API (summary comments shaped by
        ``_comment_as_review`` may be among them).
    head_sha : str or None
        Head commit SHA to judge; ``None`` matches any commit.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    windows : Sequence[tuple[str, str]]
        The finished windows allowed to vouch for a pass: ``collect_state`` passes
        those from ``finished_windows(..., review_signal=False)``, so a review
        can't vouch for itself.
    comment_counts : Mapping[int, int] or None
        Top-level review comments per review id, from ``review_comment_counts``.
        Only reviews with a ``commit_id`` (real reviews, not issue comments shaped
        by ``_comment_as_review``) take a count.

    Returns
    -------
    tuple[str, int]
        ``"pass"`` (clean), ``"findings"`` (with the reported count), or ``"none"``
        (no verdict: either the reviewer has not reviewed this SHA, or nothing
        vouches for its review yet -- ``collect_state`` decides whether to
        trigger), and the count.
    """
    on_head = _bot_reviews_on_head(reviews, head_sha, adapter)
    candidates = [r for r in on_head if _is_summary(r.get("body") or "", adapter)]
    if not candidates:
        commented = _commented(on_head, comment_counts)
        if commented > 0:
            return ("findings", commented)
        return ("pass", 0) if _in_a_window(on_head, windows) else ("none", 0)
    newest = max(candidates, key=lambda r: r.get("submitted_at") or "")
    body = newest.get("body") or ""
    if adapter.clean_pattern.search(body):
        # A later review in a format the adapter can't read still states findings,
        # in its comments or its body: a clean summary before it doesn't make them
        # pass. "Later" counts from the summary's creation (an issue-comment summary
        # is edited in place, so its ``submitted_at`` is its last edit) and includes
        # the same second; the summary itself is never its own later review.
        since = (
            newest.get("created_at") if newest.get("commit_id") is None else None
        ) or (newest.get("submitted_at") or "")
        later = [
            r
            for r in on_head
            if r is not newest
            and r.get("commit_id") is not None
            and (r.get("submitted_at") or "") >= since
        ]
        found = _commented(later, comment_counts) + sum(
            len(_unthreaded_texts(r.get("body") or "", adapter)) for r in later
        )
        return ("findings", found) if found > 0 else ("pass", 0)
    match = adapter.findings_pattern.search(body)
    if match:
        return ("findings", int(match.group(1)))
    return ("none", 0)


def head_reviewed_without_summary(
    reviews: Sequence[Mapping[str, Any]],
    head_sha: str,
    adapter: ReviewerAdapter,
    windows: Sequence[tuple[str, str]],
    checks: Sequence[CheckEvent],
) -> bool:
    """Return whether the head was reviewed but no summary pattern judges it.

    True when no live bot review on ``head_sha`` is a summary (the pattern path owns
    those) and the review is evidenced either by a live bot review on the head inside
    one of ``windows``, or by a ``finished`` check event on ``head_sha``.

    Parameters
    ----------
    reviews : Sequence[Mapping[str, Any]]
        PR reviews as returned by the GitHub API.
    head_sha : str
        Full head commit SHA.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    windows : Sequence[tuple[str, str]]
        The finished windows allowed to vouch for a pass: ``collect_state`` passes
        those from ``finished_windows(..., review_signal=False)``, so a review
        can't vouch for itself.
    checks : Sequence[CheckEvent]
        Normalized check events from ``check_events``.

    Returns
    -------
    bool
        Whether the verdict should come from the head's review threads.
    """
    on_head = _bot_reviews_on_head(reviews, head_sha, adapter)
    if any(_is_summary(r.get("body") or "", adapter) for r in on_head):
        return False
    return _in_a_window(on_head, windows) or any(
        c.sha == head_sha and c.outcome == "finished" for c in checks
    )


def thread_verdict(open_count: int) -> tuple[str, int]:
    """Return the verdict for a reviewed head from its open review threads.

    Parameters
    ----------
    open_count : int
        Number of unresolved reviewer threads.

    Returns
    -------
    tuple[str, int]
        ``("findings", open_count)`` when any are open, else ``("pass", 0)``.
    """
    return ("findings", open_count) if open_count > 0 else ("pass", 0)


def _is_reviewer_login(login: str | None, adapter: ReviewerAdapter) -> bool:
    """Return whether ``login`` is the reviewer's, with or without ``[bot]``.

    GraphQL reports an app's login without the ``[bot]`` suffix that REST adds, so an
    adapter listing only one form must still match the other.
    """
    if not login:
        return False
    names = {name.removesuffix("[bot]") for name in adapter.bot_logins}
    return login.removesuffix("[bot]") in names


def open_findings(
    threads: Iterable[Mapping[str, Any]], adapter: ReviewerAdapter
) -> list[dict[str, Any]]:
    """Unresolved inline reviewer findings from GraphQL reviewThreads nodes.

    The thread's first comment names its author, matched with or without the
    ``[bot]`` suffix (``_is_reviewer_login``).
    """
    found: list[dict[str, Any]] = []
    for thread in threads:
        if thread.get("isResolved"):
            continue
        nodes = ((thread.get("comments") or {}).get("nodes")) or []
        if not nodes:
            continue
        first = nodes[0]
        if not _is_reviewer_login((first.get("author") or {}).get("login"), adapter):
            continue
        found.append(
            {
                "thread_id": thread.get("id"),
                "path": first.get("path"),
                "line": first.get("line"),
                "body": first.get("body"),
            }
        )
    return found


def unindexed_review_threads(
    review_comments: Iterable[Mapping[str, Any]],
    threads: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
) -> int:
    """Return how many of the reviewer's threads the GraphQL index hasn't listed yet.

    Every top-level review comment (REST, complete once its review is submitted)
    starts a thread, which the GraphQL thread index lists seconds later. A reviewer
    comment whose id no indexed thread starts with is a thread ``open_findings``
    can't see yet: until it shows up, its resolution is unknown.

    Parameters
    ----------
    review_comments : Iterable[Mapping[str, Any]]
        The PR's review comments (``GET /pulls/{n}/comments``).
    threads : Iterable[Mapping[str, Any]]
        GraphQL reviewThreads nodes, every page.
    adapter : ReviewerAdapter
        Configured reviewer adapter.

    Returns
    -------
    int
        The reviewer's top-level review comments with no indexed thread.
    """
    indexed = {
        node.get("databaseId")
        for thread in threads
        for node in ((thread.get("comments") or {}).get("nodes") or [])[:1]
    }
    return sum(
        1
        for comment in review_comments
        if comment.get("in_reply_to_id") is None
        and comment.get("pull_request_review_id") is not None
        and _is_reviewer_login((comment.get("user") or {}).get("login"), adapter)
        and comment.get("id") not in indexed
    )


def unthreaded_findings(
    reviews: Iterable[Mapping[str, Any]],
    comments: Iterable[Mapping[str, Any]],
    head_sha: str,
    adapter: ReviewerAdapter,
) -> list[dict[str, Any]]:
    """Return the findings stated on ``head_sha`` with no thread to reply on.

    Matches the adapter's ``unthreaded_finding_patterns`` against its reviews on the
    head and, when its summary lives in issue comments, against summaries that name
    the head as reviewed. ``open_findings`` reads threads only, so these would be lost.

    Parameters
    ----------
    reviews : Iterable[Mapping[str, Any]]
        PR reviews as returned by the GitHub API.
    comments : Iterable[Mapping[str, Any]]
        PR issue comments.
    head_sha : str
        Head commit SHA the findings must be on.
    adapter : ReviewerAdapter
        Configured reviewer adapter.

    Returns
    -------
    list[dict[str, Any]]
        One dict per finding with ``source`` (``review`` or ``summary_comment``),
        ``id`` of that review or comment, and the finding's ``text``.
    """
    sources: list[tuple[str, Mapping[str, Any]]] = [("review", r) for r in reviews]
    if adapter.summary_in_issue_comments:
        sources += [("summary_comment", _comment_as_review(c)) for c in comments]
    found: list[dict[str, Any]] = []
    for source, item in sources:
        if (
            ((item.get("user") or {}).get("login")) not in adapter.bot_logins
            or not _live(item)
            or not _on_head(item, head_sha, adapter)
        ):
            continue
        found += [
            {"source": source, "id": item.get("id"), "text": text}
            for text in _unthreaded_texts(item.get("body") or "", adapter)
        ]
    return found


def _unthreaded_texts(body: str, adapter: ReviewerAdapter) -> list[str]:
    """Return the non-empty findings ``unthreaded_finding_patterns`` find in a body."""
    return [
        text
        for pattern in adapter.unthreaded_finding_patterns
        for match in pattern.finditer(body)
        if (text := match.group(1).strip())
    ]


def _requests(ordered: Sequence[Mapping[str, Any]], command: str) -> list[str]:
    """Return the creation times of the comments that are exactly ``command``."""
    return [
        c.get("created_at") or ""
        for c in ordered
        if (c.get("body") or "").strip() == command
    ]


def _replies_between(
    start: str,
    end: str | None,
    comments: Sequence[Mapping[str, Any]],
    adapter: ReviewerAdapter,
) -> list[Mapping[str, Any]]:
    """Return the reviewer's command replies created in ``[start, end)``.

    Every reply in the window, not just the first: an incremental command posted
    around the same time gets a reply with the same marker.
    """
    marker = adapter.command_reply_marker or ""
    return [
        c
        for c in comments
        if start <= (c.get("created_at") or "")
        and (end is None or (c.get("created_at") or "") < end)
        and ((c.get("user") or {}).get("login")) in adapter.bot_logins
        and marker in (c.get("body") or "")
    ]


def _final_reply_outcome(
    start: str,
    end: str | None,
    comments: Sequence[Mapping[str, Any]],
    reviews: Sequence[Mapping[str, Any]],
    adapter: ReviewerAdapter,
) -> str:
    """Classify one full-review request from the replies before the next request.

    Returns ``finished``, ``failed``, ``refused`` (refused for the rate limit: it
    never ran) or ``pending`` (no reply decides it).
    """
    done = adapter.final_review_done_pattern
    failed = adapter.final_review_failed_pattern
    partial = adapter.final_review_partial_pattern
    if done is None or failed is None or partial is None:  # all set with the comment
        raise ValueError(f"reviewer {adapter.key!r}: final-review patterns are unset")
    replies = _replies_between(start, end, comments, adapter)
    bodies = [r.get("body") or "" for r in replies]
    if any(done.search(b) for b in bodies):
        return "finished"
    # "Action not completed": the review can post while only its summary fails, so a
    # verdict-bearing review between the request and that reply's last edit counts --
    # unless an incremental command (or another command's reply) shares the window,
    # since that review may be the other command's (errs on blocking: stays pending).
    incremental = any(
        start <= (c.get("created_at") or "")
        and (end is None or (c.get("created_at") or "") < end)
        and (c.get("body") or "").strip() == adapter.trigger_comment
        for c in comments
    )
    # A request refused for the rate limit never ran: a review in its window belongs
    # to some other request.
    limited = adapter.rate_limited_pattern
    refused = limited is not None and any(limited.search(b) for b in bodies)
    if refused or incremental or any(not partial.search(b) for b in bodies):
        replies = []
    for reply in replies:
        if not partial.search(reply.get("body") or ""):
            continue
        edited = reply.get("updated_at") or reply.get("created_at") or ""
        for review in reviews:
            if (
                ((review.get("user") or {}).get("login")) in adapter.bot_logins
                and _live(review)
                and _is_summary(review.get("body") or "", adapter)
                and start <= (review.get("submitted_at") or "") <= edited
            ):
                return "finished"
    if any(failed.search(b) for b in bodies):
        return "failed"
    return "refused" if refused else "pending"


def _classify(
    start: str,
    end: str | None,
    signal_end: str | None,
    comments: Sequence[Mapping[str, Any]],
    reviews: Sequence[Mapping[str, Any]],
    checks: Sequence[CheckEvent],
    adapter: ReviewerAdapter,
) -> tuple[str, bool]:
    """Classify one full-review request: its replies first, then its signals.

    A reply that decides (done, failed, a partial reply with its review) decides as
    it always has, and a request refused for the rate limit stays ``pending``.
    Otherwise -- no reply, a non-terminal one, or a partial one with no review --
    the completion signals in ``[start, signal_end)`` do (``_request_outcome``),
    a check that did not review reading ``failed``. Also returns whether the
    ambiguity guard is what kept it pending (``RequestOutcome.ambiguous``).
    """
    reply, signal, ambiguous = _request_outcome(
        start, end, signal_end, comments, reviews, checks, adapter, final=True
    )
    if reply == "refused":
        return "pending", False
    if reply != "pending":
        return reply, False
    outcome = "failed" if signal.outcome == "not_reviewed" else signal.outcome
    return outcome, ambiguous


def final_review_outcome(
    comments: Iterable[Mapping[str, Any]],
    reviews: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    *,
    checks: Sequence[CheckEvent] = (),
) -> str:
    """Return the state of the reviewer's final full review on this PR.

    ``"not_required"`` when the adapter has no final review; ``"not_requested"``
    when nobody posted ``final_review_comment`` as a whole comment; otherwise
    ``"finished"`` if any request finished, else the newest request's ``"failed"``
    or ``"pending"``. A request no reply decides is decided by the completion
    signals (``signal_outcome``) in its window, which ends at the next request of
    either kind. Not tied to the head SHA: fixes after the full review are
    re-checked incrementally, through ``review_verdict``.
    """
    return _final_review(comments, reviews, adapter, checks)[0]


def _final_review(
    comments: Iterable[Mapping[str, Any]],
    reviews: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    checks: Sequence[CheckEvent],
) -> tuple[str, bool]:
    """Return ``final_review_outcome`` and whether the ambiguity guard holds it.

    The flag is true only when the outcome is the newest request's ``pending`` and
    ``_signals_ambiguous`` is what kept that request from deciding.
    """
    if adapter.final_review_comment is None:
        return "not_required", False
    ordered = sorted(comments, key=lambda c: c.get("created_at") or "")
    review_list = list(reviews)
    commands = [
        c
        for c in ordered
        if (c.get("body") or "").strip() == adapter.final_review_comment
    ]
    if not commands:
        return "not_requested", False
    starts = [c.get("created_at") or "" for c in commands]
    every_start = request_starts(ordered, adapter)
    outcomes = [
        _classify(
            start,
            end,
            _next_start(every_start, start),
            ordered,
            review_list,
            checks,
            adapter,
        )
        for start, end in zip(starts, [*starts[1:], None])
    ]
    if any(outcome == "finished" for outcome, _ in outcomes):
        return "finished", False
    return outcomes[-1]


def _created(comment: Mapping[str, Any]) -> str:
    return comment.get("created_at") or ""


def is_human(user: Mapping[str, Any] | None, bot_logins: Iterable[str]) -> bool:
    """Return whether ``user`` is a person rather than a bot or a deleted account.

    Parameters
    ----------
    user : Mapping[str, Any] | None
        A REST ``user`` object.
    bot_logins : Iterable[str]
        Reviewer bot logins to treat as non-human, besides any GitHub ``Bot``
        account and any login ending in ``[bot]``.

    Returns
    -------
    bool
        ``True`` for a person.
    """
    if not user:
        return False
    login = user.get("login") or ""
    return bool(
        login
        and user.get("type") != "Bot"
        and not login.endswith("[bot]")
        and login not in set(bot_logins)
    )


def _edited(comment: Mapping[str, Any]) -> str:
    return comment.get("updated_at") or comment.get("created_at") or ""


_ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _iso(moment: datetime) -> str:
    return moment.strftime(_ISO_FORMAT)


def rate_limit_state(
    comments: Iterable[Mapping[str, Any]], adapter: ReviewerAdapter
) -> dict[str, Any]:
    """Return whether the reviewer refused the newest review request for its rate limit.

    The newest request is the newest exact trigger or final-review comment. A refusal
    is a command reply after it matching ``rate_limited_pattern``. ``retry_after`` is
    the reply's time plus the wait it states (``rate_limit_wait_pattern``, minutes);
    when it states none, the edit time of the rate-limit notice plus the wait the
    notice states (only a notice edited at or after the request describes it); else
    the reply's time plus ``rate_limit_default_wait_minutes``. The agent waits until
    then and re-posts the SAME request (``request``); a refusal never calls for a
    different one.

    Parameters
    ----------
    comments : Iterable[Mapping[str, Any]]
        PR issue comments.
    adapter : ReviewerAdapter
        Configured reviewer adapter.

    Returns
    -------
    dict[str, Any]
        ``refused``, ``request`` (``trigger``, ``final`` or ``None``),
        ``replied_at``, ``retry_after`` and ``wait_source`` (``reply``, ``notice``,
        ``default`` or ``None``).
    """
    ordered = sorted(comments, key=_created)
    kinds = {adapter.trigger_comment: "trigger"}
    if adapter.final_review_comment is not None:
        kinds[adapter.final_review_comment] = "final"
    newest = next(
        (c for c in reversed(ordered) if (c.get("body") or "").strip() in kinds), None
    )
    state: dict[str, Any] = {
        "refused": False,
        "request": None,
        "replied_at": None,
        "retry_after": None,
        "wait_source": None,
    }
    if newest is None:
        return state
    state["request"] = kinds[(newest.get("body") or "").strip()]
    limited = adapter.rate_limited_pattern
    if limited is None:
        return state
    refusal = next(
        (
            r
            for r in _replies_between(_created(newest), None, ordered, adapter)
            if limited.search(r.get("body") or "")
        ),
        None,
    )
    if refusal is None:
        return state
    replied = datetime.strptime(_created(refusal), _ISO_FORMAT)
    wait = adapter.rate_limit_wait_pattern
    stated = wait.search(refusal.get("body") or "") if wait is not None else None
    if stated:
        start, minutes, source = replied, int(stated.group(1)), "reply"
    else:
        start, minutes, source = (
            replied,
            adapter.rate_limit_default_wait_minutes or 0,
            "default",
        )
        notice = _rate_limit_notice(ordered, adapter, since=_created(newest))
        if notice is not None:
            start, minutes, source = notice[0], notice[1], "notice"
    state.update(
        refused=True,
        replied_at=_iso(replied),
        retry_after=_iso(start + timedelta(minutes=minutes)),
        wait_source=source,
    )
    return state


def _rate_limit_notice(
    ordered: Sequence[Mapping[str, Any]], adapter: ReviewerAdapter, since: str
) -> tuple[datetime, int] | None:
    """Return ``(edited at, minutes)`` from a rate-limit notice edited since ``since``.

    The reviewer edits one notice comment in place on each refused attempt, so only
    an edit at or after the request describes it; a notice left from an earlier
    attempt doesn't.
    """
    marker, wait = adapter.rate_limit_notice_marker, adapter.rate_limit_wait_pattern
    if marker is None or wait is None:
        return None
    for comment in reversed(ordered):
        body = comment.get("body") or ""
        if (
            ((comment.get("user") or {}).get("login")) in adapter.bot_logins
            and marker in body
            and _edited(comment) >= since
        ):
            match = wait.search(body)
            if match:
                edited = datetime.strptime(_edited(comment), _ISO_FORMAT)
                return edited, int(match.group(1))
    return None


#: Opens the hidden record a local review leaves on the PR (``local_review.py``).
LOCAL_REVIEW_MARKER = "<!-- local-review:v1 "
_LOCAL_RECORD_RE = re.compile(r"<!-- local-review:v1 (\{.*?\}) -->", re.DOTALL)


def local_review_marker(record: Mapping[str, Any]) -> str:
    """Return the hidden marker that records one local review round on the PR.

    Parameters
    ----------
    record : Mapping[str, Any]
        ``reviewer``, ``head``, ``base``, ``round``, ``phase`` and ``findings``.

    Returns
    -------
    str
        An HTML comment the PR renders invisibly.
    """
    return f"{LOCAL_REVIEW_MARKER}{json.dumps(dict(record), sort_keys=True)} -->"


def local_review_records(
    comments: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Return every local review recorded on the PR, oldest first, with its ``at``.

    Parameters
    ----------
    comments : Iterable[Mapping[str, Any]]
        PR issue comments.

    Returns
    -------
    list[dict[str, Any]]
        The parsed records; a malformed marker is skipped.
    """
    records = []
    for comment in sorted(comments, key=_created):
        match = _LOCAL_RECORD_RE.search(comment.get("body") or "")
        if not match:
            continue
        try:
            record = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and isinstance(record.get("head"), str):
            records.append(dict(record, at=_created(comment)))
    return records


def _first_final_at(
    ordered: Sequence[Mapping[str, Any]], adapter: ReviewerAdapter
) -> str | None:
    """Return when the first final-review request the reviewer didn't refuse was made.

    A refused request never ran, so it doesn't start the after-final phase.
    """
    command = adapter.final_review_comment
    if command is None:
        return None
    requests = [
        c
        for c in ordered
        if (c.get("body") or "").strip() in (command, adapter.trigger_comment)
    ]
    limited = adapter.rate_limited_pattern
    for position, comment in enumerate(requests):
        if (comment.get("body") or "").strip() != command:
            continue
        end = _created(requests[position + 1]) if position + 1 < len(requests) else None
        replies = _replies_between(_created(comment), end, ordered, adapter)
        if limited is None or not any(
            limited.search(r.get("body") or "") for r in replies
        ):
            return _created(comment)
    return None


def pr_round_caps(adapter: ReviewerAdapter, caps: RoundCaps) -> RoundCaps:
    """Return the PR incremental caps for this reviewer.

    A reviewer with a local review spends its fix rounds locally, so the PR gets no
    incremental rounds: its one review request is the final full review.

    Parameters
    ----------
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    caps : RoundCaps
        Configured round caps.

    Returns
    -------
    RoundCaps
        ``caps``, with zero PR incremental rounds when ``local_review`` is set.
    """
    if adapter.local_review is None:
        return caps
    return caps._replace(before_final=0, after_final=0)


def change_requests_after(
    reviews: Iterable[Mapping[str, Any]], since: str | None, adapter: ReviewerAdapter
) -> int:
    """Count the human ``CHANGES_REQUESTED`` reviews submitted at or after ``since``.

    Parameters
    ----------
    reviews : Iterable[Mapping[str, Any]]
        PR reviews as returned by the GitHub REST API (``user``, ``state``,
        ``submitted_at``).
    since : str | None
        When the first final-review request was made; ``None`` (no final review
        yet) counts none.
    adapter : ReviewerAdapter
        Configured reviewer adapter, whose ``bot_logins`` are not human.

    Returns
    -------
    int
        How many reviews qualify. A dismissed request reads ``DISMISSED`` and
        doesn't count.
    """
    if since is None:
        return 0
    return sum(
        1
        for r in reviews
        if r.get("state") == "CHANGES_REQUESTED"
        and (r.get("submitted_at") or "") >= since
        and is_human(r.get("user"), adapter.bot_logins)
    )


def local_review_state(
    comments: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    caps: RoundCaps,
    head_sha: str,
    *,
    reviews: Iterable[Mapping[str, Any]],
) -> dict[str, Any]:
    """Budget the PR's local review rounds from their records.

    Rounds before the first final-review request the reviewer didn't refuse, and
    rounds after it, are capped separately (``local_before_final`` /
    ``local_after_final``). Each human ``CHANGES_REQUESTED`` review submitted after
    that request adds ``local_per_change_request`` rounds to the after-final cap:
    the human asked for more fixes, and they are re-checked locally, never with
    another PR review request.

    Parameters
    ----------
    comments : Iterable[Mapping[str, Any]]
        PR issue comments.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    caps : RoundCaps
        Round caps.
    head_sha : str
        The PR's current head.
    reviews : Iterable[Mapping[str, Any]]
        PR reviews as returned by the GitHub REST API.

    Returns
    -------
    dict[str, Any]
        ``{"configured": False}`` with no local review; otherwise ``phase``,
        ``before_final`` ``{used, cap}``, ``after_final`` ``{used, cap,
        from_change_requests}`` (``cap`` includes the change requests' rounds),
        ``allowed``, ``reviewed_head`` and ``head_findings``.
    """
    if adapter.local_review is None:
        return {"configured": False}
    ordered = sorted(comments, key=_created)
    first_final = _first_final_at(ordered, adapter)
    # Another reviewer's rounds (a harness round before a switch of "active") use
    # the same marker; they are neither this reviewer's review nor its budget.
    records = [
        r for r in local_review_records(ordered) if r.get("reviewer") == adapter.key
    ]
    before = sum(1 for r in records if first_final is None or r["at"] < first_final)
    after = len(records) - before
    phase = "after_final" if first_final is not None else "before_final"
    requests = change_requests_after(reviews, first_final, adapter)
    budget = {
        "before_final": {"used": before, "cap": caps.local_before_final},
        "after_final": {
            "used": after,
            "cap": caps.local_after_final + requests * caps.local_per_change_request,
            "from_change_requests": requests,
        },
    }
    current = budget[phase]
    on_head = [r for r in records if r["head"] == head_sha]
    return {
        "configured": True,
        "phase": phase,
        **budget,
        "allowed": current["used"] < current["cap"],
        "reviewed_head": bool(on_head),
        "head_findings": on_head[-1].get("findings") if on_head else None,
    }


#: The labels a harness reviewer's finding may carry (the ones #103 uses).
SEVERITIES = ("blocking", "should-fix", "question", "nit", "follow-up")
_WONT_FIX_RE = re.compile(r"^won't fix:\s*\S")
_FOLLOW_UP_RE = re.compile(r"^follow-up:\s*#\d+\b")
#: Answers whether a marker's author may count: ``writer``, ``not_writer``, or
#: ``unverified`` (the lookup failed, so the marker fails closed).
WriterCheck = Callable[[str], str]


def ACCEPT_ALL(login: str) -> str:
    """Return ``"writer"`` for everyone: the no-filter ``WriterCheck``.

    Test-only: never valid in production, where it would let any commenter's marker
    count. Production code uses ``make_writer_check`` (a real write-access lookup),
    or ``REJECT_ALL`` when no check was supplied.
    """
    return "writer"


def REJECT_ALL(login: str) -> str:
    """Return ``"unverified"`` for everyone: the fail-closed ``WriterCheck``.

    The default wherever a real check was not supplied, so a marker never counts
    by accident.
    """
    return "unverified"


def make_writer_check(
    repo: str, gh: Callable[[Sequence[str]], Any] | None = None
) -> WriterCheck:
    """Return a ``WriterCheck`` backed by GitHub's collaborator-permission API.

    Only the legacy ``permission`` field decides: ``admin`` and ``write`` (which
    GitHub also reports for the ``maintain`` role) are writers; ``triage`` reads as
    ``read``. Any ``gh`` failure (a 404 included) or a malformed response is
    ``"unverified"`` (fail closed); a 200 whose ``permission`` is not admin/write is
    ``"not_writer"``. Answers are cached per login for the life of the returned function.

    Parameters
    ----------
    repo : str
        ``owner/name``.
    gh : Callable[[Sequence[str]], Any] or None, default None
        Runs ``gh`` and returns parsed JSON (the module's ``_gh_json`` when None).

    Returns
    -------
    WriterCheck
        Maps a login to ``"writer"``, ``"not_writer"`` or ``"unverified"``.
    """
    run = gh or _gh_json
    cache: dict[str, str] = {}

    def check(login: str) -> str:
        if login not in cache:
            cache[login] = _lookup_writer(run, repo, login)
        return cache[login]

    return check


def _lookup_writer(gh: Callable[[Sequence[str]], Any], repo: str, login: str) -> str:
    """Return one login's verdict from the permission endpoint, failing closed."""
    try:
        permission = gh(["api", f"repos/{repo}/collaborators/{login}/permission"])[
            "permission"
        ]
    except subprocess.CalledProcessError:
        return "unverified"
    except (json.JSONDecodeError, OSError):
        # Output that isn't JSON, or no runnable gh: a failed lookup, not a refusal.
        return "unverified"
    except (KeyError, TypeError):
        return "unverified"
    return "writer" if permission in ("admin", "write") else "not_writer"


def disposition_kind(text: str) -> str:
    """Classify a finding's disposition.

    Parameters
    ----------
    text : str
        ``fix``, ``won't fix: <reason>`` or ``follow-up: #<issue>``.

    Returns
    -------
    str
        ``"fix"``, ``"wont_fix"`` or ``"follow_up"``.

    Raises
    ------
    ValueError
        For anything else, including a ``won't fix:`` with no reason or a
        ``follow-up:`` that names no issue number.
    """
    if text == "fix":
        return "fix"
    if _WONT_FIX_RE.match(text):
        return "wont_fix"
    if _FOLLOW_UP_RE.match(text):
        return "follow_up"
    raise ValueError(
        f"disposition {text!r} must be `fix`, `won't fix: <reason>` or "
        "`follow-up: #<issue>`"
    )


def validate_findings(raw: Any, *, dispositions: bool = True) -> list[dict[str, Any]]:
    """Validate a recorded round's findings (the fixed finding format).

    Parameters
    ----------
    raw : Any
        The parsed findings JSON: a list of objects.
    dispositions : bool
        ``False`` for a reviewer's own output, before the agent has dispositioned it.

    Returns
    -------
    list[dict[str, Any]]
        The findings, each with exactly ``LOCAL_FINDING_FIELDS``, plus
        ``disposition`` unless ``dispositions`` is false.

    Raises
    ------
    TypeError
        If ``raw`` is not a list or an item is not an object.
    ValueError
        Naming the item index and field that is wrong.
    """
    if not isinstance(raw, list):
        raise TypeError("findings must be a JSON array")
    fields = (*LOCAL_FINDING_FIELDS, *(("disposition",) if dispositions else ()))
    findings = []
    for index, item in enumerate(raw):
        where = f"finding {index}"
        if not isinstance(item, dict):
            raise TypeError(f"{where} must be an object")
        if set(item) != set(fields):
            raise ValueError(
                f"{where} must have exactly the fields {list(fields)}, got "
                f"{sorted(item)}"
            )
        for field in ("path", "title", "body", *fields[len(LOCAL_FINDING_FIELDS) :]):
            if not isinstance(item[field], str) or not item[field].strip():
                raise ValueError(f"{where}.{field} must be a non-empty string")
            if field != "body" and ("\n" in item[field] or "\r" in item[field]):
                raise ValueError(f"{where}.{field} must be a single line")
        if item["severity"] not in SEVERITIES:
            raise ValueError(f"{where}.severity must be one of {list(SEVERITIES)}")
        line = item["line"]
        if line is not None and (
            not isinstance(line, int) or isinstance(line, bool) or line < 1
        ):
            raise ValueError(f"{where}.line must be an integer >= 1 or null")
        if dispositions:
            try:
                disposition_kind(item["disposition"])
            except ValueError as exc:
                raise ValueError(f"{where}.disposition: {exc}") from exc
        findings.append({field: item[field] for field in fields})
    return findings


def _well_formed_round(record: Mapping[str, Any]) -> bool:
    """Whether a record's ``final``, ``findings`` and ``open`` can be trusted.

    A malformed record is not a round (the gate then fails closed with "no final
    round"): ``final`` must be a bool, ``findings`` and ``open`` non-negative ints
    (a bool is not one), and ``open`` can't exceed ``findings``.
    """
    counts = [record.get("findings"), record.get("open")]
    return (
        isinstance(record.get("final"), bool)
        and all(type(n) is int and n >= 0 for n in counts)
        and counts[1] <= counts[0]
    )


def agent_round_records(
    comments: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    writer_check: WriterCheck,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Return the rounds an agent recorded that count, and who couldn't be verified.

    A record counts when its marker parses, names this adapter, is well formed
    (``_well_formed_round``), and its comment's author is a writer per ``writer_check`` (looked up once per login).

    Parameters
    ----------
    comments : Iterable[Mapping[str, Any]]
        PR issue comments.
    adapter : ReviewerAdapter
        The local adapter.
    writer_check : WriterCheck
        Whether a login may record rounds.

    Returns
    -------
    tuple[list[dict[str, Any]], list[str]]
        Counted records oldest first (each with ``at`` and ``author``), and the
        sorted logins whose lookup came back ``"unverified"``.
    """
    verdicts: dict[str, str] = {}
    counted, unverified = [], set()
    for comment in sorted(comments, key=_created):
        match = _LOCAL_RECORD_RE.search(comment.get("body") or "")
        if not match:
            continue
        try:
            record = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if not (
            isinstance(record, dict)
            and isinstance(record.get("head"), str)
            and record.get("reviewer") == adapter.key
            and _well_formed_round(record)
        ):
            continue
        login = str((comment.get("user") or {}).get("login") or "")
        if login not in verdicts:
            verdicts[login] = writer_check(login)
        if verdicts[login] == "writer":
            counted.append(dict(record, at=_created(comment), author=login))
        elif verdicts[login] == "unverified":
            unverified.add(login)
    return counted, sorted(unverified)


def agent_review_state(
    comments: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    caps: RoundCaps,
    head_sha: str,
    *,
    reviews: Iterable[Mapping[str, Any]],
    writer_check: WriterCheck,
) -> dict[str, Any]:
    """Budget a local adapter's agent-run rounds from their counted records.

    The phase is ``after_final`` once a counted final round exists. Only
    incremental rounds are counted against the caps, before and after that first
    final round; a final round is never refused (the gate is head-bound, so a cap
    could strand a PR whose head moved). Each human ``CHANGES_REQUESTED`` review
    after the first final round adds ``local_per_change_request`` incremental
    rounds to the after-final cap.

    Parameters
    ----------
    comments : Iterable[Mapping[str, Any]]
        PR issue comments.
    adapter : ReviewerAdapter
        The local adapter.
    caps : RoundCaps
        Round caps.
    head_sha : str
        The PR's current head.
    reviews : Iterable[Mapping[str, Any]]
        PR reviews as returned by the GitHub REST API.
    writer_check : WriterCheck
        Whether a marker's author may count (required).

    Returns
    -------
    dict[str, Any]
        ``configured``, ``kind``, ``phase``, ``before_final`` ``{used, cap}``,
        ``after_final`` ``{used, cap, from_change_requests}``, ``allowed`` (an
        incremental round may run), ``reviewed_head`` (an incremental round is on
        the head), ``head_final`` (``{round, findings, open, fresh_context, engine}`` of
        the newest counted final round on the head, else ``None``),
        ``final_rounds`` (how many counted final rounds exist) and
        ``unverified_authors``.
    """
    records, unverified = agent_round_records(comments, adapter, writer_check)
    finals = [r for r in records if r.get("final") is True]
    first_final = finals[0]["at"] if finals else None
    incremental = [r for r in records if r.get("final") is not True]
    before = sum(1 for r in incremental if first_final is None or r["at"] < first_final)
    phase = "after_final" if first_final is not None else "before_final"
    requests = change_requests_after(reviews, first_final, adapter)
    budget = {
        "before_final": {"used": before, "cap": caps.local_before_final},
        "after_final": {
            "used": len(incremental) - before,
            "cap": caps.local_after_final + requests * caps.local_per_change_request,
            "from_change_requests": requests,
        },
    }
    current = budget[phase]
    head_finals = [r for r in finals if r["head"] == head_sha]
    newest = head_finals[-1] if head_finals else None
    return {
        "configured": True,
        "kind": "local",
        "phase": phase,
        **budget,
        "allowed": current["used"] < current["cap"],
        "reviewed_head": any(r["head"] == head_sha for r in incremental),
        "head_final": (
            {
                "round": newest.get("round"),
                "findings": newest.get("findings"),
                "open": newest.get("open"),
                "fresh_context": newest.get("fresh_context"),
                "engine": newest.get("engine"),
            }
            if newest
            else None
        ),
        "final_rounds": len(finals),
        "unverified_authors": unverified,
    }


class IncrementalReview(NamedTuple):
    """The reviewer's answer to the newest trigger comment."""

    outcome: str
    requested_at: str | None
    replied_at: str | None


def _verdict_review_since(
    reviews: Iterable[Mapping[str, Any]],
    head_sha: str,
    since: str,
    adapter: ReviewerAdapter,
) -> list[str]:
    """Return when the reviewer posted verdict-bearing reviews of ``head_sha`` since.

    Only a review carrying a verdict counts: an empty or nitpick-only one also holds
    thread replies, so it says nothing about which request it answers.
    """
    return [
        r.get("submitted_at") or ""
        for r in reviews
        if r.get("commit_id") == head_sha
        and ((r.get("user") or {}).get("login")) in adapter.bot_logins
        and _live(r)
        and _is_summary(r.get("body") or "", adapter)
        and (r.get("submitted_at") or "") >= since
    ]


def incremental_review(
    comments: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    reviews: Iterable[Mapping[str, Any]] = (),
    head_sha: str | None = None,
    checks: Sequence[CheckEvent] = (),
) -> IncrementalReview:
    """Classify the reviewer's answer to the newest trigger comment.

    Every reply after the newest trigger counts, so a reply to an earlier trigger
    that lands late is attributed to the newest. The reply is not the only signal:
    it can lag the review by minutes. A verdict-bearing reviewer review on
    ``head_sha`` submitted after the trigger also answers it (``"finished"``, with
    ``replied_at`` that review's time). A verdict-less review does not: the reviewer
    posts those to hold thread replies too.

    When no reply or verdict review decides, the adapter's completion signals do
    (``_request_outcome``, the same decision ``finished_windows`` reads): a
    submitted review or a finished check in the trigger's window is ``"finished"``
    (``replied_at`` its time), a failed check ``"failed"``, a skipped or
    rate-limited one ``"not_completed"``. Another command's unanswered request
    right before the trigger leaves it ``"pending"``. When ``head_sha`` is given,
    only reviews and check events on that commit decide the trigger's own window;
    whether that earlier request was answered is read from every commit.

    Parameters
    ----------
    comments : Iterable[Mapping[str, Any]]
        PR issue comments.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    reviews : Iterable[Mapping[str, Any]]
        PR reviews, to detect a review that landed before its reply moved.
    head_sha : str or None
        Head commit SHA a landed review or check must be on; ``None`` skips that
        check.
    checks : Sequence[CheckEvent]
        The reviewer's check events, from ``check_events``, for the ``check``
        completion signal.

    Returns
    -------
    IncrementalReview
        ``outcome`` is ``"not_tracked"`` (the adapter has no incremental reply
        patterns), ``"not_requested"`` (no trigger comment yet), ``"pending"`` (no
        answer yet), or ``"finished"`` / ``"no_changes"`` / ``"failed"`` /
        ``"not_completed"``; with the request and reply times.
    """
    return _incremental_review(comments, adapter, reviews, head_sha, checks)[0]


def _incremental_review(
    comments: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    reviews: Iterable[Mapping[str, Any]],
    head_sha: str | None,
    checks: Sequence[CheckEvent],
) -> tuple[IncrementalReview, bool]:
    """Return ``incremental_review`` and whether the ambiguity guard holds it.

    The flag is true only for a ``pending`` outcome that ``_signals_ambiguous``
    kept the trigger's signals from deciding.
    """
    patterns = (
        adapter.incremental_review_done_pattern,
        adapter.incremental_review_no_changes_pattern,
        adapter.incremental_review_failed_pattern,
        adapter.incremental_review_partial_pattern,
    )
    if patterns[0] is None:
        return IncrementalReview("not_tracked", None, None), False
    reviews = list(reviews)
    ordered = sorted(comments, key=_created)
    starts = _requests(ordered, adapter.trigger_comment)
    if not starts:
        return IncrementalReview("not_requested", None, None), False
    requested = starts[-1]
    replies = _replies_between(requested, None, ordered, adapter)
    outcomes = ("finished", "no_changes", "failed", "not_completed")
    for outcome, pattern in zip(outcomes, patterns):
        for reply in replies:
            if pattern is not None and pattern.search(reply.get("body") or ""):
                return IncrementalReview(outcome, requested, _created(reply)), False
    if head_sha is not None:
        landed = _verdict_review_since(reviews, head_sha, requested, adapter)
        if landed:
            return IncrementalReview("finished", requested, min(landed)), False
    decided = _request_outcome(
        requested,
        None,
        _next_start(request_starts(ordered, adapter), requested),
        ordered,
        reviews,
        checks,
        adapter,
        final=False,
        own_reviews=(
            None
            if head_sha is None
            else [r for r in reviews if r.get("commit_id") == head_sha]
        ),
        own_checks=(
            None if head_sha is None else [c for c in checks if c.sha == head_sha]
        ),
    )
    signal = decided.signal
    if signal.outcome == "finished":
        return IncrementalReview("finished", requested, signal.at), False
    if signal.outcome == "failed":
        return IncrementalReview("failed", requested, None), False
    if signal.outcome == "not_reviewed":
        return IncrementalReview("not_completed", requested, None), False
    return IncrementalReview("pending", requested, None), decided.ambiguous


class CheckEvent(NamedTuple):
    """One check run or commit status of the reviewer, normalized.

    ``anchor`` is the run's start (else completion) or the status's creation time;
    ``outcome`` is ``finished``, ``failed``, ``not_reviewed``, ``ignored`` or
    ``running``. ``auto_skip`` marks a ``not_reviewed`` one whose text matches the
    spec's ``auto_skip_pattern``: a skip of an automatic review, not of a request.
    """

    sha: str
    source: str
    anchor: str
    completed_at: str | None
    outcome: str
    auto_skip: bool = False


_RUN_OUTCOMES = {
    "SUCCESS": "finished",
    "FAILURE": "failed",
    "TIMED_OUT": "failed",
    "ACTION_REQUIRED": "failed",
    "STARTUP_FAILURE": "failed",
    "SKIPPED": "not_reviewed",
    "CANCELLED": "not_reviewed",
    "STALE": "not_reviewed",
    "NEUTRAL": "ignored",
}

_STATUS_OUTCOMES = {
    "SUCCESS": "finished",
    "PENDING": "running",
    "EXPECTED": "running",
    "ERROR": "failed",
    "FAILURE": "failed",
}


def _nodes(container: Mapping[str, Any] | None, key: str) -> list[Mapping[str, Any]]:
    """Return ``container[key]``, treating a missing or null value as empty."""
    return list((container or {}).get(key) or [])


def _success_outcome(text: str | None, spec: CheckSignalSpec) -> str:
    """Return ``not_reviewed`` when a success's text says it skipped, else finished."""
    return (
        "not_reviewed" if spec.not_reviewed_pattern.search(text or "") else "finished"
    )


def _auto_skip(outcome: str, text: str | None, spec: CheckSignalSpec) -> bool:
    """Return whether a skip's text says it skipped an automatic review.

    Only a ``not_reviewed`` event can be one, so a pattern that also matches a
    finished run's title never hides that review.
    """
    return (
        outcome == "not_reviewed"
        and spec.auto_skip_pattern is not None
        and spec.auto_skip_pattern.search(text or "") is not None
    )


def _run_event(
    sha: str, run: Mapping[str, Any], spec: CheckSignalSpec
) -> CheckEvent | None:
    anchor = run.get("startedAt") or run.get("completedAt")
    if anchor is None:
        return None
    if str(run.get("status") or "").upper() != "COMPLETED":
        outcome = "running"
    else:
        outcome = _RUN_OUTCOMES.get(str(run.get("conclusion") or "").upper(), "ignored")
        if outcome == "finished":
            outcome = _success_outcome(run.get("title"), spec)
    return CheckEvent(
        sha,
        "check_run",
        anchor,
        run.get("completedAt"),
        outcome,
        _auto_skip(outcome, run.get("title"), spec),
    )


def _status_event(
    sha: str, context: Mapping[str, Any], spec: CheckSignalSpec
) -> CheckEvent | None:
    anchor = context.get("createdAt")
    if anchor is None:
        return None
    outcome = _STATUS_OUTCOMES.get(str(context.get("state") or "").upper(), "ignored")
    if outcome == "finished":
        outcome = _success_outcome(context.get("description"), spec)
    return CheckEvent(
        sha,
        "status",
        anchor,
        None,
        outcome,
        _auto_skip(outcome, context.get("description"), spec),
    )


def check_events(
    commits: Iterable[Mapping[str, Any]], adapter: ReviewerAdapter
) -> list[CheckEvent]:
    """Normalize the reviewer's check runs and statuses on commits into events.

    A check run counts when its suite's app slug (or ``slug[bot]``) is one of the
    adapter's bot logins and its name is the configured check name. A status counts
    only when ``status`` is in the spec's sources and its creator is a bot login.
    Enums compare upper-cased; a null ``checkSuites``, ``status`` or ``nodes`` is
    empty. Events dedupe by ``(sha, source, anchor)``.

    Parameters
    ----------
    commits : Iterable[Mapping[str, Any]]
        GraphQL ``Commit`` nodes with ``oid``, ``checkSuites`` and ``status``.
    adapter : ReviewerAdapter
        Configured reviewer adapter.

    Returns
    -------
    list[CheckEvent]
        The events, empty when the adapter has no check signal.
    """
    spec = adapter.completion_signals.check
    if spec is None:
        return []
    events: dict[tuple[str, str, str], CheckEvent] = {}
    for commit in commits:
        sha = commit.get("oid") or ""
        found: list[CheckEvent | None] = []
        if "check_run" in spec.sources:
            for suite in _nodes(commit.get("checkSuites"), "nodes"):
                slug = (suite.get("app") or {}).get("slug")
                if slug is None or not {slug, f"{slug}[bot]"} & adapter.bot_logins:
                    continue
                found.extend(
                    _run_event(sha, run, spec)
                    for run in _nodes(suite.get("checkRuns"), "nodes")
                    if run.get("name") == spec.name
                )
        if "status" in spec.sources:
            found.extend(
                _status_event(sha, context, spec)
                for context in _nodes(commit.get("status"), "contexts")
                if context.get("context") == spec.name
                and (context.get("creator") or {}).get("login") in adapter.bot_logins
            )
        for event in found:
            if event is not None:
                events.setdefault((event.sha, event.source, event.anchor), event)
    return list(events.values())


class SignalResult(NamedTuple):
    """What the completion signals in one request's window say.

    ``outcome`` is ``finished``, ``failed``, ``not_reviewed`` or ``pending``;
    ``at`` is when the deciding signal completed (``None`` while pending).
    """

    outcome: str
    at: str | None


def _request_list(
    comments: Sequence[Mapping[str, Any]], adapter: ReviewerAdapter
) -> list[tuple[str, bool]]:
    """Return ``(created_at, is_final)`` for every review request, oldest first."""
    kinds = {adapter.trigger_comment: False}
    if adapter.final_review_comment is not None:
        kinds[adapter.final_review_comment] = True
    return sorted(
        (_created(c), kinds[body])
        for c in comments
        if (body := (c.get("body") or "").strip()) in kinds
    )


def request_starts(
    comments: Sequence[Mapping[str, Any]], adapter: ReviewerAdapter
) -> list[str]:
    """Return the sorted creation times of every review request of either kind.

    A request is a comment that is exactly the adapter's ``trigger_comment`` or its
    ``final_review_comment``. Each one ends the signal window of the one before.
    """
    return [start for start, _ in _request_list(comments, adapter)]


def _next_start(starts: Sequence[str], start: str) -> str | None:
    """Return the first of the sorted ``starts`` after ``start``, else ``None``."""
    index = bisect.bisect_right(starts, start)
    return starts[index] if index < len(starts) else None


_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def _within(moment: str, start: str, end: str | None) -> bool:
    return start <= moment and (end is None or moment < end)


def _running_at(check: CheckEvent, moment: str) -> bool:
    """Return whether ``check`` had not completed by ``moment``.

    A running check has no end yet; a check run ends at ``completed_at``. A terminal
    status has no completion time, so it ends at its anchor (its creation).
    """
    if check.outcome == "running":
        return True
    return moment <= (check.completed_at or check.anchor)


def _follow_up(
    skip: CheckEvent, cutoff: str, anchored: Sequence[CheckEvent]
) -> CheckEvent | None:
    """Return the earliest run on ``skip``'s commit that started once it ended.

    A run starting in the same second the skip ends counts (timestamps have
    one-second resolution); the skip itself is excluded by its outcome. Only a run
    that did not also skip or end neutral counts; ``None`` when there is none, and
    the skip's cutoff stands.

    There is no time bound after the skip, on purpose: ``anchored`` already ends at
    the next review request, and any later run on the same commit reviewed exactly
    the code that was requested, so its outcome answers the request however late
    it started.
    """
    later = [
        c
        for c in anchored
        if c.sha == skip.sha
        and c.anchor >= cutoff
        and c.outcome not in ("not_reviewed", "ignored")
    ]
    return min(later, key=lambda c: c.anchor) if later else None


def signal_outcome(
    start: str,
    end: str | None,
    reviews: Sequence[Mapping[str, Any]],
    checks: Sequence[CheckEvent],
    adapter: ReviewerAdapter,
) -> SignalResult:
    """Decide one request's window ``[start, end)`` from the completion signals.

    With the ``review`` signal on, a live reviewer review submitted in the window
    whose body has text besides HTML comments and whitespace finished it (a review
    holding only thread replies has none) -- unless a check event on the review's
    commit was anchored before ``start`` and had not completed when the review was
    submitted: that review came from the earlier run still in flight (the request
    just before, or an auto-review on a push), and this request's own signals
    decide instead. Otherwise, with the ``check`` signal on,
    the earliest check event anchored in the window decides: the request's own
    check starts within seconds, so a later one (an auto-review on a push) is other
    activity. A check that started in the window answers this request even when it
    completed after ``end``. When that earliest check ended ``failed``,
    ``not_reviewed`` or ``ignored`` (neutral), it closes the window to reviews:
    only one submitted by its completion (its anchor, for a status) can finish the
    request; a later one is another review's, and the check decides (an ignored
    one leaves the request ``pending``). One exception: when that earliest check is
    ``not_reviewed`` (a skip) and a later check anchored in the window on the
    *same commit* started once it completed and did not also skip, that later run
    is the request's own (something else skipped the head first: the fallback for
    an adapter with no ``auto_skip_pattern``, or a skip it doesn't match). It
    decides instead, and a review on that commit submitted
    while it ran also finishes the request. A ``failed`` or ``ignored`` (neutral)
    check still closes the window, and a run on another commit (a push) never
    reopens it. A rate-limited check that passes with a title matching
    ``not_reviewed_pattern`` is a skip, not a neutral one. A check marked
    ``auto_skip`` (a skip of an automatic review, such as a PR opening's or push's
    when the repo turned automatic reviews off) is left out of every window: it
    neither decides the request, closes the window, nor claims a review as an
    earlier run, so with nothing else the request stays ``pending``.

    Parameters
    ----------
    start : str
        The request comment's creation time.
    end : str or None
        The next request's creation time (either kind); ``None`` for the newest.
    reviews : Sequence[Mapping[str, Any]]
        PR reviews as returned by the GitHub API.
    checks : Sequence[CheckEvent]
        The reviewer's check events, from ``check_events``.
    adapter : ReviewerAdapter
        Configured reviewer adapter; its ``completion_signals`` say which count.

    Returns
    -------
    SignalResult
        ``finished`` (``at`` the review's ``submitted_at`` or the check's
        completion), ``failed`` or ``not_reviewed`` from the check, else
        ``pending`` (a running or ignored check, or no signal yet).
    """
    signals = adapter.completion_signals
    anchored = [
        c
        for c in checks
        if signals.check is not None
        and not c.auto_skip
        and _within(c.anchor, start, end)
    ]
    first = min(anchored, key=lambda c: c.anchor) if anchored else None
    # A check that ended without reviewing (or neutral, ignored) closes the window: a
    # review after it is other activity (an auto-review on a later push).
    cutoff = None
    follow_up = None
    if first is not None and first.outcome in ("failed", "not_reviewed", "ignored"):
        cutoff = first.completed_at or first.anchor
        # Unless a run on the same commit follows a skip: another event can skip the
        # head just before the requested run reviews it (the fallback when the
        # adapter's auto_skip_pattern is unset or doesn't match that skip).
        if first.outcome == "not_reviewed":
            follow_up = _follow_up(first, cutoff, anchored)
    deciding = follow_up or first
    # A run that started before the window and was still going when a review landed
    # (a request just before this one, an auto-review on a push) submitted it.
    earlier = [
        c
        for c in checks
        if signals.check is not None and not c.auto_skip and c.anchor < start
    ]
    if signals.review:
        landed = [
            submitted
            for r in reviews
            if ((r.get("user") or {}).get("login")) in adapter.bot_logins
            and _live(r)
            and _within(submitted := r.get("submitted_at") or "", start, end)
            and (
                cutoff is None
                or submitted <= cutoff
                or (
                    follow_up is not None
                    and r.get("commit_id") == follow_up.sha
                    and follow_up.anchor <= submitted
                    and _running_at(follow_up, submitted)
                )
            )
            and _HTML_COMMENT.sub("", r.get("body") or "").strip()
            and not any(
                c.sha == r.get("commit_id") and _running_at(c, submitted)
                for c in earlier
            )
        ]
        if landed:
            return SignalResult("finished", min(landed))
    if deciding is not None and deciding.outcome in (
        "finished",
        "failed",
        "not_reviewed",
    ):
        return SignalResult(deciding.outcome, deciding.completed_at or deciding.anchor)
    return SignalResult("pending", None)


def _reply_patterns(
    adapter: ReviewerAdapter, *, final: bool
) -> tuple[tuple[str, re.Pattern[str] | None], ...]:
    """Return one path's ``(outcome, reply pattern)`` pairs, in deciding order."""
    if final:
        return (
            ("finished", adapter.final_review_done_pattern),
            ("failed", adapter.final_review_failed_pattern),
            ("not_completed", adapter.final_review_partial_pattern),
        )
    return (
        ("finished", adapter.incremental_review_done_pattern),
        ("no_changes", adapter.incremental_review_no_changes_pattern),
        ("failed", adapter.incremental_review_failed_pattern),
        ("not_completed", adapter.incremental_review_partial_pattern),
    )


def _reply_outcome(
    start: str,
    end: str | None,
    comments: Sequence[Mapping[str, Any]],
    reviews: Sequence[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    *,
    final: bool,
) -> str:
    """Return what one request's replies in ``[start, end)`` decide on their own.

    A full-review request as ``_final_reply_outcome`` reads it; a trigger by the
    first incremental reply pattern any reply matches. ``pending`` when none does.
    """
    if final:
        return _final_reply_outcome(start, end, comments, reviews, adapter)
    replies = _replies_between(start, end, comments, adapter)
    for outcome, pattern in _reply_patterns(adapter, final=False):
        if pattern is not None and any(
            pattern.search(r.get("body") or "") for r in replies
        ):
            return outcome
    return "pending"


def _signals_ambiguous(
    start: str,
    comments: Sequence[Mapping[str, Any]],
    reviews: Sequence[Mapping[str, Any]],
    checks: Sequence[CheckEvent],
    adapter: ReviewerAdapter,
    *,
    final: bool,
) -> bool:
    """Return whether another command may own the signals in this request's window.

    Two cases, either making the request stay ``pending`` rather than credit
    another command's review to it:

    - the request just before it is of the other kind and nothing answers it yet:
      no reply of its own decides it, and no signal in ``[its start, start)``
      does. Its review may still be landing in this window. A same-kind request
      before it never counts, so re-posting the same command breaks the tie.
    - a reply in this request's signal window matches the other path's reply
      patterns: another command is answering inside the window.

    Parameters
    ----------
    start : str
        The request comment's creation time.
    comments : Sequence[Mapping[str, Any]]
        PR issue comments.
    reviews : Sequence[Mapping[str, Any]]
        PR reviews as returned by the GitHub API.
    checks : Sequence[CheckEvent]
        The reviewer's check events, from ``check_events``.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    final : bool
        Whether the request is a full-review request (else a trigger).

    Returns
    -------
    bool
        ``True`` when the window's signals can't be attributed to this request.
    """
    requests = _request_list(comments, adapter)
    signal_end = _next_start([t for t, _ in requests], start)
    other = [p for _, p in _reply_patterns(adapter, final=not final) if p is not None]
    for reply in _replies_between(start, signal_end, comments, adapter):
        if any(p.search(reply.get("body") or "") for p in other):
            return True
    earlier = [(t, kind) for t, kind in requests if t < start]
    if not earlier or earlier[-1][1] == final:
        return False
    before, before_final = earlier[-1]
    same_kind = [t for t, kind in requests if kind == before_final and t > before]
    before_end = same_kind[0] if same_kind else None
    answered = _reply_outcome(
        before, before_end, comments, reviews, adapter, final=before_final
    )
    if answered != "pending":
        return False
    return signal_outcome(before, start, reviews, checks, adapter).outcome == "pending"


class RequestOutcome(NamedTuple):
    """One request's reply outcome, its signal result, and whether the guard held it.

    ``ambiguous`` is true exactly when no reply decided and ``_signals_ambiguous``
    kept the signals from deciding: the request stays pending until re-posted.
    """

    reply: str
    signal: SignalResult
    ambiguous: bool


def _request_outcome(
    start: str,
    end: str | None,
    signal_end: str | None,
    comments: Sequence[Mapping[str, Any]],
    reviews: Sequence[Mapping[str, Any]],
    checks: Sequence[CheckEvent],
    adapter: ReviewerAdapter,
    *,
    final: bool,
    own_reviews: Sequence[Mapping[str, Any]] | None = None,
    own_checks: Sequence[CheckEvent] | None = None,
) -> RequestOutcome:
    """Return one request's reply outcome and what its signals decide.

    The signals decide only when no reply does (``_reply_outcome`` is
    ``pending``) and ``_signals_ambiguous`` is false; otherwise the signal result
    is ``pending``, with ``ambiguous`` set when the guard is what held it. ``_classify``, ``incremental_review`` and ``finished_windows``
    all read this, so a signal window exists exactly when a request finished from
    its signals. The guard always reads every review and check (another request's
    answer may be on another commit); ``own_reviews`` / ``own_checks``, when given,
    narrow only the signals that decide this request's own window.
    """
    reply = _reply_outcome(start, end, comments, reviews, adapter, final=final)
    if reply != "pending":
        return RequestOutcome(reply, SignalResult("pending", None), False)
    if _signals_ambiguous(start, comments, reviews, checks, adapter, final=final):
        return RequestOutcome(reply, SignalResult("pending", None), True)
    signal = signal_outcome(
        start,
        signal_end,
        reviews if own_reviews is None else own_reviews,
        checks if own_checks is None else own_checks,
        adapter,
    )
    return RequestOutcome(reply, signal, False)


def finished_windows(
    comments: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    *,
    reviews: Sequence[Mapping[str, Any]] = (),
    checks: Sequence[CheckEvent] = (),
    review_signal: bool = True,
) -> list[tuple[str, str]]:
    """Return ``(request, reply's last edit)`` for every review request that finished.

    Both trigger and full-review requests count. A review the reviewer posted inside
    one of these windows is part of a review that ran to completion. A window also
    ends at the next request of either kind: a late edit to one request's reply must
    not vouch for reviews posted while a later request ran (and maybe failed).

    A request no reply decides, that the completion signals finished with no other
    command in the way (``_request_outcome``), gets ``(request, completion time)``
    instead, capped at the next request of either kind.

    Parameters
    ----------
    comments : Iterable[Mapping[str, Any]]
        PR issue comments.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    reviews : Sequence[Mapping[str, Any]]
        PR reviews, for the ``review`` completion signal.
    checks : Sequence[CheckEvent]
        The reviewer's check events, for the ``check`` completion signal.
    review_signal : bool
        ``False`` computes the windows as if the adapter's ``review`` completion
        signal were off: only replies and check events open one. Those are the
        windows that may vouch for a ``pass``, since a review can't vouch for
        itself.

    Returns
    -------
    list[tuple[str, str]]
        ``(request time, end time)`` pairs, the end being the done reply's last
        edit (or the signal's completion) or the next request, whichever is earlier.
    """
    if not review_signal and adapter.completion_signals.review:
        adapter = adapter._replace(
            completion_signals=adapter.completion_signals._replace(review=False)
        )
    ordered = sorted(comments, key=_created)
    commands = [
        (command, done)
        for command, done in (
            (adapter.trigger_comment, adapter.incremental_review_done_pattern),
            (adapter.final_review_comment, adapter.final_review_done_pattern),
        )
        if command is not None and done is not None
    ]
    every_start = sorted(
        t for command, _ in commands for t in _requests(ordered, command)
    )
    any_start = request_starts(ordered, adapter)
    windows: list[tuple[str, str]] = []
    for command, done in commands:
        starts = _requests(ordered, command)
        for start, end in zip(starts, [*starts[1:], None]):
            later = [t for t in every_start if t > start]
            replied = False
            for reply in _replies_between(start, end, ordered, adapter):
                if done.search(reply.get("body") or ""):
                    replied = True
                    windows.append((start, min([_edited(reply), *later[:1]])))
            if replied:
                continue
            signal_end = _next_start(any_start, start)
            signal = _request_outcome(
                start,
                end,
                signal_end,
                ordered,
                reviews,
                checks,
                adapter,
                final=command == adapter.final_review_comment,
            ).signal
            if signal.outcome == "finished" and signal.at is not None:
                capped = signal.at if signal_end is None else min(signal.at, signal_end)
                windows.append((start, capped))
    return windows


class CarrySource(NamedTuple):
    """The reviewed commit whose verdict a head may inherit."""

    sha: str
    verdict: str
    finding_count: int
    # The commit's earliest live reviewer review: the base it saw is the base then.
    reviewed_at: str


def carry_source(
    reviews: Sequence[Mapping[str, Any]],
    head_sha: str,
    adapter: ReviewerAdapter,
    windows: Sequence[tuple[str, str]],
    before: str | None = None,
    comment_counts: Mapping[int, int] | None = None,
) -> CarrySource | None:
    """Return the newest reviewed commit other than the head that has a verdict.

    Only the newest counts as a source: an older commit's verdict never stands in
    for a newer review. A commit whose reviews carry no verdict (e.g. its review
    failed after thread-reply reviews) is skipped.

    Parameters
    ----------
    reviews : Sequence[Mapping[str, Any]]
        PR reviews as returned by the GitHub API.
    head_sha : str
        Current head SHA, excluded as a source.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    windows : Sequence[tuple[str, str]]
        The finished windows allowed to vouch for a pass: ``collect_state`` passes
        those from ``finished_windows(..., review_signal=False)``, so a review
        can't vouch for itself.
    before : str or None
        Only consider reviews submitted at or before this timestamp.
    comment_counts : Mapping[int, int] or None
        Top-level review comments per review id, passed to ``review_verdict``.

    Returns
    -------
    CarrySource or None
        The newest reviewed commit carrying a verdict, or ``None``.
    """
    earlier = sorted(
        (
            r
            for r in reviews
            if ((r.get("user") or {}).get("login")) in adapter.bot_logins
            and _live(r)
            and r.get("commit_id") not in (None, head_sha)
            and (before is None or (r.get("submitted_at") or "") <= before)
        ),
        key=lambda r: r.get("submitted_at") or "",
        reverse=True,
    )
    seen: set[str] = set()
    for review in earlier:
        sha = review["commit_id"]
        if sha in seen:
            continue
        seen.add(sha)
        verdict, count = review_verdict(reviews, sha, adapter, windows, comment_counts)
        if verdict != "none":
            reviewed_at = min(
                r.get("submitted_at") or "" for r in earlier if r["commit_id"] == sha
            )
            return CarrySource(sha, verdict, count, reviewed_at)
    return None


# The numbers in a hunk header move with the base; the change under them doesn't.
_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@", re.MULTILINE)
# GitHub's compare API lists at most 300 files, so a list that long may be cut off.
_COMPARE_FILE_CAP = 300

#: The most size-omitted patches one compare may resolve by blob pair. Each costs
#: one contents call, and the review gate's sweep runs on every open PR, so a
#: compare with more of them than this is not vouched for (no carry).
_OMITTED_PATCH_LOOKUP_CAP = 20

#: ``(path, ref) -> blob SHA`` of ``path`` at commit ``ref``, or ``None`` when unknown.
BaseBlob = Callable[[str, str], "str | None"]


def patch_fingerprint(compare: Any, base_blob: BaseBlob | None = None) -> str | None:
    """Hash the diff in one compare response, ignoring hunk line numbers.

    Two commits with the same fingerprint make the same change to the same files,
    wherever their bases put it -- ``git patch-id``'s rule. A file with no patch and
    no changed lines (a binary, or a rename with no edits) counts by its blob SHA.

    A text file whose patch GitHub left out for size counts by its blob PAIR when
    ``base_blob`` is given: its blob at the compare's merge base and at the head.
    The same pair is the same change, exactly, so one very large file doesn't block
    every carry.

    Parameters
    ----------
    compare : Any
        GitHub compare API response.
    base_blob : BaseBlob or None
        Looks up a file's blob SHA at a commit, to fingerprint size-omitted patches.

    Returns
    -------
    str or None
        The fingerprint; ``None`` when the response can't vouch for the whole
        diff: a list at GitHub's 300-file cap, a payload of any other shape, or a
        size-omitted patch whose blob pair can't be read (no ``base_blob``, an
        unknown base blob, no merge base, a removed or copied file, or more than
        ``_OMITTED_PATCH_LOOKUP_CAP`` such files).
    """
    files = compare.get("files") if isinstance(compare, Mapping) else None
    if (
        not isinstance(files, list)
        or len(files) >= _COMPARE_FILE_CAP
        or not all(isinstance(f, Mapping) for f in files)
    ):
        return None
    omitted = [f for f in files if _patch_omitted_for_size(f)]
    if omitted and (base_blob is None or len(omitted) > _OMITTED_PATCH_LOOKUP_CAP):
        return None
    merge_base = _merge_base_sha(compare)
    digest = hashlib.sha256()
    for entry in sorted(files, key=lambda f: str(f.get("filename") or "")):
        if not _patch_omitted_for_size(entry):
            body = _file_body(entry)
        elif base_blob is not None:  # always set here: checked above
            body = _omitted_body(entry, merge_base, base_blob)
        else:
            body = None
        if body is None:
            return None
        for part in (
            entry["status"],
            entry.get("previous_filename"),
            entry["filename"],
            body,
        ):
            digest.update(str(part or "").encode())
            digest.update(b"\0")
    return digest.hexdigest()


def _patch_omitted_for_size(entry: Mapping[str, Any]) -> bool:
    """Return whether GitHub left a text file's patch out (no patch, lines changed)."""
    changes = entry.get("changes")
    return (
        entry.get("patch") is None
        and isinstance(changes, int)
        and not isinstance(changes, bool)
        and changes > 0
    )


def _merge_base_sha(compare: Mapping[str, Any]) -> str | None:
    """Return the compare's merge-base commit SHA, or ``None`` when it is missing."""
    commit = compare.get("merge_base_commit")
    sha = commit.get("sha") if isinstance(commit, Mapping) else None
    return sha if isinstance(sha, str) and sha else None


def _omitted_body(
    entry: Mapping[str, Any], merge_base: str | None, base_blob: BaseBlob
) -> str | None:
    """Return a size-omitted file's blob pair, or ``None`` if it can't be read.

    The head-side blob is the entry's own ``sha``. The base-side blob is read at the
    merge base: from the old path for a rename, and none at all for an added file.
    A removed, copied or otherwise-shaped entry is ``None`` (not vouched for).
    """
    status, head = entry.get("status"), entry.get("sha")
    if (
        not isinstance(head, str)
        or not head
        or not isinstance(entry.get("filename"), str)
    ):
        return None
    if status == "added":
        return f"omitted-patch none -> {head}"
    if status == "modified":
        path = entry["filename"]
    elif status == "renamed" and isinstance(entry.get("previous_filename"), str):
        path = entry["previous_filename"]
    else:
        return None
    if merge_base is None:
        return None
    base = base_blob(path, merge_base)
    if not isinstance(base, str) or not base:
        return None
    return f"omitted-patch {base} -> {head}"


def _file_body(entry: Mapping[str, Any]) -> str | None:
    """Return what one compare file entry contributes, or ``None`` if it can't vouch.

    A text change is its patch with hunk numbers removed. A file with no patch must
    show zero changed lines and a blob SHA (a binary, or a rename with no edits);
    anything else -- a patch GitHub left out for size, a missing name or status --
    is ``None``, so two incomplete entries can never fingerprint alike.
    """
    for field in ("filename", "status"):
        if not isinstance(entry.get(field), str) or not entry[field]:
            return None
    patch = entry.get("patch")
    if isinstance(patch, str):
        return _HUNK_HEADER.sub("@@", patch)
    changes, sha = entry.get("changes"), entry.get("sha")
    if (
        patch is not None
        or isinstance(changes, bool)
        or changes != 0
        or not isinstance(sha, str)
        or not sha
    ):
        return None
    return f"blob {sha}"


def base_at_review(
    events: Iterable[Any],
    reviewed_at: str,
    current_base: str,
    *,
    complete: bool,
) -> str | None:
    """Return a commit on the base lineage the PR had at ``reviewed_at``.

    The first base event at or after the review decides. A force-push gives the tip
    it replaced, which fast-forward pushes since the review only extended, so its
    merge-base with the reviewed commit is the base that review saw. No later event
    gives ``current_base``. A retarget (``BaseRefChangedEvent``) records no commit,
    so the base is unknown, and so is a node GraphQL couldn't resolve (it may be a
    retarget). When older events may be missing, the events must reach back past
    the review to be trusted.

    Parameters
    ----------
    events : Iterable[Any]
        Base-ref timeline events of the PR (GraphQL nodes; an unresolved one is
        ``null``).
    reviewed_at : str
        Timestamp of the review.
    current_base : str
        The PR's current base commit.
    complete : bool
        Whether ``events`` is the PR's full event history.

    Returns
    -------
    str or None
        A commit on the base lineage at ``reviewed_at``, or ``None`` when unknown.
    """
    listed = list(events)
    if not all(isinstance(e, Mapping) for e in listed):
        return None
    ordered = sorted(listed, key=lambda e: e.get("createdAt") or "")
    if not complete and (
        not ordered or (ordered[0].get("createdAt") or "") >= reviewed_at
    ):
        return None
    for event in ordered:
        if (event.get("createdAt") or "") < reviewed_at:
            continue
        if event.get("__typename") != "BaseRefForcePushedEvent":
            return None
        oid = (event.get("beforeCommit") or {}).get("oid")
        return oid if isinstance(oid, str) and oid else None
    return current_base


def round_budget(
    comments: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    caps: RoundCaps,
    *,
    free_no_changes: bool = True,
) -> dict[str, Any]:
    """Count the incremental rounds already requested on this PR against the caps.

    A round is one trigger comment (the exact ``trigger_comment``) that the reviewer
    did not answer with "failed" or "no changes" ("not completed" still counts: the
    review often posted), nor refuse for its rate limit (``rate_limited_pattern``;
    a refused final-review request doesn't start the after-final phase either).
    Rounds before the first final-review request and rounds after it are budgeted
    separately, split by position in the comment stream. A reviewer with no final
    review gets one budget of both caps combined.

    Parameters
    ----------
    comments : Iterable[Mapping[str, Any]]
        PR issue comments.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    caps : RoundCaps
        Round caps to budget against (``pr_round_caps`` for the live PR).
    free_no_changes : bool
        Whether a "no changes" answer leaves the round uncounted. ``False`` counts
        it: with no verdict to carry, re-posting would get the same answer forever,
        so the budget must bound it.

    Returns
    -------
    dict[str, Any]
        ``phase``; ``incremental_before_final`` / ``incremental_after_final`` as
        ``{"used": int, "cap": int}``; ``trigger_allowed`` (another trigger fits in
        the current phase); ``final_review_due`` (the before-final budget is spent,
        so the next review is the final full review); and ``max_fix_iterations``,
        the fix loop's outer limit, passed through so the skills read it from here.
    """
    ordered = sorted(comments, key=_created)

    def _is(comment: Mapping[str, Any], command: str | None) -> bool:
        return command is not None and (comment.get("body") or "").strip() == command

    requests = [
        i
        for i, c in enumerate(ordered)
        if _is(c, adapter.trigger_comment) or _is(c, adapter.final_review_comment)
    ]

    def _window(position: int) -> list[Mapping[str, Any]]:
        """Return the reviewer's replies to one request, up to the next request."""
        end = (
            _created(ordered[requests[position + 1]])
            if position + 1 < len(requests)
            else None
        )
        return _replies_between(
            _created(ordered[requests[position]]), end, ordered, adapter
        )

    # A request refused for the rate limit never ran. It spends no round, and a
    # refused final request doesn't start the after-final phase -- or one refusal
    # would make the final review "due" and invite a second refused request.
    limited = adapter.rate_limited_pattern
    refused = {
        requests[position]
        for position in range(len(requests))
        if limited is not None
        and any(limited.search(r.get("body") or "") for r in _window(position))
    }
    first_final = next(
        (
            i
            for i in requests
            if i not in refused and _is(ordered[i], adapter.final_review_comment)
        ),
        None,
    )
    # Only an outright failure is not a round. "Not completed" often means just the
    # summary failed while the review itself posted, so it counts; its retry is
    # governed by ``trigger_allowed`` like any other trigger.
    failed = adapter.incremental_review_failed_pattern
    no_changes = adapter.incremental_review_no_changes_pattern
    before_used = after_used = 0
    for position, i in enumerate(requests):
        if i in refused or not _is(ordered[i], adapter.trigger_comment):
            continue
        # A request the reviewer answered "failed" is not a round: re-posting it must
        # not spend the budget. Nor is one answered "no files to review": the head's
        # verdict carried from the commit before it.
        replies = _window(position)
        if any(
            pattern is not None and pattern.search(r.get("body") or "")
            for r in replies
            for pattern in (failed, no_changes if free_no_changes else None)
        ):
            continue
        # Partition by position, not timestamp: a trigger that ties with the final
        # request must land in exactly one phase.
        if first_final is None or i < first_final:
            before_used += 1
        else:
            after_used += 1
    if adapter.final_review_comment is None:
        before = {"used": before_used, "cap": caps.before_final + caps.after_final}
        after = {"used": 0, "cap": 0}
        phase = "before_final"
    else:
        before = {"used": before_used, "cap": caps.before_final}
        after = {"used": after_used, "cap": caps.after_final}
        phase = "after_final" if first_final is not None else "before_final"
    current = after if phase == "after_final" else before
    return {
        "phase": phase,
        "incremental_before_final": before,
        "incremental_after_final": after,
        "trigger_allowed": current["used"] < current["cap"],
        "final_review_due": (
            adapter.final_review_comment is not None
            and phase == "before_final"
            and before["used"] >= before["cap"]
        ),
        "max_fix_iterations": caps.fix_iterations,
    }


def _comment_as_review(comment: Mapping[str, Any]) -> dict[str, Any]:
    """Shape an issue-comment like a review so ``review_verdict`` can judge it.

    A summary comment is edited in place, so ``updated_at`` is its recency (kept as
    ``submitted_at``) and ``created_at`` is when it first stood; it carries no
    ``commit_id`` -- the adapter's ``reviewed_sha_pattern`` must say which head it
    covers.
    """
    return {
        "id": comment.get("id"),
        "body": comment.get("body"),
        "user": comment.get("user"),
        "commit_id": None,
        "created_at": comment.get("created_at"),
        "submitted_at": comment.get("updated_at") or comment.get("created_at"),
    }


def _gh_json(args: Sequence[str]) -> Any:
    """Run ``gh`` and parse its JSON; ``--paginate`` pages of arrays are flattened.

    Recent ``gh`` merges array pages into one array, but a ``gh`` that prints one
    array per page must not break the parse.
    """
    out = subprocess.run(  # nosec B603 B607 -- fixed gh argv, no shell
        ["gh", *args], check=True, capture_output=True, text=True
    ).stdout
    decoder, docs, i = json.JSONDecoder(), [], 0
    while i < len(out):
        if out[i].isspace():
            i += 1
            continue
        doc, i = decoder.raw_decode(out, i)
        docs.append(doc)
    if not docs:
        return None
    if len(docs) > 1 and all(isinstance(d, list) for d in docs):
        return [item for page in docs for item in page]
    return docs[0] if len(docs) == 1 else docs


def _compare(repo: str, base: str, head: str) -> Any:
    """Return GitHub's compare of ``base...head``.

    ``per_page=1`` pages the commit list only; page one always lists every file.
    """
    return _gh_json(["api", f"repos/{repo}/compare/{base}...{head}?per_page=1"])


def _blob_at(repo: str, path: str, ref: str) -> str | None:
    """Return ``path``'s blob SHA at commit ``ref`` from the contents API.

    A directory listing, or any payload without a file ``sha``, is ``None``. A
    missing path makes ``gh`` fail, which the caller treats as "no carry".
    """
    payload = _gh_json(
        ["api", f"repos/{repo}/contents/{quote(path, safe='/')}?ref={ref}"]
    )
    if not isinstance(payload, Mapping) or payload.get("type") != "file":
        return None
    sha = payload.get("sha")
    return sha if isinstance(sha, str) and sha else None


def _same_patch_carry(repo: str, pr: int, head_sha: str, source: CarrySource) -> bool:
    """Return whether the head's own diff is the same patch ``source`` was reviewed on.

    The head's own diff is from the PR's current base; the source's is from the base
    the PR had when it was reviewed (``base_at_review``). Any doubt -- a missing
    field, a payload of the wrong shape, an unknown base, an incomplete compare, a
    ``gh`` error or output that isn't JSON -- is ``False``: the head then needs a
    review of its own.

    Parameters
    ----------
    repo : str
        Repository as ``owner/name``.
    pr : int
        Pull request number.
    head_sha : str
        The PR's current head.
    source : CarrySource
        The reviewed commit whose verdict the head would inherit.

    Returns
    -------
    bool
        Whether both diffs fingerprint alike.
    """
    owner, name = repo.split("/", 1)
    try:
        graph = _gh_json(
            [
                "api",
                "graphql",
                "-f",
                f"query={_BASE_EVENTS_QUERY}",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"pr={pr}",
            ]
        )
        pull: Any = graph
        for key in ("data", "repository", "pullRequest"):
            pull = pull.get(key) if isinstance(pull, Mapping) else None
        if not isinstance(pull, Mapping):
            return False
        current = pull.get("baseRefOid")
        timeline = pull.get("timelineItems")
        nodes = timeline.get("nodes") if isinstance(timeline, Mapping) else None
        if not isinstance(current, str) or not current or not isinstance(nodes, list):
            return False
        page = timeline.get("pageInfo") if isinstance(timeline, Mapping) else None
        has_previous = (
            page.get("hasPreviousPage") if isinstance(page, Mapping) else None
        )
        # An unknown page state is not a complete timeline.
        if not isinstance(has_previous, bool):
            return False
        base = base_at_review(
            nodes, source.reviewed_at, current, complete=not has_previous
        )
        if base is None:
            return False

        def blob(path: str, ref: str) -> str | None:
            return _blob_at(repo, path, ref)

        head_print = patch_fingerprint(_compare(repo, current, head_sha), blob)
        if head_print is None:
            return False
        return head_print == patch_fingerprint(_compare(repo, base, source.sha), blob)
    except (subprocess.CalledProcessError, ValueError):
        return False


# The PR commits the checks query reads on its commits page; an older commit a
# review or summary names gets its own alias instead.
_CHECKED_COMMITS = 30

_CHECKS_QUERY_HEAD = (
    """
query($owner:String!, $name:String!, $pr:Int!, $checkName:String!) {
  repository(owner:$owner, name:$name) {
    pullRequest(number:$pr) {
      commits(last: """
    + str(_CHECKED_COMMITS)
    + """) { nodes { commit { ...CheckData } } }
    }
"""
)

# GraphQL cost is ~(1 + commits + suites + runs connections) / 100 points, each
# counted at its page size: 30 commits x 5 suites x 5 runs plus 50 aliases is ~5
# points of the gate token's 1,000/hour, so keep these sizes and the filters small.
# ``last`` reads the newest suites and runs; ``checkType: ALL`` keeps every run (a
# re-run too), where the default would return only the latest.
_CHECKS_FRAGMENT = """
fragment CheckData on Commit {
  oid
  checkSuites(last: 5, filterBy: {checkName: $checkName}) {
    nodes {
      app { slug }
      checkRuns(last: 5, filterBy: {checkName: $checkName, checkType: ALL}) {
        nodes { name status conclusion startedAt completedAt title }
      }
    }
  }
"""

_STATUS_FIELDS = """
  status { contexts { context state description createdAt creator { login } } }
"""

_FULL_SHA = re.compile(r"[0-9a-fA-F]{40}")
# GitHub refuses the checks query this way when the token lacks ``checks: read``
# (``FORBIDDEN`` is the GraphQL error type gh prints for it).
_CHECKS_REFUSED = re.compile(
    r"Resource not accessible by integration|HTTP 403|\bFORBIDDEN\b"
)
_MAX_EXTRA_SHAS = 50
_CHECKS_REMEDY = (
    "Add `checks: read` to the permissions of .github/workflows/review-gate.yml "
    "so the gate can read the reviewer's check runs."
)


def fetch_check_events(
    repo: str, pr: int, adapter: ReviewerAdapter, extra_shas: Iterable[str]
) -> tuple[list[CheckEvent], dict[str, Any]]:
    """Fetch the reviewer's check runs (and statuses) from GitHub as events.

    One GraphQL call reads the PR's last 30 commits plus one ``object(oid:)`` alias
    per extra SHA (full SHAs only, deduped, at most 50, in the order given -- pass
    the newest first). A token without ``checks: read`` is refused by GitHub; that
    refusal (and only that) degrades to no events and an ``unavailable`` signal, so
    the review signal and the reply patterns still decide.

    Parameters
    ----------
    repo : str
        Repository as ``owner/name``.
    pr : int
        Pull request number.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    extra_shas : Iterable[str]
        Commits beyond the PR's last 30 that a review or summary names.

    Returns
    -------
    tuple[list[CheckEvent], dict[str, Any]]
        The events and the ``check_signal`` report: ``{"state": "off"}`` when the
        adapter has no check signal (no call is made), ``{"state": "available"}``,
        or ``{"state": "unavailable", "error": ..., "remedy": ...}``.

    Raises
    ------
    subprocess.CalledProcessError
        ``gh`` failed for any reason other than the permission refusal.
    """
    spec = adapter.completion_signals.check
    if spec is None:
        return [], {"state": "off"}
    owner, name = repo.split("/", 1)
    extras = list(
        dict.fromkeys(s.lower() for s in extra_shas if _FULL_SHA.fullmatch(s))
    )[:_MAX_EXTRA_SHAS]
    aliases = "".join(
        f'    x{i}: object(oid: "{sha}") {{ ... on Commit {{ ...CheckData }} }}\n'
        for i, sha in enumerate(extras)
    )
    fragment = _CHECKS_FRAGMENT + (_STATUS_FIELDS if "status" in spec.sources else "")
    query = f"{_CHECKS_QUERY_HEAD}{aliases}  }}\n}}\n{fragment}}}\n"
    try:
        graph = _gh_json(
            [
                "api",
                "graphql",
                "-f",
                f"query={query}",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"pr={pr}",
                "-f",
                f"checkName={spec.name}",
            ]
        )
    except subprocess.CalledProcessError as exc:
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        if not _CHECKS_REFUSED.search(stderr):
            raise
        error = stderr.strip().splitlines()[0] if stderr.strip() else ""
        return [], {"state": "unavailable", "error": error, "remedy": _CHECKS_REMEDY}
    repository = ((graph or {}).get("data") or {}).get("repository") or {}
    pull = repository.get("pullRequest") or {}
    commits = [node.get("commit") for node in _nodes(pull.get("commits"), "nodes")] + [
        value for key, value in repository.items() if key != "pullRequest"
    ]
    return check_events([c for c in commits if c], adapter), {"state": "available"}


def _check_shas(
    reviews: Iterable[Mapping[str, Any]],
    adapter: ReviewerAdapter,
    known: Iterable[str],
) -> list[str]:
    """Return the commits a bot review or summary names that need their own query.

    Newest review first; ``known`` (the PR's last ``_CHECKED_COMMITS`` commits,
    already queried) are left out so a SHA is never fetched twice.
    """
    skip = set(known)
    named: list[str] = []
    bot_reviews = sorted(
        (
            r
            for r in reviews
            if (r.get("user") or {}).get("login") in adapter.bot_logins
        ),
        key=lambda r: r.get("submitted_at") or "",
        reverse=True,
    )
    for review in bot_reviews:
        named += [
            review.get("commit_id") or "",
            _reviewed_sha(review.get("body") or "", adapter) or "",
        ]
    return [s for s in dict.fromkeys(named) if s and s not in skip]


def _graphql_pages(value: Any) -> list[Any]:
    """Return a ``--paginate`` GraphQL read as a list of its pages."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def collect_local_state(
    repo: str,
    pr: int,
    adapter: ReviewerAdapter,
    caps: RoundCaps = DEFAULT_ROUND_CAPS,
    *,
    gh: Callable[[Sequence[str]], Any] = _gh_json,
    writer_check: WriterCheck,
) -> dict[str, Any]:
    """Return the reviewer state for a local adapter without any GraphQL.

    The verdict comes from the newest counted final round on the PR's head
    (``agent_review_state``'s ``head_final``): ``pass`` when it left nothing open,
    ``findings`` when it left some, ``none`` without one. A local adapter has no
    threads, triggers or rate limit, so those keys hold their empty values.

    Parameters
    ----------
    repo : str
        Repository as ``owner/name``.
    pr : int
        Pull request number.
    adapter : ReviewerAdapter
        The local adapter.
    caps : RoundCaps
        Round caps for the local rounds.
    gh : Callable[[Sequence[str]], Any]
        Runs ``gh`` and returns its parsed JSON.
    writer_check : WriterCheck
        Whether a marker's author may count (required).

    Returns
    -------
    dict[str, Any]
        The reviewer state, in the shape ``collect_state`` returns.
    """
    pull = gh(
        [
            "pr",
            "view",
            str(pr),
            "--repo",
            repo,
            "--json",
            "headRefOid,baseRefName,mergeStateStatus",
        ]
    )
    comments = gh(["api", f"repos/{repo}/issues/{pr}/comments", "--paginate"]) or []
    reviews = gh(["api", f"repos/{repo}/pulls/{pr}/reviews", "--paginate"]) or []
    head_sha = pull["headRefOid"]
    local = agent_review_state(
        comments, adapter, caps, head_sha, reviews=reviews, writer_check=writer_check
    )
    head_final = local["head_final"]
    if head_final is None:
        verdict = "none"
    else:
        verdict = "findings" if head_final["open"] > 0 else "pass"
    return {
        "head_sha": head_sha,
        "merge_state_status": pull["mergeStateStatus"],
        "base_ref": pull.get("baseRefName"),
        "reviewer": adapter.key,
        "reviewer_name": adapter.display_name,
        "check_name": "",
        "notes": adapter.notes_file,
        "trigger_comment": "",
        "verdict": verdict,
        "open_findings": [],
        "unthreaded_findings": [],
        "unindexed_threads": 0,
        "unresolved_thread_total": 0,
        "needs_trigger": False,
        "review_running": False,
        "final_review_comment": None,
        "final_review_outcome": "not_requested" if head_final is None else "finished",
        "needs_final_review": head_final is None,
        "rate_limit": {
            "refused": False,
            "request": None,
            "replied_at": None,
            "retry_after": None,
            "wait_source": None,
        },
        "local_review": local,
        "round_budget": None,
    }


def collect_state(
    repo: str,
    pr: int,
    adapter: ReviewerAdapter,
    caps: RoundCaps = DEFAULT_ROUND_CAPS,
) -> dict[str, Any]:
    """Fetch one PR's reviews, threads and comments and return the reviewer state.

    Parameters
    ----------
    repo : str
        Repository as ``owner/name``.
    pr : int
        Pull request number.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    caps : RoundCaps
        Round caps (``review_rounds`` in the config) for the PR's round budget and
        its local review rounds.

    Returns
    -------
    dict[str, Any]
        The reviewer state agents and ``review_gate.py`` act on.
    """
    if adapter.kind == "local":
        # Passed at call time so the module's ``_gh_json`` is what runs.
        return collect_local_state(
            repo,
            pr,
            adapter,
            caps,
            gh=_gh_json,
            writer_check=make_writer_check(repo, gh=_gh_json),
        )
    owner, name = repo.split("/", 1)
    graph = _gh_json(
        [
            "api",
            "graphql",
            "--paginate",
            "-f",
            f"query={_THREADS_QUERY}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"pr={pr}",
        ]
    )
    pages = _graphql_pages(graph)
    # Everything but the threads is read from page one: later pages repeat it.
    pull = pages[0]["data"]["repository"]["pullRequest"]
    head_sha = pull["headRefOid"]
    commit_nodes = (pull.get("commits") or {}).get("nodes") or []
    committed_at = (
        ((commit_nodes[-1] or {}).get("commit") or {}).get("committedDate") or ""
        if commit_nodes
        else ""
    )
    connections = (
        page["data"]["repository"]["pullRequest"]["reviewThreads"] for page in pages
    )
    threads = [node for conn in connections for node in conn["nodes"]]
    raw_reviews = (
        _gh_json(["api", f"repos/{repo}/pulls/{pr}/reviews", "--paginate"]) or []
    )
    # Always read the issue comments: trigger comments are issue comments, and the
    # incremental outcome counts them for every reviewer.
    comments: list[Any] = (
        _gh_json(["api", f"repos/{repo}/issues/{pr}/comments", "--paginate"]) or []
    )
    # The reviews' own comments: complete when a review is submitted, while the
    # thread index above can lag it by seconds.
    review_comments: list[Any] = (
        _gh_json(["api", f"repos/{repo}/pulls/{pr}/comments", "--paginate"]) or []
    )
    commented = review_comment_counts(review_comments)
    reviews = list(raw_reviews)
    if adapter.summary_in_issue_comments:
        # Some reviewers post a clean re-review as an empty review and keep the
        # verdict in an issue-comment they edit in place (see the adapter notes).
        reviews += [_comment_as_review(c) for c in comments]
    # When did the head reach the PR? committedDate is the commit's time, not the
    # push's: a commit made, then a trigger posted, then the push, would read as
    # "requested after the head". The head's first commit status is posted after the
    # push (the review gate posts one on every push), so the later of the two bounds
    # it. Only a reviewer whose replies are tracked needs it. On the gate's first
    # read of a new head there is no status yet, so the commit time alone would
    # place an earlier trigger on the head; with none, timing can't place the
    # request and only a verdict review of the head can (below).
    first_status = ""
    no_head_status = False
    if adapter.incremental_review_done_pattern is not None:
        statuses = (
            _gh_json(["api", f"repos/{repo}/commits/{head_sha}/statuses", "--paginate"])
            or []
        )
        first_status = min((st.get("created_at") or "" for st in statuses), default="")
        no_head_status = not statuses
    head_at = max(committed_at, first_status)
    checks, check_signal = fetch_check_events(
        repo,
        pr,
        adapter,
        _check_shas(
            reviews,
            adapter,
            [
                ((n or {}).get("commit") or {}).get("oid")
                for n in (pull.get("prCommits") or {}).get("nodes") or []
            ][-_CHECKED_COMMITS:],
        ),
    )
    final, final_ambiguous = _final_review(comments, raw_reviews, adapter, checks)
    incremental, incremental_ambiguous = _incremental_review(
        comments, adapter, raw_reviews, head_sha, checks
    )
    windows = finished_windows(comments, adapter, reviews=raw_reviews, checks=checks)
    # A review can't vouch for itself: only a reply or a check event may turn a
    # head the adapter can't read into a ``pass``. Every window still says the head
    # was reviewed, so its threads and unthreaded findings count either way.
    vouching = (
        finished_windows(
            comments, adapter, reviews=raw_reviews, checks=checks, review_signal=False
        )
        if adapter.completion_signals.review
        else windows
    )
    findings = open_findings(threads, adapter)
    unindexed = unindexed_review_threads(review_comments, threads, adapter)
    unthreaded = unthreaded_findings(raw_reviews, comments, head_sha, adapter)

    verdict, count = review_verdict(reviews, head_sha, adapter, vouching, commented)
    if (
        adapter.completion_signals != NO_SIGNALS
        and verdict in ("none", "pass")
        and count == 0
        and head_reviewed_without_summary(reviews, head_sha, adapter, windows, checks)
    ):
        # The head was reviewed but no summary pattern judges it (the reviewer's
        # newer layout carries no count): its open threads are the verdict. Only
        # with completion signals on: ``[]`` keeps the pre-#156 verdict.
        verdict, count = thread_verdict(len(findings) + len(unthreaded))
        if verdict == "pass" and not head_reviewed_without_summary(
            reviews, head_sha, adapter, vouching, checks
        ):
            verdict, count = "none", 0
    # A trigger older than the head asked about an earlier commit, so its answer
    # (running, or "no changes") says nothing about this head. A verdict-bearing
    # reviewer review of this head posted after the request also proves the request
    # covered it (a trigger posted seconds after a push can beat the first status).
    # Not a verdict-less one: those also hold thread replies.
    requested = incremental.requested_at
    on_head = requested is not None and (
        (not no_head_status and requested >= head_at)
        or bool(_verdict_review_since(raw_reviews, head_sha, requested, adapter))
    )
    carried_from: str | None = None
    carry_reason: str | None = None
    if verdict == "none" and incremental.outcome == "no_changes" and on_head:
        # The reviewer had nothing new on this head: the newest verdict it had given
        # by the time it said so still describes it.
        source = carry_source(
            reviews,
            head_sha,
            adapter,
            vouching,
            before=incremental.replied_at or "",
            comment_counts=commented,
        )
        if source is not None:
            verdict, count = source.verdict, source.finding_count
            carried_from, carry_reason = source.sha, "no_changes"
    if verdict == "none":
        # A rebase or a merge from the base gave the head a new SHA but not a new
        # diff, so the newest verdict still describes it.
        source = carry_source(
            reviews, head_sha, adapter, vouching, comment_counts=commented
        )
        if source is not None and _same_patch_carry(repo, pr, head_sha, source):
            verdict, count = source.verdict, source.finding_count
            carried_from, carry_reason = source.sha, "same_patch"
    running = incremental.outcome == "pending" and on_head
    unresolved_total = sum(1 for t in threads if not t.get("isResolved"))
    return {
        "head_sha": head_sha,
        "head_committed_at": committed_at or None,
        "head_first_status_at": first_status or None,
        # UNKNOWN when GitHub has not computed it yet, or when the PR is MERGED.
        # Treat UNKNOWN as "do not act", never as "not BEHIND".
        "merge_state_status": pull["mergeStateStatus"],
        # The PR's base branch: its rules decide whether threads must resolve.
        "base_ref": pull.get("baseRefName"),
        "reviewer": adapter.key,
        "reviewer_name": adapter.display_name,
        "check_name": adapter.check_name,
        # Whether the reviewer's check runs could be read: off, available, or
        # unavailable (with the error and the remedy) without ``checks: read``.
        "check_signal": check_signal,
        # The adapter's repo-owned notes file, resolved and checked (absolute path),
        # read after the bundled references/reviewers/<key>.md; null when it has none.
        "notes": adapter.notes_file,
        "trigger_comment": adapter.trigger_comment,
        "self_resolves_threads": adapter.self_resolves_threads,
        "verdict": verdict,
        "reported_finding_count": count,
        "verdict_carried_from": carried_from,
        "verdict_carry_reason": carry_reason,
        "open_findings": findings,
        # Reviewer threads the GraphQL index hasn't listed yet (REST has them).
        "unindexed_threads": unindexed,
        "unresolved_thread_total": unresolved_total,
        "incremental_review_outcome": incremental.outcome,
        "incremental_review_on_head": on_head,
        # Pending only because another command's request or reply may own its
        # signals: re-post the same trigger rather than wait.
        "incremental_review_ambiguous": incremental_ambiguous,
        # The newest trigger covered this head and has no answer yet: wait for it
        # rather than stack a second request.
        "review_running": running,
        "unthreaded_findings": unthreaded,
        # A reviewer with a local review never takes a trigger on the PR: its fix
        # rounds run locally (``local_review.py``) and the PR's one review request
        # is the final full review.
        "needs_trigger": verdict == "none"
        and not running
        and adapter.local_review is None,
        "final_review_comment": adapter.final_review_comment,
        "final_review_outcome": final,
        # Pending only because another command's request or reply may own its
        # signals: re-post the same full-review command rather than wait.
        "final_review_ambiguous": final_ambiguous,
        "needs_final_review": final not in ("finished", "not_required"),
        # The newest request was refused for the rate limit: wait until
        # retry_after, then re-post the SAME request. Never escalate.
        "rate_limit": rate_limit_state(comments, adapter),
        "local_review": local_review_state(
            comments, adapter, caps, head_sha, reviews=raw_reviews
        ),
        # "No changes" is free unless the head is left with no verdict: then the
        # budget must bound re-posting a trigger that gets the same answer.
        "round_budget": round_budget(
            comments,
            adapter,
            pr_round_caps(adapter, caps),
            free_no_changes=not (
                incremental.outcome == "no_changes" and verdict == "none"
            ),
        ),
    }


def _non_negative_int(value: str) -> int:
    """Parse a round-cap CLI value, applying the same rule as ``load_round_caps``.

    Parameters
    ----------
    value : str
        The flag's value.

    Returns
    -------
    int
        The cap.

    Raises
    ------
    argparse.ArgumentTypeError
        The value is not an integer, or is negative.
    """
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"a round cap must be an integer, got {value!r}"
        ) from None
    if number < 0:
        raise argparse.ArgumentTypeError(f"a round cap must be >= 0, got {number}")
    return number


def main() -> None:
    """Print ``collect_state`` for ``--repo`` / ``--pr`` as JSON.

    ``--max-rounds-before-final`` / ``--max-rounds-after-final`` override the
    configured PR incremental caps for this run only.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"reviewer config (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--max-rounds-before-final",
        type=_non_negative_int,
        default=None,
        help="override review_rounds.max_incremental_before_final for this run",
    )
    parser.add_argument(
        "--max-rounds-after-final",
        type=_non_negative_int,
        default=None,
        help="override review_rounds.max_incremental_after_final for this run",
    )
    args = parser.parse_args()
    try:
        adapter = load_reviewer(args.config, check_notes=True)
    except NoActiveReviewer as exc:
        print(json.dumps({"reviewer": None, "configured": False, "detail": str(exc)}))
        return
    caps = load_round_caps(args.config)
    if args.max_rounds_before_final is not None:
        caps = caps._replace(before_final=args.max_rounds_before_final)
    if args.max_rounds_after_final is not None:
        caps = caps._replace(after_final=args.max_rounds_after_final)
    print(json.dumps(collect_state(args.repo, args.pr, adapter, caps), indent=2))


if __name__ == "__main__":
    main()
