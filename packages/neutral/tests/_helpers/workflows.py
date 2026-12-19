"""CI files under ``.github`` for the tests that pin their behaviour."""

from __future__ import annotations

import functools
from typing import Any

import pytest
import yaml

from tests._helpers.repo_paths import REPO_ROOT


def ci_file_or_none(relative: str) -> str | None:
    """Return a repo file such as ``.github/model-usage.json``, or ``None`` when absent.

    For collection-time parametrisation, where a skip would take the whole module with it.
    """
    path = REPO_ROOT / relative
    return path.read_text(encoding="utf-8") if path.is_file() else None


def read_ci_file(relative: str) -> str:
    """Return a repo file, skipping when this checkout lacks it (the public repo ships part of CI).

    Call it at module level only when every test in the module needs the file; otherwise call it
    inside the tests that do, so the rest still run.
    """
    text = ci_file_or_none(relative)
    if text is None:
        pytest.skip(f"{relative} is not part of this checkout", allow_module_level=True)
    return text


def read_workflow(name: str) -> str:
    """Return ``.github/workflows/<name>``, skipping the calling test when it is absent."""
    return read_ci_file(f".github/workflows/{name}")


@functools.cache
def _parsed_workflow(name: str) -> Any:
    return yaml.safe_load(read_workflow(name))


def load_workflow(name: str) -> Any:
    """Return the parsed ``.github/workflows/<name>``, skipping the calling test when absent."""
    return _parsed_workflow(name)
