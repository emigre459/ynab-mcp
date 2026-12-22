"""``python -m pii_guard``: scan for PII, and report text-scan findings on GitHub.

Exit codes: 0 clean, 1 findings, 2 configuration or tooling error. No output
ever includes a matched value; findings carry a rule and a length only.
"""

import argparse
import dataclasses
import importlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from pii_guard.findings import Finding, format_finding
from pii_guard.github_report import upsert_report
from pii_guard.gitleaks_layer import GitleaksMissing, run_gitleaks
from pii_guard.lists import (
    Allowlist,
    Denylist,
    ListError,
    load_allowlist,
    load_denylist,
    parse_denylist,
)
from pii_guard.targets import (
    RevisionError,
    ScanTarget,
    all_targets,
    diff_targets,
    staged_targets,
    text_target,
)
from pii_guard.sync import (
    SKIP_ENV,
    DriftResult,
    cache_file_for,
    check_drift,
    check_secret_matches,
    fetch_remote_fingerprint,
    now,
    push_denylist,
    write_cache,
)
from pii_guard.text_scan import notebook_segments, scan_text

PresidioScanner = Callable[[ScanTarget], list[Finding]]

_GITLEAKS_HINT = "gitleaks not found; install it (brew install gitleaks)"
_PRESIDIO_HINT = "Presidio is not installed; install with `uv sync --group pii`"


class _ConfigError(Exception):
    """A configuration problem; the message never contains scanned content."""


def _sort_key(f: Finding) -> tuple[str, int, int, str, str, int]:
    return (f.path, -1 if f.cell is None else f.cell, f.line, f.layer, f.rule, f.length)


def _expand(
    target: ScanTarget,
    *,
    denylist: Denylist | None,
    allowlist: Allowlist,
) -> list[Finding]:
    """Run the text layers on a target, cell by cell for notebooks.

    Raises
    ------
        ValueError: If a ``.ipynb`` target is not notebook JSON.
    """
    if not target.path.endswith(".ipynb"):
        return scan_text(
            target.path, target.text, denylist=denylist, allowlist=allowlist
        )
    findings: list[Finding] = []
    for cell, text in notebook_segments(target.text):
        findings.extend(
            scan_text(
                target.path, text, denylist=denylist, allowlist=allowlist, cell=cell
            )
        )
    return findings


def _keep(finding: Finding, target: ScanTarget) -> bool:
    """Whether a finding falls on a line the target reports on.

    Notebook cell findings use cell-relative lines, so they are kept whenever
    the notebook itself was added or changed (i.e. is a target at all).
    """
    if target.added_lines is None or finding.cell is not None:
        return True
    return finding.line in target.added_lines


def run_scan(
    targets: list[ScanTarget],
    *,
    denylist: Denylist | None,
    allowlist: Allowlist,
    base_config: Path,
    presidio: PresidioScanner | None = None,
    invalid_notebooks: list[str] | None = None,
) -> list[Finding]:
    """Scan targets with every layer and keep findings on reported lines.

    Args:
        targets: What to scan.
        denylist: The user's real identifiers, or ``None`` to skip that layer.
        allowlist: Known-safe values and paths.
        base_config: The repo's ``.gitleaks.toml``.
        presidio: Optional Presidio scanner (``--presidio``).
        invalid_notebooks: If given, receives the path of each ``.ipynb``
            target that is not notebook JSON; such targets are scanned as
            plain raw text by every layer instead.

    Returns
    -------
        Sorted findings; identical findings are reported once, while distinct
        rules on the same value (say denylist and checksum) are all kept.

    Raises
    ------
        GitleaksMissing: If the gitleaks binary is not installed.
        RuntimeError: If gitleaks fails.
    """
    by_path: dict[str, ScanTarget] = {}
    found: set[Finding] = set()
    for target in targets:
        try:
            text_findings = _expand(target, denylist=denylist, allowlist=allowlist)
        except ValueError:
            # A malformed notebook must not hide a leak: scan it as raw text.
            if invalid_notebooks is not None:
                invalid_notebooks.append(target.path)
            text_findings = scan_text(
                target.path, target.text, denylist=denylist, allowlist=allowlist
            )
        by_path[target.path] = target
        found.update(text_findings)
        if presidio is not None:
            found.update(presidio(target))
    if by_path:
        files = {path: t.text for path, t in by_path.items()}
        found.update(run_gitleaks(files, allowlist, base_config=base_config))
    kept = [f for f in found if f.path in by_path and _keep(f, by_path[f.path])]
    return sorted(kept, key=_sort_key)


def _repo_root() -> Path:
    """Return the enclosing git repo's top-level directory.

    Raises
    ------
        _ConfigError: If the current directory is not inside a git repo.
    """
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        raise _ConfigError("not inside a git repository") from None
    return Path(out.strip())


