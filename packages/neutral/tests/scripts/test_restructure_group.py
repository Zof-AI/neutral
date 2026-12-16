"""Tests for ``scripts/restructure/group.py``, which replays the module moves."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT

_SCRIPT = REPO_ROOT / "scripts" / "restructure" / "group.py"
_PKG = "packages/neutral/src/zof_neutral"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    files = {
        f"{_PKG}/__init__.py": "",
        f"{_PKG}/_moved_modules.py": "MOVED_MODULES: dict[str, str] = {}\n\n# --- finder\n",
        f"{_PKG}/errors.py": "E = 1\n",
        f"{_PKG}/proc_log.py": "from .errors import E\nX = 1\n",
        f"{_PKG}/old_pkg/__init__.py": "from .part import P\n",
        f"{_PKG}/old_pkg/part.py": "from ..errors import E\nfrom . import other\nP = 1\n",
        f"{_PKG}/old_pkg/other.py": "",
        f"{_PKG}/telemetry/__init__.py": "",
        f"{_PKG}/user.py": (
            "from zof_neutral import errors, proc_log\n"
            "from zof_neutral import proc_log as log\n"
            "from zof_neutral.old_pkg import other, P\n"
            "from .old_pkg.part import P as Q  # noqa: F401\n"
            'PATCH = "zof_neutral.proc_log.X"\n'
            'LABEL = "zof_neutral.proc_log.kept"\n'
            "OTHER = zof_neutral.proc_log_extra\n"
        ),
        "docs/a.md": "See `zof_neutral/proc_log.py` and zof_neutral/old_pkg/part.py.\n",
    }
    for rel, body in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    tools = tmp_path / "scripts" / "restructure"
    tools.mkdir(parents=True)
    (tools / "group.py").write_text(_SCRIPT.read_text())
    (tools / "stored_labels.txt").write_text("zof_neutral.proc_log.kept\n")
    (tools / "file_arith.txt").write_text("")
    (tools / "stage.toml").write_text(
        '[modules]\nproc_log = "telemetry.proc_log"\nold_pkg = "telemetry.new_pkg"\n'
    )
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    return tmp_path


def _run(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "scripts/restructure/group.py", "scripts/restructure/stage.toml"],
        cwd=repo,
        capture_output=True,
        text=True,
    )


def test_every_kind_of_use_follows_the_move(repo: Path) -> None:
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert (repo / _PKG / "user.py").read_text() == (
        "from zof_neutral import errors\nfrom zof_neutral.telemetry import proc_log\n"
        "from zof_neutral.telemetry import proc_log as log\n"
        "from zof_neutral.telemetry.new_pkg import other, P\n"
        "from zof_neutral.telemetry.new_pkg.part import P as Q  # noqa: F401\n"
        'PATCH = "zof_neutral.telemetry.proc_log.X"\n'
        'LABEL = "zof_neutral.proc_log.kept"\n'
        "OTHER = zof_neutral.proc_log_extra\n"
    )
    moved = repo / _PKG / "telemetry"
    assert (moved / "proc_log.py").read_text() == "from zof_neutral.errors import E\nX = 1\n"
    assert (moved / "new_pkg" / "__init__.py").read_text() == "from .part import P\n"
    assert (moved / "new_pkg" / "part.py").read_text() == (
        "from zof_neutral.errors import E\nfrom . import other\nP = 1\n"
    )
    assert (repo / "docs" / "a.md").read_text() == (
        "See `zof_neutral/telemetry/proc_log.py` and zof_neutral/telemetry/new_pkg/part.py.\n"
    )
    table = (repo / _PKG / "_moved_modules.py").read_text()
    assert '"zof_neutral.proc_log": "zof_neutral.telemetry.proc_log",' in table


def test_a_file_that_counts_parents_cannot_change_depth(repo: Path) -> None:
    (repo / "scripts/restructure/file_arith.txt").write_text(f"{_PKG}/proc_log.py\n")
    result = _run(repo)
    assert result.returncode != 0
    assert "count parents" in result.stderr
    assert (repo / _PKG / "proc_log.py").exists()


def _stage(repo: Path, text: str) -> None:
    (repo / "scripts/restructure/stage.toml").write_text(text)


def test_a_name_other_versions_run_stays_only_where_a_stage_says_so(repo: Path) -> None:
    (repo / _PKG / "cmd.py").write_text(
        'A = "-m zof_neutral.proc_log"\nB = "zof_neutral.proc_log"\n'
    )
    _git(repo, "add", "-A")
    _stage(
        repo,
        '[modules]\nproc_log = "telemetry.proc_log"\n[[old_ok]]\n'
        f'file = "{_PKG}/cmd.py"\nname = "zof_neutral.proc_log"\nnear = "-m "\n',
    )
    assert _run(repo).returncode == 0
    assert (repo / _PKG / "cmd.py").read_text() == (
        'A = "-m zof_neutral.proc_log"\nB = "zof_neutral.telemetry.proc_log"\n'
    )


def test_an_entry_point_group_keeps_its_name_while_its_module_moves(repo: Path) -> None:
    (repo / _PKG / "cmd.py").write_text(
        'GROUP = "zof_neutral.proc_log"\nfrom zof_neutral.proc_log import X\n'
    )
    _git(repo, "add", "-A")
    _stage(repo, 'labels = ["zof_neutral.proc_log"]\n[modules]\nproc_log = "telemetry.proc_log"\n')
    assert _run(repo).returncode == 0
    assert (repo / _PKG / "cmd.py").read_text() == (
        'GROUP = "zof_neutral.proc_log"\nfrom zof_neutral.telemetry.proc_log import X\n'
    )


def test_joined_paths_follow_only_under_src(repo: Path) -> None:
    (repo / _PKG / "cmd.py").write_text(
        'A = ROOT / "src" / "zof_neutral" / "proc_log.py"\n'
        'B = tmp / "zof_neutral" / "proc_log.py"\n'
    )
    _git(repo, "add", "-A")
    assert _run(repo).returncode == 0
    assert (repo / _PKG / "cmd.py").read_text() == (
        'A = ROOT / "src" / "zof_neutral" / "telemetry" / "proc_log.py"\n'
        'B = tmp / "zof_neutral" / "proc_log.py"\n'
    )


@pytest.mark.skip(reason="no stage in this release turns a module into a package")
def test_a_module_becomes_a_package_without_changing_how_it_is_started(repo: Path) -> None:
    (repo / "scripts/restructure/move_map.py").write_text(
        (_SCRIPT.parent / "move_map.py").read_text()
    )
    (repo / _PKG / "app.py").write_text("def run() -> None: ...\n")
    (repo / _PKG / "cmd.py").write_text(
        "import zof_neutral.app as a\n"
        "from zof_neutral import app\n"
        "from zof_neutral.app import run\n"
        'PATCH = "zof_neutral.app.run"\n'
        'START = ["-m", "zof_neutral.app"]\n'
        'SCRIPT = "zof_neutral.app:run"\n'
    )
    _git(repo, "add", "-A")
    _stage(
        repo,
        '[package]\napp = "main"\n[[write]]\n'
        f'file = "{_PKG}/app/__init__.py"\ntext = "# thin\\n"\n',
    )
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert (repo / _PKG / "app" / "main.py").read_text() == "def run() -> None: ...\n"
    assert (repo / _PKG / "app" / "__init__.py").read_text() == "# thin\n"
    assert (repo / _PKG / "cmd.py").read_text() == (
        "import zof_neutral.app.main as a\n"
        "from zof_neutral.app import main as app\n"
        "from zof_neutral.app.main import run\n"
        'PATCH = "zof_neutral.app.main.run"\n'
        'START = ["-m", "zof_neutral.app"]\n'
        'SCRIPT = "zof_neutral.app:run"\n'
    )
