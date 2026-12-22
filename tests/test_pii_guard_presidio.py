"""Tests for the Presidio NER layer (``pii_guard.presidio_layer``)."""

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from pii_guard import cli, presidio_layer
from pii_guard.findings import Finding
from pii_guard.lists import Allowlist
from pii_guard.targets import ScanTarget
from pii_seeds import assert_no_leak, person_name

REPO_GITLEAKS = Path(__file__).resolve().parent.parent / ".gitleaks.toml"


@dataclass
class _Result:
    entity_type: str
    start: int
    end: int


class _FakeAnalyzer:
    """Return a PERSON span wherever ``needle`` occurs; record each call."""

    def __init__(self, needle: str) -> None:
        self.needle = needle
        self.calls: list[dict[str, Any]] = []

    def analyze(
        self,
        *,
        text: str,
        language: str,
        entities: list[str],
        allow_list: list[str],
        score_threshold: float,
    ) -> list[Any]:
        self.calls.append(
            {
                "language": language,
                "entities": entities,
                "allow_list": allow_list,
                "score_threshold": score_threshold,
            }
        )
        results: list[Any] = []
        start = text.find(self.needle)
        while start != -1:
            results.append(_Result("PERSON", start, start + len(self.needle)))
            start = text.find(self.needle, start + 1)
        return results


def test_presidio_scanner_maps_results_with_fake_analyzer() -> None:
    name = person_name()
    analyzer = _FakeAnalyzer(name)
    scan = presidio_layer.presidio_scanner(analyzer, Allowlist())
    findings = scan(ScanTarget("notes.md", f"intro\nPaid by {name}\n", None))
    assert findings == [Finding("notes.md", 2, "person", "presidio", len(name))]
    call = analyzer.calls[0]
    assert call["language"] == "en"
    assert call["entities"] == list(presidio_layer.ENTITIES)
    assert call["score_threshold"] == presidio_layer.SCORE_THRESHOLD
    assert_no_leak(repr(findings), name)


@pytest.mark.parametrize("path", ["body", "title", "a/b.py", "x.yaml", "c.toml"])
def test_presidio_scans_text_like_paths(path: str) -> None:
    name = person_name()
    scan = presidio_layer.presidio_scanner(_FakeAnalyzer(name), Allowlist())
    assert len(scan(ScanTarget(path, name, None))) == 1


@pytest.mark.parametrize("path", ["data.csv", "img.svg", "Makefile", "uv.lock"])
def test_presidio_skips_non_text_paths(path: str) -> None:
    name = person_name()
    analyzer = _FakeAnalyzer(name)
    scan = presidio_layer.presidio_scanner(analyzer, Allowlist())
    assert scan(ScanTarget(path, name, None)) == []
    assert analyzer.calls == []


def test_presidio_respects_allowlist_values_and_paths() -> None:
    name = person_name()
    other = name + "x"
    analyzer = _FakeAnalyzer(name)
    scan = presidio_layer.presidio_scanner(
        analyzer, Allowlist(literals=(name.upper(),), path_globs=("docs/*",))
    )
    assert scan(ScanTarget("a.md", name, None)) == []
    assert analyzer.calls[0]["allow_list"] == [name.upper()]
    assert scan(ScanTarget("docs/x.md", other, None)) == []
    assert len(analyzer.calls) == 1


def test_presidio_scans_notebook_cells() -> None:
    name = person_name()
    nb = {"cells": [{"source": "x = 1"}, {"source": ["a\n", f"by {name}\n"]}]}
    scan = presidio_layer.presidio_scanner(_FakeAnalyzer(name), Allowlist())
    findings = scan(ScanTarget("k.ipynb", json.dumps(nb), None))
    assert findings == [Finding("k.ipynb", 2, "person", "presidio", len(name), 1)]


def test_presidio_scans_invalid_notebook_as_text() -> None:
    name = person_name()
    scan = presidio_layer.presidio_scanner(_FakeAnalyzer(name), Allowlist())
    findings = scan(ScanTarget("k.ipynb", f"{{ not json\n{name}\n", None))
    assert findings == [Finding("k.ipynb", 2, "person", "presidio", len(name))]


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


def test_presidio_import_error_exits_two(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    shutil.copy(REPO_GITLEAKS, root / ".gitleaks.toml")
    monkeypatch.chdir(root)
    monkeypatch.delenv("PII_DENYLIST", raising=False)
    monkeypatch.delenv("PII_DENYLIST_FILE", raising=False)

    def missing() -> presidio_layer.Analyzer:
        raise ImportError("No module named 'presidio_analyzer'")

    monkeypatch.setattr(presidio_layer, "build_analyzer", missing)
    body = tmp_path / "body.txt"
    body.write_text("hi\n", encoding="utf-8")
    assert cli.main(["scan", "--text", str(body), "--presidio"]) == 2
    err = capsys.readouterr().err
    assert "install with `uv sync --group pii`" in err
    assert "presidio_analyzer" not in err


@pytest.mark.pii
def test_real_presidio_catches_seeded_name() -> None:
    # The honorific keeps spaCy from reading an invented name as a LOCATION
    # (or nothing): without it about 1 in 5 seeded names is missed.
    name = person_name()
    text = f"Statement prepared for Mr. {name} at 742 Evergreen-style lane\n"
    scan = presidio_layer.presidio_scanner(presidio_layer.build_analyzer(), Allowlist())
    findings = scan(ScanTarget("body", text, None))
    assert any(f.rule == "person" and f.layer == "presidio" for f in findings), [
        (f.rule, f.line, f.length) for f in findings
    ]
    assert_no_leak(repr(findings), name)