def _load_denylist() -> Denylist | None:
    """Load the denylist from ``PII_DENYLIST`` (content) or ``PII_DENYLIST_FILE``.

    ``PII_DENYLIST`` wins when both are set. With neither set the denylist
    layer is off; in CI (``CI`` set) that prints one notice.

    Raises
    ------
        ListError: If ``PII_DENYLIST_FILE`` cannot be read.
    """
    content = os.environ.get("PII_DENYLIST")
    if content:
        return parse_denylist(content)
    path = os.environ.get("PII_DENYLIST_FILE")
    if path:
        return load_denylist(Path(path).expanduser())
    if os.environ.get("CI"):
        print("notice: PII_DENYLIST not set; denylist layer skipped", file=sys.stderr)
    return None


def _build_presidio(allowlist: Allowlist) -> PresidioScanner:
    """Build the Presidio scanner (Task 7's ``pii_guard.presidio_layer``).

    Raises
    ------
        ImportError: If Presidio (or the layer module) is not installed.
    """
    layer = importlib.import_module("pii_guard.presidio_layer")
    scanner: PresidioScanner = layer.presidio_scanner(layer.build_analyzer(), allowlist)
    return scanner


def _collect(
    args: argparse.Namespace, root: Path
) -> tuple[list[ScanTarget], list[str]]:
    """Resolve the chosen scan mode into targets and skipped binary paths.

    Raises
    ------
        _ConfigError: For a malformed range or an unreadable text file.
        subprocess.CalledProcessError: If a git command fails.
    """
    if args.staged:
        return staged_targets(root)
    if args.diff is not None:
        base, sep, head = args.diff.partition("...")
        if not sep or not base or not head:
            raise _ConfigError("--diff expects BASE...HEAD")
        return diff_targets(root, base, head)
    if args.all:
        return all_targets(root)
    targets: list[ScanTarget] = []
    for file, label in ((args.text, "body"), (args.title, "title")):
        if file is None:
            continue
        try:
            targets.append(text_target(Path(file), label=label))
        except (OSError, UnicodeDecodeError):
            raise _ConfigError(f"cannot read {label} file: {file}") from None
    return targets, []


def _report(findings: list[Finding], fmt: str) -> None:
    """Print findings as JSON on stdout, or as text on stderr."""
    if fmt == "json":
        print(json.dumps([dataclasses.asdict(f) for f in findings], indent=2))
        return
    for f in findings:
        print(format_finding(f), file=sys.stderr)
    noun = "finding" if len(findings) == 1 else "findings"
    print(f"pii_guard: {len(findings)} {noun}", file=sys.stderr)


def _scan(args: argparse.Namespace) -> int:
    """Run the ``scan`` subcommand.

    Raises
    ------
        _ConfigError, ListError, GitleaksMissing, RuntimeError,
        subprocess.CalledProcessError: Mapped to exit 2 by ``main``.
    """
    if args.title is not None and args.text is None:
        raise _ConfigError("--title requires --text")
    root = _repo_root()
    base_config = root / ".gitleaks.toml"
    if not base_config.is_file():
        raise _ConfigError(f"missing gitleaks config: {base_config}")
    allowlist = load_allowlist(root / ".pii-allowlist")
    denylist = _load_denylist()
    presidio: PresidioScanner | None = None
    if args.presidio:
        try:
            presidio = _build_presidio(allowlist)
        except ImportError:
            raise _ConfigError(_PRESIDIO_HINT) from None
    targets, skipped = _collect(args, root)
    for path in skipped:
        print(f"skipped (binary): {path}", file=sys.stderr)
    invalid: list[str] = []
    findings = run_scan(
        targets,
        denylist=denylist,
        allowlist=allowlist,
        base_config=base_config,
        presidio=presidio,
        invalid_notebooks=invalid,
    )
    for path in invalid:
        print(f"invalid notebook, scanned as text: {path}", file=sys.stderr)
    _report(findings, args.format)
    drift = _drift_check(args, denylist)
    if drift is not None and not drift.ok:
        raise _ConfigError(drift.reason)
    return 1 if findings else 0


def _git_dir() -> Path:
    """Return the absolute git dir of the current repo."""
    out = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return Path(out.strip())


def _drift_check(
    args: argparse.Namespace, denylist: Denylist | None
) -> DriftResult | None:
    """Check the local denylist against GitHub for ``scan --staged``.

    Runs only when ``PII_DENYLIST_FILE`` is set; ``PII_GUARD_SKIP_SYNC_CHECK=1``
    bypasses it with one notice.
    """
    if not args.staged or denylist is None or not os.environ.get("PII_DENYLIST_FILE"):
        return None
    if os.environ.get(SKIP_ENV) == "1":
        print(f"notice: denylist sync check skipped ({SKIP_ENV}=1)", file=sys.stderr)
        return None
    return check_drift(
        denylist,
        fetch_remote=lambda: fetch_remote_fingerprint(None),
        cache_file=cache_file_for(_git_dir()),
        now=now(),
    )


