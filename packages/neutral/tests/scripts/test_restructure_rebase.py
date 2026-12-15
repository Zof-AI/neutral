"""Test for ``scripts/restructure/rebase_onto_new_layout.sh`` against the committed move map."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT

_TOOLS = REPO_ROOT / "scripts" / "restructure"


def _run(repo: Path, *cmd: str) -> str:
    env = {
        **os.environ,
        # The script calls python3; the map needs this interpreter's tomllib.
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    result = subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _commit(repo: Path, message: str, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    _run(repo, "git", "add", "-A")
    _run(repo, "git", "commit", "-q", "-m", message)


@pytest.mark.parametrize("branch", ["feature", "feature-relayout"])
def test_rebase_script_relocates_branch_changes(tmp_path: Path, branch: str) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(repo, "git", "init", "-q", "-b", "main")
    lines = [f"line_{n} = {n}" for n in range(20)]
    _commit(
        repo,
        "old layout",
        {
            "zof_neutral/cli_auth.py": "\n".join(lines) + "\n",
            "zof_neutral/server/app.py": "app = 1\n",
            "web/src/main.ts": "export {};\n",
        },
    )
    _run(repo, "git", "tag", "restructure/pre-move")

    _run(repo, "git", "switch", "-q", "-c", branch)
    _commit(
        repo,
        "branch work",
        {
            "zof_neutral/cli_auth.py": "\n".join([*lines[:10], "added = True", *lines[10:]])
            + "\n",
            "zof_neutral/server/new_mod.py": "new = 1\n",
            "web/src/x.ts": "export const x = 1;\n",
        },
    )

    _run(repo, "git", "switch", "-q", "main")
    for old, new in (
        ("zof_neutral", "packages/neutral/src/zof_neutral"),
        ("web", "apps/web"),
    ):
        (repo / new).parent.mkdir(parents=True, exist_ok=True)
        _run(repo, "git", "mv", old, new)
    _run(repo, "git", "commit", "-q", "-m", "move")
    _run(repo, "git", "tag", "restructure/move")

    out = _run(repo, "bash", str(_TOOLS / "rebase_onto_new_layout.sh"), branch)

    package = repo / "packages" / "neutral" / "src" / "zof_neutral"
    assert "added = True" in (package / "cli_auth.py").read_text()
    assert (package / "server" / "new_mod.py").read_text() == "new = 1\n"
    assert (repo / "apps" / "web" / "src" / "x.ts").read_text() == "export const x = 1;\n"
    assert not (repo / "zof_neutral").exists()
    assert not (repo / "web").exists()
    assert "<<<<<<<" not in (package / "cli_auth.py").read_text()
    assert "uv sync --extra all --group dev" in out
    assert _run(repo, "git", "branch", "--show-current").strip() == "feature-relayout"
    # The author's own branch stays as it was; a rerun continues on the copy.
    assert "zof_neutral/server/new_mod.py" in _run(
        repo, "git", "ls-tree", "-r", "--name-only", branch
    )
    assert "feature-relayout-relayout" not in _run(repo, "git", "branch", "--list")
