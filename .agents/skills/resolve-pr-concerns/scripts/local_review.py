#!/usr/bin/env python3
"""Run one local review round on the pushed PR head and record it on the PR.

A PR review request spends the developer's scarce PR quota, so a reviewer that
declares ``local_review`` in ``.github/pr-reviewer.json`` runs its fix rounds here,
on the developer's machine, against a separate allowance; the PR gets one review
request, the final full review. Each round is recorded as a plain PR comment
carrying a hidden ``<!-- local-review:v1 {json} -->`` marker. It mentions nobody, so
it is not a review request, and ``reviewer_state`` budgets local rounds from those
records (``review_rounds.max_local_before_final`` / ``max_local_after_final``, plus
``local_rounds_per_change_request`` for each human change request submitted after
the final full review).

Run it from the PR's worktree with the head pushed. It reviews the head against
``merge-base HEAD origin/<base>``. It prints one JSON object and exits with its
status:

- ``reviewed`` (0): the round ran and was recorded; fix ``findings``, push, run again.
- ``already_reviewed`` (0): this head already has a local round; push new commits
  first.
- ``not_configured`` (0): the reviewer has no local review; use PR rounds.
- ``exhausted`` (75): the local allowance is spent or under the adapter's
  ``min_remaining`` (``review_preflight``), or the review command failed to start
  with the adapter's ``start_failure_pattern`` while a re-read shows the allowance
  under that minimum; wait ``recheck_after_seconds`` and run this again. A reviewer
  with no ``start_failure_pattern`` never reads a start failure as ``exhausted``.
- ``budget_spent`` (65): this phase's local rounds are used up; never run past the
  cap silently.
- ``head_mismatch`` (65): the local HEAD isn't the PR head; push, or check it out.
- ``record_required`` (64): a local (harness) adapter runs no command; the agent runs
  the review itself and records the round with ``--record``.
- ``invalid_findings`` (64, ``--record`` only): the findings file is not valid JSON
  or a finding is malformed; nothing is posted.
- ``failed`` (1): the review command, git or GitHub failed; ``detail`` and
  ``remedy`` say why. If the round ran but recording it failed, the result carries
  the ``findings`` and the ``record_body`` to post by hand: don't re-run.

Every result that ran a preflight carries ``remaining_before`` and, once the review
command ran, ``remaining_after``: the reviews left per the preflight before and
after it (``null`` when unreadable). The PR record carries both too.

A usage error or a bad reviewer config exits 64.

``--record PATH [--final] [--inline] [--engine ENGINE]`` records a round an agent ran
itself (a local adapter only): PATH is the findings JSON
(``reviewer_state.validate_findings``), ENGINE what reviewed it: ``prompt``,
``skill:<name>`` or ``cli:<name>``. Without it the record says the engine isn't stated.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess  # nosec B404 -- fixed git/gh argv or the repo's own config
import sys
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, NamedTuple

import review_preflight
from reviewer_state import (
    BASE_PLACEHOLDER,
    ENGINE_NAME,
    LOCAL_FINDING_FIELDS,
    REJECT_ALL,
    LocalReviewSpec,
    NoActiveReviewer,
    ReviewerAdapter,
    RoundCaps,
    WriterCheck,
    _gh_json,
    make_writer_check,
    agent_review_state,
    disposition_kind,
    load_reviewer,
    load_round_caps,
    local_review_marker,
    local_review_state,
    validate_findings,
)

EXIT_CODES = {
    "reviewed": 0,
    "already_reviewed": 0,
    "not_configured": 0,
    "exhausted": 75,
    "budget_spent": 65,
    "head_mismatch": 65,
    "failed": 1,
    "record_required": 64,
    "invalid_findings": 64,
}
#: Findings listed in the PR record; the rest are counted, and the JSON has them all.
_MAX_LISTED = 30
_ENGINE_RE = re.compile(rf"prompt|(?:skill|cli):{ENGINE_NAME}")
#: Right after a push the PR API can still name the old head for a few seconds.
_API_CATCH_UP_TRIES = 6
_API_CATCH_UP_SECONDS = 5.0


class Deps(NamedTuple):
    """The outside world, injected so the round logic is testable without it."""

    gh: Callable[[Sequence[str]], Any]
    git: Callable[[Sequence[str]], str]
    run: Callable[[Sequence[str], float], tuple[int, str, str]]
    post: Callable[[str, int, str], str]
    preflight: Callable[[ReviewerAdapter], dict[str, Any]]
    sleep: Callable[[float], None]
    writer_check: WriterCheck = REJECT_ALL


def _git(args: Sequence[str]) -> str:
    done = subprocess.run(  # nosec B603 B607 -- fixed git argv, no shell
        ["git", *args], capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _run(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
    done = subprocess.run(  # nosec B603 -- argv from the repo's own config, no shell
        list(argv), capture_output=True, text=True, timeout=timeout, check=False
    )
    return done.returncode, done.stdout, done.stderr


def _post(repo: str, pr: int, body: str) -> str:
    done = subprocess.run(  # nosec B603 B607 -- fixed gh argv, body on stdin
        [
            "gh",
            "api",
            "-X",
            "POST",
            f"repos/{repo}/issues/{pr}/comments",
            "--input",
            "-",
        ],
        input=json.dumps({"body": body}),
        capture_output=True,
        text=True,
        check=True,
    )
    return str(json.loads(done.stdout).get("html_url") or "")


def real_deps(repo: str) -> Deps:
    """Return the subprocess-backed dependencies for a real run.

    Parameters
    ----------
    repo : str
        ``owner/name``, whose writers' markers count.

    Returns
    -------
    Deps
        ``gh`` / ``git`` / the review command / the PR comment post / the preflight.
    """
    return Deps(
        gh=_gh_json,
        git=_git,
        run=_run,
        post=_post,
        preflight=review_preflight.check,
        sleep=time.sleep,
        writer_check=make_writer_check(repo, gh=_gh_json),
    )


def _pushed(deps: Deps, head_ref: str, local: str) -> bool:
    """Return whether the remote branch already points at ``local``."""
    try:
        listing = deps.git(["ls-remote", "origin", f"refs/heads/{head_ref}"])
    except subprocess.CalledProcessError:
        return False
    return listing.split()[:1] == [local]


def _stderr(exc: subprocess.CalledProcessError) -> str:
    return str(exc.stderr or "").strip()[-500:]


def _reread(deps: Deps, adapter: ReviewerAdapter) -> dict[str, Any]:
    """Re-run the preflight after a round; an unreadable one reads as ``unknown``.

    The round has already run (and spent its allowance), so a failing usage read must
    never turn it into a failure: it is logged and ``remaining`` is ``None``.

    Parameters
    ----------
    deps : Deps
        Injected calls; ``preflight`` is the one used.
    adapter : ReviewerAdapter
        The reviewer adapter to check.

    Returns
    -------
    dict[str, Any]
        The preflight verdict, or an ``unknown`` one with no count.
    """
    try:
        return deps.preflight(adapter)
    except Exception as exc:  # noqa: BLE001 -- best-effort read after a finished round
        print(f"post-round preflight failed: {exc!r}", file=sys.stderr)
        return {"status": "unknown", "remaining": None, "recheck_after_seconds": None}


def _start_failed_for_capacity(
    adapter: ReviewerAdapter, output: str, after_check: dict[str, Any]
) -> bool:
    """Return whether a start failure is the local allowance running short.

    The adapter must name its start failure (``local_review.start_failure_pattern``)
    and that pattern must appear in ``output``. Then the failure is capacity only when
    the preflight re-read after it gives a readable ``remaining`` under the adapter's
    ``min_remaining``: the pool provably cannot pay for a round. An ``exhausted``
    state with the count at or above the minimum (the state can be unavailable with
    plenty left), an unreadable count, or the pre-round reading is not enough: a start
    failure with the pool otherwise fine is a real CLI or network failure and must not
    be masked as a wait, so it stays ``failed``.

    Parameters
    ----------
    adapter : ReviewerAdapter
        The reviewer adapter (supplies the pattern and ``min_remaining``).
    output : str
        The review command's stdout and stderr.
    after_check : dict[str, Any]
        The preflight verdict re-read after the failure.

    Returns
    -------
    bool
        ``True`` to classify the failure as ``exhausted``.
    """
    preflight, spec = adapter.local_preflight, adapter.local_review
    if preflight is None or spec is None or spec.start_failure_pattern is None:
        return False
    if not spec.start_failure_pattern.search(output):
        return False
    after = after_check.get("remaining")
    return (
        isinstance(after, int)
        and not isinstance(after, bool)
        and after < preflight.min_remaining
    )


def _recheck_after(adapter: ReviewerAdapter, verdict: dict[str, Any]) -> int:
    """Return the seconds to wait after a capacity start failure.

    Uses the post-failure preflight's own wait when it reads ``exhausted`` (it knows
    when the pool refills); otherwise the adapter's ``max_recheck_seconds`` cap.

    Parameters
    ----------
    adapter : ReviewerAdapter
        The reviewer adapter; its ``local_preflight`` supplies the cap.
    verdict : dict[str, Any]
        The preflight verdict re-read after the failure.

    Returns
    -------
    int
        Seconds to wait before running again.

    Raises
    ------
    ValueError
        If the adapter has no ``local_preflight``: a capacity failure needs one.
    """
    recheck = verdict.get("recheck_after_seconds")
    if verdict.get("status") == "exhausted" and isinstance(recheck, int):
        return recheck
    if adapter.local_preflight is None:
        raise ValueError("a capacity failure needs a local_preflight to wait on")
    return adapter.local_preflight.max_recheck_seconds


def parse_events(
    stdout: str, spec: LocalReviewSpec
) -> tuple[list[dict[str, Any]], bool]:
    """Return the normalised findings and whether the review completed.

    Parameters
    ----------
    stdout : str
        The review command's output, one JSON event per line.
    spec : LocalReviewSpec
        The adapter's local review spec.

    Returns
    -------
    tuple[list[dict[str, Any]], bool]
        Findings keyed by ``LOCAL_FINDING_FIELDS``, and whether a
        ``complete_event`` line was seen.
    """
    findings: list[dict[str, Any]] = []
    completed = False
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        kind = review_preflight.dig(event, spec.event_type_path)
        if kind == spec.finding_event:
            findings.append(
                {
                    field: review_preflight.dig(event, spec.finding_fields[field])
                    for field in LOCAL_FINDING_FIELDS
                }
            )
        elif kind == spec.complete_event:
            completed = True
    return findings, completed


def _record_body(
    record: dict[str, Any], phase: str, findings: list[dict[str, Any]]
) -> str:
    """Return the PR comment that records one local round (it mentions nobody)."""
    sha7, base7 = record["head"][:7], record["base"][:7]
    when = "before the full review" if phase == "before_final" else "after it"
    lines = [
        local_review_marker(record),
        f"**Local review**, round {record['round']} ({when}) of `{sha7}` against "
        f"`{base7}`: {len(findings)} finding(s).",
        "",
    ]
    for finding in findings[:_MAX_LISTED]:
        lines.append(
            f"- **{finding['severity']}** `{finding['path']}:{finding['line']}` "
            f"{finding['title']}"
        )
    if len(findings) > _MAX_LISTED:
        lines.append(f"- …and {len(findings) - _MAX_LISTED} more")
    before, after = record.get("remaining_before"), record.get("remaining_after")
    if before is not None or after is not None:
        lines += [
            "",
            f"Local allowance: {'?' if before is None else before} -> "
            f"{'?' if after is None else after} reviews left.",
        ]
    lines += [
        "",
        "<sub>Recorded by `local_review.py`: fix rounds run locally, so this PR's one "
        "reviewer request is the final full review. Not a review request.</sub>",
    ]
    return "\n".join(lines)


def _result(
    adapter: ReviewerAdapter, status: str, detail: str, **extra: Any
) -> tuple[dict[str, Any], int]:
    """Shape one result.

    Parameters
    ----------
    adapter : ReviewerAdapter
        The reviewer the result is for.
    status : str
        One of ``EXIT_CODES``.
    detail : str
        What happened, for the user.
    **extra : Any
        Status-specific fields.

    Returns
    -------
    tuple[dict[str, Any], int]
        The JSON result and its exit code.
    """
    return {
        "reviewer": adapter.key,
        "status": status,
        "detail": detail,
        **extra,
    }, EXIT_CODES[status]


def _confirmed_head(deps: Deps, repo: str, pr: int) -> tuple[str, str, str]:
    """Return the PR head, its base ref and the local HEAD, after the API catches up.

    Right after a push the PR API can still name the old head: when the local HEAD
    is on the remote branch but not yet the PR's head, wait for the API briefly.
    A mismatch is returned, not raised: the caller compares the first two.

    Parameters
    ----------
    deps : Deps
        Injected GitHub, git and sleep calls.
    repo : str
        Repository as ``owner/name``.
    pr : int
        Pull request number.

    Returns
    -------
    tuple[str, str, str]
        ``(head, base_ref, local)``.
    """
    pull = deps.gh(["api", f"repos/{repo}/pulls/{pr}"])
    head, base_ref = pull["head"]["sha"], pull["base"]["ref"]
    local = deps.git(["rev-parse", "HEAD"])
    if local != head and _pushed(deps, pull["head"]["ref"], local):
        for _ in range(_API_CATCH_UP_TRIES):
            deps.sleep(_API_CATCH_UP_SECONDS)
            head = deps.gh(["api", f"repos/{repo}/pulls/{pr}"])["head"]["sha"]
            if head == local:
                break
    return head, base_ref, local


def _mismatch(
    adapter: ReviewerAdapter, pr: int, head: str, local: str, *, recording: bool = False
) -> tuple[dict[str, Any], int]:
    """Return the ``head_mismatch`` result for a local HEAD that isn't the PR head.

    Parameters
    ----------
    adapter : ReviewerAdapter
        The reviewer the result is for.
    pr : int
        Pull request number.
    head : str
        The PR's head sha.
    local : str
        The local HEAD sha.
    recording : bool
        The ``--record`` path. A round is recorded before its fixes are committed,
        so "push, then record again" would record it against the wrong head; the
        advice says to record from the reviewed head or rerun the review instead.

    Returns
    -------
    tuple[dict[str, Any], int]
        The JSON result and its exit code.
    """
    if recording:
        advice = (
            "if you committed fixes after the review, record from the reviewed "
            "head (or rerun the review on the new head); if the PR head is just "
            "behind, push and record again"
        )
    else:
        advice = "push your commits (or check out the PR branch), then run this again"
    return _result(
        adapter,
        "head_mismatch",
        f"local HEAD {local[:7]} is not PR #{pr}'s head {head[:7]}: {advice}",
        head=head,
        local_head=local,
    )


def _code_span(text: str) -> str:
    """Return ``text`` in an inline code span that no backtick inside it can close.

    GitHub doesn't notify an ``@login`` or link a ``#12`` inside a code span, so a
    finding title can't mention or link anybody. The fence is one backtick longer
    than the longest run of backticks in the text.
    """
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    pad = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{fence}{pad}{text}{pad}{fence}"


def _disposition_text(disposition: str) -> str:
    """Return a disposition for the comment: its prefix raw, its free text in a span.

    ``won't fix: <reason>`` keeps the prefix and spans the reason, so a reason with
    an ``@login`` mentions nobody; ``follow-up: #N`` stays raw so the issue link
    works (any text after the number is spanned); ``fix`` is plain.
    """
    match = re.match(r"(won't fix:\s*|follow-up:\s*#\d+\b\s*)(.*)$", disposition)
    if match is None:
        return disposition
    prefix, rest = match.groups()
    return prefix + (_code_span(rest) if rest else "")


def _agent_record_body(
    adapter: ReviewerAdapter, record: dict[str, Any], findings: list[dict[str, Any]]
) -> str:
    """Return the PR comment that records one agent-run round (it mentions nobody)."""
    sha7, base7 = record["head"][:7], record["base"][:7]
    kind = "final" if record["final"] else "incremental"
    how = "" if record["fresh_context"] else ", run inline (not a fresh context)"
    engine = record["engine"]
    via = f"via {_code_span(engine)}" if engine else "engine not stated"
    if engine == "prompt" and adapter.review_skill is not None:
        skill = _code_span(adapter.review_skill.name)
        via += f", not the configured skill {skill}"
    lines = [
        local_review_marker(record),
        (
            f"**{adapter.display_name}**, {kind} round {record['round']}{how}, of "
            f"`{sha7}` against `{base7}`, {via}: {len(findings)} finding(s), "
            f"{record['open']} unanswered."
        ),
        "",
    ]
    for finding in findings[:_MAX_LISTED]:
        where = finding["path"] + (f":{finding['line']}" if finding["line"] else "")
        lines.append(
            f"- **{finding['severity']}** {_code_span(where)} "
            f"{_code_span(finding['title'])} — {_disposition_text(finding['disposition'])}"
        )
    if len(findings) > _MAX_LISTED:
        lines.append(f"- …and {len(findings) - _MAX_LISTED} more")
    lines += [
        "",
        (
            "<sub>Recorded by `local_review.py --record`: the agent ran this review "
            "itself. Not a review request.</sub>"
        ),
    ]
    return "\n".join(lines)


def record(
    repo: str,
    pr: int,
    adapter: ReviewerAdapter,
    caps: RoundCaps,
    deps: Deps,
    findings_text: str,
    *,
    final: bool,
    inline: bool,
    engine: str | None = None,
) -> tuple[dict[str, Any], int]:
    """Record a review round the agent ran itself, within its budget.

    Checks, in order: the local HEAD is the PR head; the findings parse and are
    well-formed; an incremental round on a head that already has one is
    ``already_reviewed``; the incremental budget allows it (a final round is never
    refused for budget). Then it posts one PR comment carrying the marker.

    The record's ``round`` is the incremental count plus one in its phase for an
    incremental round, and the count of counted final rounds plus one for a final
    round. ``open`` counts findings whose disposition is ``fix``.

    Parameters
    ----------
    repo : str
        Repository as ``owner/name``.
    pr : int
        Pull request number.
    adapter : ReviewerAdapter
        The local adapter.
    caps : RoundCaps
        Round caps.
    deps : Deps
        Injected GitHub, git, post, sleep and writer-check calls.
    findings_text : str
        The findings JSON.
    final : bool
        Record a final (whole-PR) round rather than an incremental one.
    inline : bool
        The review ran in the agent's own context, not a fresh one.
    engine : str or None
        What reviewed: ``prompt``, ``skill:<name>`` or ``cli:<name>``; ``None`` when
        the caller didn't say.

    Returns
    -------
    tuple[dict[str, Any], int]
        The JSON result and its exit code.
    """
    if adapter.kind != "local":
        return _result(
            adapter,
            "invalid_findings",
            f"--record is for a local adapter; {adapter.key} is a PR reviewer",
        )
    try:
        head, base_ref, local = _confirmed_head(deps, repo, pr)
        if local != head:
            return _mismatch(adapter, pr, head, local, recording=True)
        comments = deps.gh(["api", f"repos/{repo}/issues/{pr}/comments", "--paginate"])
        reviews = deps.gh(["api", f"repos/{repo}/pulls/{pr}/reviews", "--paginate"])
    except subprocess.CalledProcessError as exc:
        return _result(
            adapter,
            "failed",
            f"could not read PR #{pr}'s head: `{' '.join(map(str, exc.cmd[:3]))}` "
            f"failed: {_stderr(exc)}",
        )
    try:
        findings = validate_findings(json.loads(findings_text))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        return _result(adapter, "invalid_findings", f"findings are malformed: {exc}")
    state = agent_review_state(
        comments or [],
        adapter,
        caps,
        head,
        reviews=reviews or [],
        writer_check=deps.writer_check,
    )
    phase = state["phase"]
    used, cap = state[phase]["used"], state[phase]["cap"]
    if not final:
        if state["reviewed_head"]:
            return _result(
                adapter,
                "already_reviewed",
                f"{head[:7]} already has an incremental round: push new commits "
                "first",
                head=head,
            )
        if not state["allowed"]:
            return _result(
                adapter,
                "budget_spent",
                f"all {cap} incremental round(s) {phase.replace('_', ' ')} are used",
                phase=phase,
                used=used,
                cap=cap,
            )
    try:
        deps.git(["fetch", "--quiet", "origin", base_ref])
        base = deps.git(["merge-base", "HEAD", f"origin/{base_ref}"])
    except subprocess.CalledProcessError as exc:
        return _result(
            adapter,
            "failed",
            f"could not find the merge base with origin/{base_ref}: {_stderr(exc)}",
        )
    number = state["final_rounds"] + 1 if final else used + 1
    rec = {
        "reviewer": adapter.key,
        "head": head,
        "base": base,
        "round": number,
        "phase": phase,
        "final": final,
        "findings": len(findings),
        "open": sum(1 for f in findings if disposition_kind(f["disposition"]) == "fix"),
        "fresh_context": not inline,
        "engine": engine,
    }
    body = _agent_record_body(adapter, rec, findings)
    try:
        url = deps.post(repo, pr, body)
    except subprocess.CalledProcessError as exc:
        return _result(
            adapter,
            "failed",
            f"recording the round on PR #{pr} failed: {_stderr(exc)}; post "
            "`record_body` as a PR comment once the PR is reachable",
            findings=findings,
            record_body=body,
        )
    return _result(
        adapter,
        "reviewed",
        f"{'final' if final else 'incremental'} round {number}: "
        f"{len(findings)} finding(s), {rec['open']} unanswered",
        phase=phase,
        round=number,
        final=final,
        head=head,
        base=base,
        findings=findings,
        open=rec["open"],
        comment_url=url,
    )


def review(
    repo: str, pr: int, adapter: ReviewerAdapter, caps: RoundCaps, deps: Deps
) -> tuple[dict[str, Any], int]:
    """Run one local review round on the PR head, within its budget, and record it.

    Parameters
    ----------
    repo : str
        Repository as ``owner/name``.
    pr : int
        Pull request number.
    adapter : ReviewerAdapter
        Configured reviewer adapter.
    caps : RoundCaps
        Local round caps.
    deps : Deps
        Injected GitHub, git, command, post, preflight and sleep calls.

    Returns
    -------
    tuple[dict[str, Any], int]
        The JSON result and its exit code.
    """
    spec = adapter.local_review

    if adapter.kind == "local":
        return _result(
            adapter,
            "record_required",
            f"{adapter.display_name} runs no command: run the review yourself and "
            "record it with `--record findings.json` (see "
            "references/reviewers/harness.md)",
        )
    if spec is None:
        return _result(
            adapter,
            "not_configured",
            f"{adapter.display_name} has no local review: use PR review rounds",
        )
    try:
        head, base_ref, local = _confirmed_head(deps, repo, pr)
        if local != head:
            return _mismatch(adapter, pr, head, local)
        comments = deps.gh(["api", f"repos/{repo}/issues/{pr}/comments", "--paginate"])
        # A human's change request after the final review buys more local rounds.
        reviews = deps.gh(["api", f"repos/{repo}/pulls/{pr}/reviews", "--paginate"])
    except subprocess.CalledProcessError as exc:
        return _result(
            adapter,
            "failed",
            f"could not read PR #{pr}'s head: `{' '.join(map(str, exc.cmd[:3]))}` "
            f"failed: {_stderr(exc)}",
        )
    state = local_review_state(
        comments or [], adapter, caps, head, reviews=reviews or []
    )
    if state["reviewed_head"]:
        return _result(
            adapter,
            "already_reviewed",
            f"{head[:7]} already has a local review: push new commits first",
            head=head,
            head_findings=state["head_findings"],
        )
    phase = state["phase"]
    used, cap = state[phase]["used"], state[phase]["cap"]
    if not state["allowed"]:
        return _result(
            adapter,
            "budget_spent",
            f"all {cap} local round(s) {phase.replace('_', ' ')} are used",
            phase=phase,
            used=used,
            cap=cap,
        )
    allowance = deps.preflight(adapter)
    remaining_before = allowance.get("remaining")
    if allowance["status"] == "exhausted":
        return _result(
            adapter,
            "exhausted",
            allowance["detail"],
            recheck_after_seconds=allowance["recheck_after_seconds"],
            remaining_before=remaining_before,
        )
    try:
        deps.git(["fetch", "--quiet", "origin", base_ref])
        base = deps.git(["merge-base", "HEAD", f"origin/{base_ref}"])
    except subprocess.CalledProcessError as exc:
        return _result(
            adapter,
            "failed",
            f"could not find the merge base with origin/{base_ref}: {_stderr(exc)}",
        )
    argv = [arg.replace(BASE_PLACEHOLDER, base) for arg in spec.command]
    remedies = adapter.local_preflight.remedies if adapter.local_preflight else {}
    try:
        code, stdout, stderr = deps.run(argv, float(spec.timeout_seconds))
    except FileNotFoundError:
        return _result(
            adapter,
            "failed",
            f"`{argv[0]}` is not installed",
            remedy=remedies.get("not_installed"),
        )
    except subprocess.TimeoutExpired:
        return _result(
            adapter,
            "failed",
            f"`{' '.join(argv)}` timed out after {spec.timeout_seconds}s",
            remedy=remedies.get("failed"),
        )
    findings, completed = parse_events(stdout, spec)
    # What the round left in the allowance (the CLI reports no cost of its own).
    after_check = _reread(deps, adapter)
    remaining_after = after_check.get("remaining")
    if code != 0 or not completed:
        if _start_failed_for_capacity(adapter, stdout + stderr, after_check):
            recheck = _recheck_after(adapter, after_check)
            return _result(
                adapter,
                "exhausted",
                f"`{' '.join(argv)}` failed to start with {remaining_before} "
                f"review(s) left before and {remaining_after} after: the allowance "
                f"is too low for a round; check again in {recheck}s",
                recheck_after_seconds=recheck,
                remaining_before=remaining_before,
                remaining_after=remaining_after,
            )
        return _result(
            adapter,
            "failed",
            f"`{' '.join(argv)}` exited {code} without completing: "
            f"{stderr.strip()[-500:]}",
            remedy=allowance.get("remedy") or remedies.get("failed"),
            remaining_before=remaining_before,
            remaining_after=remaining_after,
        )
    record = {
        "reviewer": adapter.key,
        "head": head,
        "base": base,
        "round": used + 1,
        "phase": phase,
        "findings": len(findings),
        "remaining_before": remaining_before,
        "remaining_after": remaining_after,
    }
    body = _record_body(record, phase, findings)
    try:
        url = deps.post(repo, pr, body)
    except subprocess.CalledProcessError as exc:
        # The review ran and spent its allowance, so hand back its findings and the
        # record: re-running would review the same head again.
        return _result(
            adapter,
            "failed",
            f"the round ran but recording it on PR #{pr} failed: {_stderr(exc)}; "
            "post `record_body` as a PR comment once the PR is reachable, don't "
            "re-run",
            findings=findings,
            record_body=body,
            remaining_before=remaining_before,
            remaining_after=remaining_after,
        )
    return _result(
        adapter,
        "reviewed",
        f"round {used + 1} of {cap} {phase.replace('_', ' ')}: "
        f"{len(findings)} finding(s)",
        phase=phase,
        round=used + 1,
        cap=cap,
        head=head,
        base=base,
        findings=findings,
        comment_url=url,
        remaining_before=remaining_before,
        remaining_after=remaining_after,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run one local review round for ``--pr`` and print the result as JSON.

    Parameters
    ----------
    argv : Sequence[str] or None
        Command-line arguments, or ``None`` for ``sys.argv``.

    Returns
    -------
    int
        The result's exit code, or 64 for a bad config.
    """
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="owner/name")
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument(
        "--config", type=Path, default=None, help="reviewer config path"
    )
    parser.add_argument(
        "--record",
        type=Path,
        default=None,
        metavar="PATH",
        help="record an agent-run round from this findings JSON (local adapter)",
    )
    parser.add_argument("--final", action="store_true", help="with --record")
    parser.add_argument("--inline", action="store_true", help="with --record")
    parser.add_argument(
        "--engine",
        default=None,
        help="with --record, what reviewed: prompt, skill:<name> or cli:<name>",
    )
    args = parser.parse_args(argv)
    if args.record is None and (args.final or args.inline or args.engine is not None):
        print("--final, --inline and --engine need --record", file=sys.stderr)
        return 64
    if args.engine is not None and not _ENGINE_RE.fullmatch(args.engine):
        print(
            f"--engine must be prompt, skill:<name> or cli:<name>, not {args.engine!r}",
            file=sys.stderr,
        )
        return 64
    try:
        adapter = load_reviewer(args.config)
        caps = load_round_caps(args.config)
    except NoActiveReviewer as exc:
        result = {"reviewer": None, "status": "not_configured", "detail": str(exc)}
        print(json.dumps(result, indent=2))
        return EXIT_CODES["not_configured"]
    except (FileNotFoundError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 64
    if args.record is not None:
        if adapter.kind != "local":
            print(
                f"--record is for a local adapter; {adapter.key} is a PR reviewer",
                file=sys.stderr,
            )
            return 64
        try:
            text = args.record.read_text()
        except OSError as exc:
            print(f"cannot read findings file {args.record}: {exc}", file=sys.stderr)
            return 64
        result, code = record(
            args.repo,
            args.pr,
            adapter,
            caps,
            real_deps(args.repo),
            text,
            final=args.final,
            inline=args.inline,
            engine=args.engine,
        )
    else:
        result, code = review(args.repo, args.pr, adapter, caps, real_deps(args.repo))
    print(json.dumps(result, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