def _denylist_cmd(args: argparse.Namespace) -> int:
    """Run the ``denylist`` subcommands (push, check, verify-secret).

    Raises
    ------
        _ConfigError, ListError, subprocess.CalledProcessError: Mapped to
            exit 2 by ``main``.
    """
    if args.denylist_command == "verify-secret":
        content = os.environ.get("PII_DENYLIST")
        expected = os.environ.get("PII_DENYLIST_SHA256")
        if not content or not expected:
            raise _ConfigError("PII_DENYLIST and PII_DENYLIST_SHA256 must both be set")
        result = check_secret_matches(content, expected)
        if not result.ok:
            raise _ConfigError(result.reason)
        print(result.reason)
        return 0
    path = os.environ.get("PII_DENYLIST_FILE")
    if not path:
        raise _ConfigError("PII_DENYLIST_FILE is not set")
    file = Path(path).expanduser()
    denylist = load_denylist(file)
    if args.denylist_command == "push":
        try:
            raw = file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            raise _ConfigError(f"cannot read denylist file: {file}") from None
        push_denylist(raw, denylist, repo=args.repo)
        write_cache(cache_file_for(_git_dir()), now(), denylist.fingerprint())
        print("pushed PII_DENYLIST secret and PII_DENYLIST_SHA256 variable")
        return 0
    result = check_drift(
        denylist,
        fetch_remote=lambda: fetch_remote_fingerprint(args.repo),
        cache_file=cache_file_for(_git_dir()),
        now=now(),
        ttl=0,
    )
    if not result.ok:
        raise _ConfigError(result.reason)
    print(result.reason)
    return 0


def _report_cmd(args: argparse.Namespace) -> int:
    """Run the ``report`` subcommand: label and comment on an issue or PR.

    Raises
    ------
        _ConfigError, subprocess.CalledProcessError: Mapped to exit 2 by
            ``main``.
    """
    try:
        findings = json.loads(Path(args.findings).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise _ConfigError(f"cannot read findings file: {args.findings}") from None
    if not isinstance(findings, list):
        raise _ConfigError(f"findings file is not a JSON list: {args.findings}")
    try:
        upsert_report(
            args.repo,
            args.number,
            findings,
            maintainer=args.maintainer,
            source=args.source,
            kind=args.kind,
        )
    except (ValueError, KeyError, TypeError):
        raise _ConfigError("malformed findings or source label") from None
    noun = "finding" if len(findings) == 1 else "findings"
    print(f"pii_guard: reported {len(findings)} {noun} on {args.kind} #{args.number}")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pii_guard",
        description="Block personal financial data from commits.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    scan = sub.add_parser("scan", help="scan for personal data")
    mode = scan.add_mutually_exclusive_group(required=True)
    mode.add_argument("--staged", action="store_true", help="staged changes")
    mode.add_argument("--diff", metavar="BASE...HEAD", help="a commit range")
    mode.add_argument("--all", action="store_true", help="every tracked file")
    mode.add_argument("--text", metavar="FILE", help="a text file (issue body)")
    scan.add_argument("--title", metavar="FILE", help="a title file (with --text)")
    scan.add_argument("--presidio", action="store_true", help="add Presidio NER")
    scan.add_argument("--format", choices=("text", "json"), default="text")
    den = sub.add_parser("denylist", help="sync the denylist with GitHub")
    den_sub = den.add_subparsers(dest="denylist_command", required=True)
    for name, text in (("push", "push the secret"), ("check", "check for drift")):
        cmd = den_sub.add_parser(name, help=text)
        cmd.add_argument("--repo", metavar="OWNER/NAME", help="target repo")
    den_sub.add_parser("verify-secret", help="verify PII_DENYLIST (CI)")
    rep = sub.add_parser("report", help="label and comment on an issue or PR")
    rep.add_argument("--repo", metavar="OWNER/NAME", required=True)
    rep.add_argument("--number", type=int, required=True, help="issue/PR number")
    rep.add_argument("--kind", choices=("issue", "pr"), required=True)
    rep.add_argument("--findings", metavar="FILE", required=True, help="scan JSON")
    rep.add_argument("--maintainer", metavar="LOGIN", required=True)
    rep.add_argument(
        "--source",
        default="body",
        help="which text was scanned: body (title + body), comment-ID, review-ID",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return its exit code (0 clean, 1 findings, 2 error)."""
    args = _parser().parse_args(argv)
    try:
        if args.command == "denylist":
            return _denylist_cmd(args)
        if args.command == "report":
            return _report_cmd(args)
        return _scan(args)
    except GitleaksMissing:
        message = _GITLEAKS_HINT
    except (ListError, RuntimeError, RevisionError, _ConfigError) as exc:
        message = str(exc)
    except subprocess.CalledProcessError as exc:
        if exc.cmd[0] == "gh":
            what = " ".join(exc.cmd[1:3])
            message = f"gh {what} failed (exit {exc.returncode})"
        else:
            command = exc.cmd[3] if len(exc.cmd) > 3 else "git"
            message = f"git {command} failed with exit code {exc.returncode}"
    except OSError as exc:
        message = f"{exc.strerror}: {exc.filename}"
    print(f"pii_guard: error: {message}", file=sys.stderr)
    return 2
