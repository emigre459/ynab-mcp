"""gitleaks layer: pattern rules run through the ``gitleaks`` binary.

gitleaks runs with ``--redact`` so neither its report nor this module ever
holds a matched value; findings carry only a length.
"""

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from pii_guard.findings import Finding
from pii_guard.lists import Allowlist


class GitleaksMissing(Exception):
    """The gitleaks binary is not installed."""


def _glob_to_regex(glob: str) -> str:
    """Translate an fnmatch-style glob to an anchored RE2-safe regex.

    Matches ``fnmatchcase`` as used by ``Allowlist.allows_path``: ``*`` spans
    ``/`` as well, ``?`` is one character, ``[...]`` is a character class.
    """
    out: list[str] = []
    i, n = 0, len(glob)
    while i < n:
        ch = glob[i]
        i += 1
        if ch == "*":
            out.append(".*")
        elif ch == "?":
            out.append(".")
        elif ch == "[":
            j = i
            if j < n and glob[j] == "!":
                j += 1
            if j < n and glob[j] == "]":
                j += 1
            while j < n and glob[j] != "]":
                j += 1
            if j >= n:
                out.append(r"\[")
            else:
                body = glob[i:j].replace("\\", "\\\\")
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append(f"[{body}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
    return "".join(out)


def _toml_str(value: str) -> str:
    """Return ``value`` as a TOML basic string."""
    out = []
    for ch in value:
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def build_config(base: Path, allowlist: Allowlist, root: Path | None = None) -> str:
    """Build the generated gitleaks config extending the repo config.

    Args:
        base: Absolute path to the repo's ``.gitleaks.toml``.
        allowlist: Literals and path globs to exempt.
        root: Scan directory; gitleaks reports paths under it, so path
            regexes are anchored to it. Omit to anchor at the path start.

    Returns
    -------
        TOML text with one global allowlist.
    """
    prefix = "^" + (re.escape(str(root)) + "/" if root is not None else "")
    regexes = [re.escape(lit) for lit in allowlist.literals]
    paths = [prefix + _glob_to_regex(g) + "$" for g in allowlist.path_globs]
    lines = ["[extend]", f"path = {_toml_str(str(base))}", ""]
    if regexes or paths:
        lines += ["[[allowlists]]", 'regexTarget = "match"']
        if regexes:
            lines.append("regexes = [" + ", ".join(_toml_str(r) for r in regexes) + "]")
        if paths:
            lines.append("paths = [" + ", ".join(_toml_str(p) for p in paths) + "]")
        lines.append("")
    return "\n".join(lines)


def _to_findings(report: object, root: Path) -> list[Finding]:
    """Map a gitleaks JSON report to findings, dropping every value field."""
    if not isinstance(report, list):
        return []
    findings: list[Finding] = []
    for item in report:
        file = str(item["File"])
        try:
            rel = Path(file).relative_to(root).as_posix()
        except ValueError:
            rel = Path(file).as_posix()
        length = int(item["EndColumn"]) - int(item["StartColumn"]) + 1
        findings.append(
            Finding(
                rel, int(item["StartLine"]), str(item["RuleID"]), "gitleaks", length
            )
        )
    return findings


def run_gitleaks(
    files: Mapping[str, str],
    allowlist: Allowlist,
    *,
    base_config: Path,
    binary: str = "gitleaks",
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> list[Finding]:
    """Scan ``files`` (path to text) with gitleaks.

    Raises
    ------
        GitleaksMissing: If ``binary`` is not on PATH.
        RuntimeError: If gitleaks fails or writes an unreadable report.
    """
    if shutil.which(binary) is None:
        raise GitleaksMissing("gitleaks not found; install it (brew install gitleaks)")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        scan = root / "scan"
        for rel, text in files.items():
            target = scan / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8", newline="")
        config = root / "config.toml"
        config.write_text(
            build_config(base_config.resolve(), allowlist, root=scan), encoding="utf-8"
        )
        report = root / "report.json"
        cmd = [
            binary,
            "dir",
            str(scan),
            "-c",
            str(config),
            "--redact",
            "--no-banner",
            "--exit-code",
            "0",
            "-f",
            "json",
            "-r",
            str(report),
        ]
        proc = runner(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"gitleaks failed with exit code {proc.returncode}")
        try:
            data = json.loads(report.read_text(encoding="utf-8") or "[]")
        except FileNotFoundError:
            data = []
        except (OSError, ValueError):
            raise RuntimeError("gitleaks report unreadable") from None
        return _to_findings(data, scan)
