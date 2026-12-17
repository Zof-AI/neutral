"""``just dev`` builds the supervisor from this checkout, so every path to it must exist."""

from __future__ import annotations

import re

import pytest

from tests._helpers.repo_paths import REPO_ROOT

# Either spelling, so a path left behind by a folder rename is caught.
SUPERVISOR_PATH = re.compile(r"\b(?:scripts|dev)/zof[-_]neutral[-_]dev\b")


@pytest.mark.parametrize(
    "source",
    [
        "justfile",
        "CONTRIBUTING.md",
        "scripts/zof_neutral_dev/README.md",
        ".github/dependabot.yml",
    ],
)
def test_supervisor_paths_exist(source: str) -> None:
    paths = set(SUPERVISOR_PATH.findall((REPO_ROOT / source).read_text()))
    assert paths, f"{source} no longer names the supervisor's folder"
    missing = sorted(path for path in paths if not (REPO_ROOT / path / "Cargo.toml").is_file())
    assert missing == [], f"{source} points at folders that don't exist"
