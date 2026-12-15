"""The distribution and command are ``zof-neutral``; the importable package is ``zof_neutral``."""

from __future__ import annotations

import re
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
# Spelled in two parts so this file doesn't match itself.
_DASHED = re.compile(r'(?:"-m",\s*"|\bpython[\d.]* -m )' + r"zof-neutral\b(?!-)")
_SKIPPED_DIRS = {".git", ".venv", "node_modules", "build", "dist", "target"}


def test_no_python_module_is_run_by_the_distribution_name() -> None:
    found = []
    for top in (".claude", ".github", "deploy", "dev", "scripts", "sdks", "tests", "zof_neutral"):
        for path in (_REPO_ROOT / top).rglob("*"):
            if path.suffix not in {".py", ".sh", ".yml", ".yaml"} or _SKIPPED_DIRS & set(
                path.parts
            ):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            found += [
                f"{path.relative_to(_REPO_ROOT)}:{text.count(chr(10), 0, match.start()) + 1}"
                for match in _DASHED.finditer(text)
            ]
    assert not found, "`python -m` needs the package name, zof_neutral: " + ", ".join(found)
