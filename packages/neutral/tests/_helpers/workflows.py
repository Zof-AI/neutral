"""CI files under ``.github`` for the tests that pin their behaviour."""

from __future__ import annotations

import pytest

from tests._helpers.repo_paths import REPO_ROOT


def read_ci_file(relative: str) -> str:
    """Return a repo file such as ``.github/dependabot-automerge.json``, skipping when absent.

    The public repository ships only part of the CI configuration these tests pin.
    """
    path = REPO_ROOT / relative
    if not path.is_file():
        pytest.skip(f"{relative} is not part of this checkout", allow_module_level=True)
    return path.read_text(encoding="utf-8")


def read_workflow(name: str) -> str:
    """Return ``.github/workflows/<name>``, skipping the caller when this checkout lacks it."""
    return read_ci_file(f".github/workflows/{name}")
