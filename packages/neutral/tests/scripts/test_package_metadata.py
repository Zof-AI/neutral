"""Package metadata: the authors field, and NOTICE and LICENSE kept byte-identical."""

from __future__ import annotations

import hashlib
import tomllib
from pathlib import Path

_ROOT = next(
    p
    for p in Path(__file__).resolve().parents
    if (p / "NOTICE").is_file() and (p / "pnpm-workspace.yaml").is_file()
)

# Recorded from origin/dev; NOTICE and LICENSE must never change.
# NOTICE re-pinned after its Modal and Daytona credits left with their adapters (owner-approved 2026-12-21).
# Dependency credits for the Databricks SDK packages removed (owner-approved 2026-12-21).
_NOTICE_SHA256 = "045427f856ba52a22b0a29c47cb45a0280fd00bbc21acd9af8a962059250268c"
_LICENSE_SHA256 = "a6cba85bc92e0cff7a450b1d873c0eaa2e9fc96bf472df0247a26bec77bf3ff9"


def test_authors_are_zof() -> None:
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert project["authors"] == [{"name": "Zof AI, Inc."}]


def test_notice_and_license_untouched() -> None:
    assert hashlib.sha256((_ROOT / "NOTICE").read_bytes()).hexdigest() == _NOTICE_SHA256
    assert hashlib.sha256((_ROOT / "LICENSE").read_bytes()).hexdigest() == _LICENSE_SHA256
