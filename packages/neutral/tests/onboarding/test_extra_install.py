"""Tests for ``packages/neutral/src/zof_neutral/onboarding/extra_install.py``."""

from __future__ import annotations

import tomllib
from types import SimpleNamespace

import pytest

from tests._helpers.repo_paths import REPO_ROOT
from zof_neutral.onboarding import extra_install
from zof_neutral.onboarding.antigravity_auth import ANTIGRAVITY_EXTRA
from zof_neutral.onboarding.copilot_auth import COPILOT_EXTRA
from zof_neutral.onboarding.cursor_auth import CURSOR_EXTRA
from zof_neutral.onboarding.extra_install import (
    _installed_vcs_url,
    _is_uv_tool_install,
    extra_install_command,
    extra_install_display,
)

# -- _is_uv_tool_install() --------------------------------------------------


@pytest.mark.parametrize(
    "prefix, expected",
    [
        # Default Linux/macOS layout
        ("/home/user/.local/share/uv/tools/zof_neutral/bin/python", True),
        # Windows layout (forward-slash normalized)
        ("C:/Users/user/AppData/Local/uv/tools/zof_neutral/Scripts/python", True),
        # Regular virtualenv — not a uv tool install
        ("/home/user/repos/zof_neutral/.venv", False),
        # System Python
        ("/usr", False),
        # pipx venv (should NOT be detected as uv tool)
        ("/home/user/.local/pipx/venvs/zof_neutral/bin/python", False),
    ],
    ids=["linux-uv-tool", "windows-uv-tool", "venv", "system", "pipx"],
)
def test_is_uv_tool_install(monkeypatch: pytest.MonkeyPatch, prefix: str, expected: bool) -> None:
    monkeypatch.setattr(extra_install.sys, "prefix", prefix)
    assert _is_uv_tool_install() is expected


# -- _installed_vcs_url() ----------------------------------------------------


def test_installed_vcs_url_git_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """Surfaces the ``vcs_url`` recorded for a git-source install."""
    url = "git+https://github.com/Zof-AI/zof-neutral.git"
    monkeypatch.setattr(
        "zof_neutral.update_check._read_installed_wheel_info",
        lambda: SimpleNamespace(vcs_url=url),
    )
    assert _installed_vcs_url() == url


@pytest.mark.parametrize(
    "info",
    [SimpleNamespace(vcs_url=None), None],
    ids=["registry-install", "not-installed"],
)
def test_installed_vcs_url_none(monkeypatch: pytest.MonkeyPatch, info: object) -> None:
    """Returns ``None`` for registry installs and when the dist is absent."""
    monkeypatch.setattr("zof_neutral.update_check._read_installed_wheel_info", lambda: info)
    assert _installed_vcs_url() is None


# -- extra_install_command() -------------------------------------------------


def test_extra_install_command_uv_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry uv tool venv produces the ``uv tool install --with`` argv."""
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: True)
    monkeypatch.setattr(extra_install, "_installed_vcs_url", lambda: None)
    cmd = extra_install_command("cursor")
    assert cmd == [
        "uv",
        "tool",
        "install",
        "--with",
        "zof-neutral[cursor]",
        "zof-neutral",
        "--force",
    ]


def test_extra_install_command_uv_tool_git_source(monkeypatch: pytest.MonkeyPatch) -> None:
    """A git-source uv tool install reinstalls from that source, not PyPI."""
    url = "git+https://github.com/Zof-AI/zof-neutral.git"
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: True)
    monkeypatch.setattr(extra_install, "_installed_vcs_url", lambda: url)
    cmd = extra_install_command("cursor")
    assert cmd == ["uv", "tool", "install", "--force", f"zof-neutral[cursor] @ {url}"]


def test_extra_install_command_uv_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """With uv on PATH (non-tool), produces ``uv pip install`` for this interpreter."""
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(extra_install.sys, "executable", "/opt/venv/bin/python")
    cmd = extra_install_command("antigravity")
    assert cmd == [
        "uv",
        "pip",
        "install",
        "--python",
        "/opt/venv/bin/python",
        "zof-neutral[antigravity]",
    ]


def test_extra_install_command_uv_on_path_targets_running_interpreter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``uv pip install`` is pinned to the running interpreter, not the active venv.

    Regression test: a Homebrew/pipx/system install with ``uv`` merely on PATH
    has no active virtualenv for ``uv pip install`` to discover, so the bare
    form fails with "No virtual environment found" and the extra never lands.
    ``--python sys.executable`` also keeps the install off an unrelated
    virtualenv that happens to be active in the user's shell.
    """
    brew_python = "/opt/homebrew/Cellar/zof_neutral/0.8.2/libexec/bin/python"
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: "/opt/homebrew/bin/uv")
    monkeypatch.setattr(extra_install.sys, "executable", brew_python)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    cmd = extra_install_command("copilot")
    assert cmd == ["uv", "pip", "install", "--python", brew_python, "zof-neutral[copilot]"]


def test_extra_install_command_pip_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without uv, falls back to this interpreter's pip."""
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: None)
    cmd = extra_install_command("copilot")
    assert cmd == [
        extra_install.sys.executable,
        "-P",
        "-m",
        "pip",
        "install",
        "zof-neutral[copilot]",
    ]


# -- extra_install_display() -------------------------------------------------


def test_extra_install_display_matches_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The display string is a shell-safe rendering of the command argv."""
    monkeypatch.setattr(extra_install, "_is_uv_tool_install", lambda: False)
    monkeypatch.setattr(extra_install.shutil, "which", lambda name: "/usr/bin/uv")
    display = extra_install_display("cursor")
    assert "zof-neutral[cursor]" in display
    assert display.startswith("uv")


# -- extra names stay in sync with pyproject packaging -----------------------


@pytest.mark.parametrize(
    "extra",
    [CURSOR_EXTRA, ANTIGRAVITY_EXTRA, COPILOT_EXTRA],
    ids=["cursor", "antigravity", "copilot"],
)
def test_harness_extra_is_a_real_pyproject_extra(extra: str) -> None:
    """Each harness ``*_EXTRA`` must name a real ``optional-dependencies`` key.

    The install command interpolates the constant into ``zof-neutral[<extra>]``; a
    typo or a rename in ``pyproject.toml`` would silently produce a command that
    installs a nonexistent extra. This ties the code's name to the packaging.
    """
    pyproject = REPO_ROOT / "pyproject.toml"
    if not pyproject.is_file():
        # Installed wheel with no source tree — nothing to check.
        return
    extras = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"][
        "optional-dependencies"
    ]
    assert extra in extras, (
        f"{extra!r} is not a declared optional-dependencies extra in "
        f"pyproject.toml (have: {sorted(extras)})"
    )
