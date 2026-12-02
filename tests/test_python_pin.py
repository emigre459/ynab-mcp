"""``.python-version`` pins a Python MINOR, never a patch.

CI reads ``.python-version`` into ``actions/setup-python``, which only installs
patches built for the runner's OS image. When ``ubuntu-latest`` moved to Ubuntu
26.04, the old ``3.13.5`` pin had no build there and every Python job failed at
setup. A minor-only pin (``3.13``) lets setup-python take the newest patch built
for each image and lets a developer's ``uv`` use any 3.13 it knows, so new images
and older local uv installs both keep working. ``requires-python`` sets the floor.
"""

from __future__ import annotations

import json
import re
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_PIN_FILE = _REPO / ".python-version"
_PYPROJECT = _REPO / "pyproject.toml"
_MANIFEST = (
    "https://raw.githubusercontent.com/actions/python-versions/main/"
    "versions-manifest.json"
)


def _pin() -> str:
    return _PIN_FILE.read_text().strip()


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _satisfies_requires_python(version: str) -> bool:
    spec = tomllib.loads(_PYPROJECT.read_text())["project"]["requires-python"]
    for clause in spec.split(","):
        match = re.fullmatch(r"\s*(>=|<)\s*([\d.]+)\s*", clause)
        assert match, f"unexpected requires-python clause {clause!r}"
        op, bound = match.groups()
        ok = (
            _version(version) >= _version(bound)
            if op == ">="
            else _version(version) < _version(bound)
        )
        if not ok:
            return False
    return True


def test_python_version_pins_a_minor_not_a_patch() -> None:
    assert re.fullmatch(r"3\.\d+", _pin()), (
        f".python-version is {_pin()!r}: pin the minor (e.g. '3.13') so CI's "
        "setup-python can take the newest patch built for each runner image"
    )


def test_newest_patch_of_the_pinned_minor_satisfies_requires_python() -> None:
    try:
        with urllib.request.urlopen(_MANIFEST, timeout=20) as response:  # nosec B310
            manifest = json.load(response)
    except (urllib.error.URLError, TimeoutError) as exc:
        pytest.skip(f"setup-python's version manifest is unreachable: {exc}")
    prefix = _pin() + "."
    patches = [
        e["version"]
        for e in manifest
        if e["version"].startswith(prefix) and re.fullmatch(r"[\d.]+", e["version"])
    ]
    assert patches, f"no {_pin()}.x release in setup-python's manifest"
    newest = max(patches, key=_version)
    assert _satisfies_requires_python(
        newest
    ), f"CI would install Python {newest}, which requires-python rejects"
