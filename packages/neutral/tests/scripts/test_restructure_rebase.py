"""Test for ``scripts/restructure/rebase_onto_new_layout.sh`` against the committed move map."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT

_TOOLS = REPO_ROOT / "scripts" / "restructure"
_SCRIPT = "scripts/restructure/rebase_onto_new_layout.sh"


def _run(repo: Path, *cmd: str, code: int = 0) -> str:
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
    assert result.returncode == code, result.stdout + result.stderr
    return result.stdout if code == 0 else result.stderr


def _commit(repo: Path, message: str, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    _run(repo, "git", "add", "-A")
    _run(repo, "git", "commit", "-q", "-m", message)


_LINES = [f"line_{n} = {n}" for n in range(20)]


def _old_layout(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(repo, "git", "init", "-q", "-b", "main")
    _commit(
        repo,
        "old layout",
        {
            "zof_neutral/cli_auth.py": "\n".join(_LINES) + "\n",
            "zof_neutral/server/app.py": "app = 1\n",
            "web/src/main.ts": "export {};\n",
        },
    )
    return repo


def _branch_work(repo: Path) -> str:
    _run(repo, "git", "switch", "-q", "-c", "feature")
    _commit(
        repo,
        "branch work",
        {
            "zof_neutral/cli_auth.py": "\n".join([*_LINES[:10], "added = True", *_LINES[10:]])
            + "\n",
            "zof_neutral/server/new_mod.py": "new = 1\n",
            "web/src/x.ts": "export const x = 1;\n",
        },
    )
    return _run(repo, "git", "rev-parse", "feature")


def _move(repo: Path) -> None:
    """Tag the old layout, then move it and add the script, which the old layout lacks."""
    _run(repo, "git", "switch", "-q", "main")
    _run(repo, "git", "tag", "restructure/pre-move")
    for old, new in (
        ("zof_neutral", "packages/neutral/src/zof_neutral"),
        ("web", "apps/web"),
    ):
        (repo / new).parent.mkdir(parents=True, exist_ok=True)
        _run(repo, "git", "mv", old, new)
    shutil.copytree(_TOOLS, repo / "scripts" / "restructure")
    _commit(repo, "move", {})
    _run(repo, "git", "tag", "restructure/move")


def _assert_relocated(repo: Path, before: str) -> None:
    package = repo / "packages" / "neutral" / "src" / "zof_neutral"
    assert "added = True" in (package / "cli_auth.py").read_text()
    assert "<<<<<<<" not in (package / "cli_auth.py").read_text()
    assert (package / "server" / "new_mod.py").read_text() == "new = 1\n"
    assert (repo / "apps" / "web" / "src" / "x.ts").read_text() == "export const x = 1;\n"
    assert not (repo / "zof_neutral").exists()
    assert not (repo / "web").exists()
    assert _run(repo, "git", "branch", "--show-current").strip() == "feature-relayout"
    assert _run(repo, "git", "rev-parse", "feature") == before


def test_rebase_script_relocates_branch_changes(tmp_path: Path) -> None:
    repo = _old_layout(tmp_path)
    before = _branch_work(repo)
    _move(repo)

    out = _run(repo, "bash", _SCRIPT, "feature")

    assert "uv sync --extra all --group dev" in out
    assert "unmapped" not in out
    _assert_relocated(repo, before)


@pytest.mark.parametrize("detached", [False, True])
def test_rebase_script_continues_after_an_ordinary_conflict(
    tmp_path: Path, detached: bool
) -> None:
    repo = _old_layout(tmp_path)
    before = _branch_work(repo)
    _run(repo, "git", "switch", "-q", "main")
    other = "\n".join([*_LINES[:10], "other = True", *_LINES[10:]]) + "\n"
    _commit(repo, "same line on main", {"zof_neutral/cli_auth.py": other})
    _move(repo)
    if detached:
        _run(repo, "git", "switch", "-q", "--detach", "main")

    stopped = _run(repo, "bash", _SCRIPT, "feature", code=1)
    _run(repo, "git", "checkout", "-q", "--ours", "zof_neutral/cli_auth.py")
    _commit(repo, "resolve", {})
    commands = [line.split() for line in stopped.splitlines() if line.startswith("  ")]
    assert len(commands) == 2
    for command in commands:
        _run(repo, *command)

    _assert_relocated(repo, before)
    assert "relayout-relayout" not in _run(repo, "git", "branch", "--list")


def test_rebase_script_follows_modules_that_moved_inside_the_package(tmp_path: Path) -> None:
    repo = _old_layout(tmp_path)
    _run(repo, "git", "switch", "-q", "-c", "feature")
    _commit(
        repo,
        "branch work",
        {
            "zof_neutral/cli_auth.py": "\n".join([*_LINES, "from .server import app"]) + "\n",
            "zof_neutral/runtime/new_mod.py": "from ..server import app\n",
            "zof_neutral/server/uses.py": (
                'from zof_neutral.cli_auth import line_1\nPATCH = "zof_neutral.cli_auth.line_2"\n'
            ),
        },
    )
    _run(repo, "git", "switch", "-q", "main")
    _commit(repo, "runtime", {"zof_neutral/runtime/__init__.py": ""})
    _run(repo, "git", "tag", "restructure/pre-move")
    (repo / "packages/neutral/src").mkdir(parents=True)
    _run(repo, "git", "mv", "zof_neutral", "packages/neutral/src/zof_neutral")
    package = repo / "packages/neutral/src/zof_neutral"
    (package / "cli").mkdir()
    (package / "runner").mkdir()
    _run(repo, "git", "mv", f"{package}/cli_auth.py", f"{package}/cli/auth.py")
    _run(repo, "git", "mv", f"{package}/runtime", f"{package}/runner/runtime")
    (package / "_moved_modules.py").write_text(
        "MOVED_MODULES: dict[str, str] = {\n"
        '    "zof_neutral.cli_auth": "zof_neutral.cli.auth",\n'
        '    "zof_neutral.runtime": "zof_neutral.runner.runtime",\n'
        "}\n"
    )
    shutil.copytree(_TOOLS, repo / "scripts" / "restructure")
    for stage in (repo / "scripts/restructure/groups").glob("*.toml"):
        stage.unlink()
    _commit(repo, "move", {})
    _run(repo, "git", "tag", "restructure/move")

    _run(repo, "bash", _SCRIPT, "feature")

    assert (package / "cli/auth.py").read_text().endswith("from zof_neutral.server import app\n")
    assert (package / "runner/runtime/new_mod.py").read_text() == (
        "from zof_neutral.server import app\n"
    )
    assert (package / "server/uses.py").read_text() == (
        'from zof_neutral.cli.auth import line_1\nPATCH = "zof_neutral.cli.auth.line_2"\n'
    )
