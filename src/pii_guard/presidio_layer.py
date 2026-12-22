"""Presidio NER layer: names, addresses, phones and emails in text-like files.

Runs only with ``scan --presidio`` (CI) and needs the ``pii`` dependency group
(``uv sync --group pii``). Only :func:`build_analyzer` imports Presidio, so the
rest of this module is testable with a fake analyzer and no extra install.
"""

from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any, Protocol

from pii_guard.findings import Finding
from pii_guard.lists import Allowlist
from pii_guard.targets import ScanTarget
from pii_guard.text_scan import notebook_segments

ENTITIES = (
    "PERSON",
    "PHONE_NUMBER",
    "EMAIL_ADDRESS",
    "LOCATION",
    "US_BANK_NUMBER",
    "CREDIT_CARD",
)
SCORE_THRESHOLD: float = 0.6

_TEXT_SUFFIXES = frozenset(
    {".md", ".txt", ".py", ".ipynb", ".json", ".toml", ".yml", ".yaml"}
)
_TEXT_LABELS = frozenset({"body", "title"})
_MODEL = "en_core_web_lg"


class Analyzer(Protocol):
    """The slice of ``presidio_analyzer.AnalyzerEngine`` this layer uses."""

    def analyze(
        self,
        *,
        text: str,
        language: str,
        entities: list[str],
        allow_list: list[str],
        score_threshold: float,
    ) -> list[Any]:
        """Return results with ``.entity_type``, ``.start`` and ``.end``."""
        ...


def build_analyzer() -> Analyzer:  # pragma: no cover - needs the pii group
    """Build a Presidio analyzer backed by spaCy's ``en_core_web_lg``.

    Returns
    -------
        A ready ``AnalyzerEngine``.

    Raises
    ------
        ImportError: If Presidio or the spaCy model is not installed.
    """
    from presidio_analyzer import AnalyzerEngine
    from presidio_analyzer.nlp_engine import NlpEngineProvider

    config = {
        "nlp_engine_name": "spacy",
        "models": [{"lang_code": "en", "model_name": _MODEL}],
    }
    try:
        engine = NlpEngineProvider(nlp_configuration=config).create_engine()
    except OSError as exc:  # spaCy raises OSError for a missing model
        raise ImportError(f"spaCy model {_MODEL} is not installed") from exc
    analyzer: Analyzer = AnalyzerEngine(nlp_engine=engine, supported_languages=["en"])
    return analyzer


def _is_text_like(path: str) -> bool:
    """Return whether ``path`` is a text target or a text-like file."""
    return path in _TEXT_LABELS or PurePosixPath(path).suffix.lower() in _TEXT_SUFFIXES


def _segments(target: ScanTarget) -> list[tuple[int | None, str]]:
    """Split a target into ``(cell, text)`` pieces; notebooks go cell by cell.

    A ``.ipynb`` that is not notebook JSON is scanned whole as raw text.
    """
    if target.path.endswith(".ipynb"):
        try:
            return [(cell, text) for cell, text in notebook_segments(target.text)]
        except ValueError:
            pass
    return [(None, target.text)]


def presidio_scanner(
    analyzer: Analyzer, allowlist: Allowlist
) -> Callable[[ScanTarget], list[Finding]]:
    """Wrap an analyzer as a scanner that turns its results into findings.

    Args:
        analyzer: A Presidio ``AnalyzerEngine`` or a test double.
        allowlist: Known-safe values (passed to Presidio and re-checked
            case-insensitively) and paths (skipped entirely).

    Returns
    -------
        A function mapping a target to ``presidio`` findings, ruled by the
        lower-cased entity type; non-text paths yield no findings.
    """
    allow = list(allowlist.literals)

    def scan(target: ScanTarget) -> list[Finding]:
        if not _is_text_like(target.path) or allowlist.allows_path(target.path):
            return []
        findings: list[Finding] = []
        for cell, text in _segments(target):
            results = analyzer.analyze(
                text=text,
                language="en",
                entities=list(ENTITIES),
                allow_list=allow,
                score_threshold=SCORE_THRESHOLD,
            )
            for r in results:
                if allowlist.allows_value(text[r.start : r.end]):
                    continue
                findings.append(
                    Finding(
                        path=target.path,
                        line=text.count("\n", 0, r.start) + 1,
                        rule=r.entity_type.lower(),
                        layer="presidio",
                        length=r.end - r.start,
                        cell=cell,
                    )
                )
        return findings

    return scan
