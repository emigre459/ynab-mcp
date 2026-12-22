"""Tests for the issue/PR text scan report (``pii_guard.github_report``).

No test calls the real ``gh``: every ``upsert_report`` call gets a fake runner
that records argv and answers the comment/label reads from in-memory state.
"""

import json
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from pii_guard import cli, github_report
from pii_guard.findings import Finding
from pii_guard.github_report import (
    LABEL,
    MARKER,
    render_comment,
    render_resolved,
    upsert_report,
)
from pii_guard.lists import Allowlist
from pii_seeds import assert_no_leak, card_number, routing_number

REPO = "octo/example"
REPO_GITLEAKS = Path(__file__).resolve().parent.parent / ".gitleaks.toml"

FINDINGS: list[dict[str, Any]] = [
    {
        "path": "body",
        "line": 3,
        "cell": None,
        "rule": "card-luhn",
        "layer": "checksum",
        "length": 16,
    },
    {
        "path": "title",
        "line": 1,
        "cell": None,
        "rule": "aba-routing",
        "layer": "checksum",
        "length": 9,
    },
]


class FakeGh:
    """Stand-in for ``subprocess.run`` that models one issue's comments/labels."""

    def __init__(
        self,
        comments: list[dict[str, Any]] | None = None,
        labels: list[str] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self.inputs: list[str | None] = []
        self.comments = comments or []
        self.labels = labels or []

    def __call__(self, argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        self.inputs.append(kwargs.get("input"))
        stdout = ""
        if argv[:2] == ["gh", "api"] and "--paginate" in argv:
            path = next(a for a in argv if a.startswith("repos/"))
            if path.endswith("/comments"):
                stdout = "".join(json.dumps(c) + "\n" for c in self.comments)
            elif path.endswith("/labels"):
                stdout = "".join(json.dumps({"name": n}) + "\n" for n in self.labels)
        return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")

    def api_calls(self, method: str) -> list[list[str]]:
        return [c for c in self.calls if c[:2] == ["gh", "api"] and method in c]


def _bot_comment(cid: int, body: str) -> dict[str, Any]:
    return {
        "id": cid,
        "body": body,
        "user": {"login": "github-actions[bot]", "type": "Bot"},
    }


# --- rendering ------------------------------------------------------------------


def test_render_comment_has_marker_mention_and_no_value() -> None:
    card = card_number()
    # A stray value-bearing key must never reach the rendered comment.
    findings = [{**FINDINGS[0], "match": card}, FINDINGS[1]]
    text = render_comment(findings, maintainer="octocat", source="body")
    assert text.startswith(MARKER)
    assert "@octocat" in text
    assert "- `body` / line 3: checksum/card-luhn (16 chars)" in text
    assert "- `title` / line 1: checksum/aba-routing (9 chars)" in text
    assert "edit" in text.lower()
    assert_no_leak(text, card)


def test_render_resolved_keeps_marker_and_drops_findings() -> None:
    text = render_resolved("body")
    assert text.startswith(MARKER)
    assert "resolved" in text.lower()
    assert "card-luhn" not in text


# --- upsert -----------------------------------------------------------------------


def test_upsert_creates_comment_and_label() -> None:
    gh = FakeGh()
    upsert_report(REPO, 7, FINDINGS, maintainer="octocat", source="body", runner=gh)

    label_create = [c for c in gh.calls if c[:3] == ["gh", "label", "create"]]
    assert len(label_create) == 1
    assert LABEL in label_create[0] and "--force" in label_create[0]
    assert ["--repo", REPO] == label_create[0][-2:]

    add = [c for c in gh.api_calls("POST") if c[-1].startswith("labels[]")]
    assert add and f"repos/{REPO}/issues/7/labels" in add[0]
    assert add[0][-1] == f"labels[]={LABEL}"

    posts = [c for c in gh.api_calls("POST") if c[-1] == "body=@-"]
    assert len(posts) == 1 and f"repos/{REPO}/issues/7/comments" in posts[0]
    body = gh.inputs[gh.calls.index(posts[0])]
    assert body is not None and body.startswith(MARKER) and "@octocat" in body
    assert not gh.api_calls("PATCH")


def test_upsert_updates_existing_comment_by_marker() -> None:
    gh = FakeGh(
        comments=[
            # A human quoting the marker is not our comment.
            {"id": 1, "body": f"{MARKER} quoted", "user": {"type": "User"}},
            _bot_comment(2, "unrelated bot comment"),
            _bot_comment(
                3, render_comment(FINDINGS[:1], maintainer="o", source="body")
            ),
            # Another source's report is left alone.
            _bot_comment(
                4, render_comment(FINDINGS, maintainer="o", source="comment-9")
            ),
        ]
    )
    upsert_report(REPO, 7, FINDINGS, maintainer="octocat", source="body", runner=gh)

    patches = gh.api_calls("PATCH")
    assert len(patches) == 1
    assert f"repos/{REPO}/issues/comments/3" in patches[0]
    assert not [c for c in gh.api_calls("POST") if c[-1] == "body=@-"]
    body = gh.inputs[gh.calls.index(patches[0])]
    assert body is not None and "aba-routing" in body


def test_upsert_resolves_and_removes_label_when_clean() -> None:
    gh = FakeGh(
        comments=[
            _bot_comment(3, render_comment(FINDINGS, maintainer="o", source="body"))
        ],
        labels=[LABEL, "bug"],
    )
    upsert_report(REPO, 7, [], maintainer="octocat", source="body", runner=gh)

    patches = gh.api_calls("PATCH")
    assert len(patches) == 1 and f"repos/{REPO}/issues/comments/3" in patches[0]
    body = gh.inputs[gh.calls.index(patches[0])]
    assert body == render_resolved("body")
    deletes = gh.api_calls("DELETE")
    assert len(deletes) == 1
    assert f"repos/{REPO}/issues/7/labels/{LABEL}" in deletes[0]
    assert not [c for c in gh.calls if c[:3] == ["gh", "label", "create"]]


def test_upsert_keeps_label_while_another_source_is_open() -> None:
    gh = FakeGh(
        comments=[
            _bot_comment(3, render_comment(FINDINGS, maintainer="o", source="body")),
            _bot_comment(
                4, render_comment(FINDINGS, maintainer="o", source="comment-9")
            ),
        ],
        labels=[LABEL],
    )
    upsert_report(REPO, 7, [], maintainer="octocat", source="body", runner=gh)
    assert len(gh.api_calls("PATCH")) == 1
    assert not gh.api_calls("DELETE")


def test_upsert_resolved_without_label_skips_delete() -> None:
    gh = FakeGh(
        comments=[
            _bot_comment(3, render_comment(FINDINGS, maintainer="o", source="body"))
        ],
        labels=["bug"],
    )
    upsert_report(REPO, 7, [], maintainer="octocat", source="body", runner=gh)
    assert len(gh.api_calls("PATCH")) == 1
    assert not gh.api_calls("DELETE")


def test_upsert_already_resolved_is_left_alone() -> None:
    gh = FakeGh(comments=[_bot_comment(3, render_resolved("body"))], labels=[])
    upsert_report(REPO, 7, [], maintainer="octocat", source="body", runner=gh)
    assert not gh.api_calls("PATCH")
    assert not gh.api_calls("DELETE")


def test_upsert_noop_when_clean_and_no_comment() -> None:
    gh = FakeGh(comments=[_bot_comment(2, "unrelated")])
    upsert_report(REPO, 7, [], maintainer="octocat", source="body", runner=gh)
    # Only the read of the comment list happened.
    assert all("--paginate" in c for c in gh.calls)
    assert len(gh.calls) == 1


def test_upsert_never_edits_body() -> None:
    for gh, findings in (
        (FakeGh(), FINDINGS),
        (
            FakeGh(
                comments=[
                    _bot_comment(
                        3, render_comment(FINDINGS, maintainer="o", source="body")
                    )
                ],
                labels=[LABEL],
            ),
            [],
        ),
    ):
        upsert_report(REPO, 7, findings, maintainer="o", source="body", runner=gh)
        for call in gh.calls:
            assert call[:3] not in (["gh", "issue", "edit"], ["gh", "pr", "edit"])
            assert "--body" not in call
            if "PATCH" in call:
                endpoint = next(a for a in call if a.startswith("repos/"))
                assert endpoint.startswith(f"repos/{REPO}/issues/comments/")
                assert endpoint != f"repos/{REPO}/issues/7"


def test_upsert_rejects_malformed_source() -> None:
    with pytest.raises(ValueError, match="source"):
        upsert_report(REPO, 7, [], maintainer="o", source="a -->b", runner=FakeGh())


# --- CLI: report subcommand ---------------------------------------------------------


def test_cli_report_reads_findings_and_calls_upsert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[tuple[Any, ...]] = []

    def fake_upsert(
        repo: str, number: int, findings: list[dict[str, Any]], **kwargs: Any
    ) -> None:
        seen.append((repo, number, findings, kwargs))

    monkeypatch.setattr(cli, "upsert_report", fake_upsert)
    file = tmp_path / "findings.json"
    file.write_text(json.dumps(FINDINGS), encoding="utf-8")
    argv = ["report", "--repo", REPO, "--number", "7", "--kind", "pr"]
    argv += ["--findings", str(file), "--maintainer", "octocat"]
    argv += ["--source", "review-5"]
    assert cli.main(argv) == 0
    assert seen == [
        (
            REPO,
            7,
            FINDINGS,
            {"maintainer": "octocat", "source": "review-5", "kind": "pr"},
        )
    ]


def test_cli_report_bad_findings_file_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    file = tmp_path / "findings.json"
    file.write_text("{not json", encoding="utf-8")
    argv = ["report", "--repo", REPO, "--number", "7", "--kind", "issue"]
    argv += ["--findings", str(file), "--maintainer", "octocat"]
    assert cli.main(argv) == 2
    assert "findings" in capsys.readouterr().err


def test_cli_report_gh_failure_exits_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing(*args: Any, **kwargs: Any) -> None:
        raise subprocess.CalledProcessError(1, ["gh", "api", "repos/x"])

    monkeypatch.setattr(cli, "upsert_report", failing)
    file = tmp_path / "findings.json"
    file.write_text("[]", encoding="utf-8")
    argv = ["report", "--repo", REPO, "--number", "7", "--kind", "issue"]
    argv += ["--findings", str(file), "--maintainer", "octocat"]
    assert cli.main(argv) == 2
    assert "gh api repos/x failed" in capsys.readouterr().err


def _failing_runner(stderr: str) -> Any:
    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
        if "--paginate" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
        raise subprocess.CalledProcessError(1, argv, output="", stderr=stderr)

    return run


def test_upsert_gh_failure_carries_stderr() -> None:
    with pytest.raises(github_report.GhError) as info:
        upsert_report(
            REPO,
            7,
            FINDINGS,
            maintainer="o",
            source="body",
            runner=_failing_runner(
                "HTTP 403: Resource not accessible by integration\n"
            ),
        )
    message = str(info.value)
    assert message.startswith("gh label create possible-pii")
    assert "(exit 1)" in message
    assert "HTTP 403: Resource not accessible by integration" in message
    assert isinstance(info.value, RuntimeError)


def test_upsert_gh_failure_truncates_stderr_to_500_chars() -> None:
    with pytest.raises(github_report.GhError) as info:
        upsert_report(
            REPO,
            7,
            FINDINGS,
            maintainer="o",
            source="body",
            runner=_failing_runner("x" * 2000),
        )
    message = str(info.value)
    assert "x" * 500 in message
    assert "x" * 501 not in message


def test_cli_report_gh_error_message_includes_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    real = github_report.upsert_report

    def with_failing_runner(*args: Any, **kwargs: Any) -> None:
        real(*args, runner=_failing_runner("HTTP 404: Not Found"), **kwargs)

    monkeypatch.setattr(cli, "upsert_report", with_failing_runner)
    file = tmp_path / "findings.json"
    file.write_text(json.dumps(FINDINGS), encoding="utf-8")
    argv = ["report", "--repo", REPO, "--number", "7", "--kind", "issue"]
    argv += ["--findings", str(file), "--maintainer", "octocat"]
    assert cli.main(argv) == 2
    err = capsys.readouterr().err
    assert "pii_guard: error: gh label create" in err
    assert "HTTP 404: Not Found" in err


# --- Review Focus 5: CRLF body and title-only text scans -----------------------------


@pytest.fixture
def scan_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide a repo root with ``.gitleaks.toml``; gitleaks itself is stubbed."""
    root = tmp_path / "root"
    root.mkdir()
    shutil.copy(REPO_GITLEAKS, root / ".gitleaks.toml")
    monkeypatch.setattr(cli, "_repo_root", lambda: root)

    def no_gitleaks(
        files: Mapping[str, str], allowlist: Allowlist, **kwargs: Any
    ) -> list[Finding]:
        return []

    monkeypatch.setattr(cli, "run_gitleaks", no_gitleaks)
    for var in ("PII_DENYLIST", "PII_DENYLIST_FILE", "CI"):
        monkeypatch.delenv(var, raising=False)
    return root


def test_text_scan_crlf_and_title_only(
    scan_root: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card, routing = card_number(), routing_number()

    # CRLF body: the card sits on the 4th visible line, and is reported there.
    body = tmp_path / "body.txt"
    body.write_bytes(f"one\r\ntwo\r\n\r\npay {card} now\r\nfive".encode())
    title = tmp_path / "title.txt"
    title.write_bytes(b"")
    rc = cli.main(
        ["scan", "--text", str(body), "--title", str(title), "--format", "json"]
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert_no_leak(out, card)
    assert [(f["path"], f["line"], f["rule"]) for f in json.loads(out)] == [
        ("body", 4, "card-luhn")
    ]

    # Empty body (the workflow's printf of a null body) + seeded title.
    body.write_bytes(b"")
    title.write_bytes(f"Re: {routing}\r\n".encode())
    rc = cli.main(
        ["scan", "--text", str(body), "--title", str(title), "--format", "json"]
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert_no_leak(out, routing)
    assert [(f["path"], f["line"], f["rule"]) for f in json.loads(out)] == [
        ("title", 1, "aba-routing")
    ]

    # Both empty: clean, exit 0, empty JSON list (report then no-ops).
    title.write_bytes(b"")
    rc = cli.main(
        ["scan", "--text", str(body), "--title", str(title), "--format", "json"]
    )
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == []


def test_module_exposes_constants() -> None:
    assert github_report.MARKER == "<!-- pii-guard -->"
    assert github_report.LABEL == "possible-pii"
