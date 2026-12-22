"""The server image carries git: it reads every Land push's pack itself."""

from __future__ import annotations

import re

from tests._helpers.repo_paths import REPO_ROOT


def test_the_server_runtime_stage_installs_git() -> None:
    dockerfile = (REPO_ROOT / "deploy/docker/Dockerfile").read_text()
    stage = dockerfile.split("AS server-runtime", 1)[1].split("\nFROM ", 1)[0]

    assert re.search(r"apt-get install[^\n]*\bgit\b", stage)
