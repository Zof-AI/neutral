"""Settings, commands and installs made before the modules moved must keep working until 1.0."""

from __future__ import annotations

import importlib.metadata
import os
import subprocess
import sys

import pytest

from zof_neutral.spec import legacy_names


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONWARNINGS"}
    return subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, env=env, timeout=120
    )


@pytest.mark.parametrize(
    "handler",
    [
        "zof_neutral.policies.function.make_fixed_action_callable",
        "zof_neutral.policies.builtins.safety",
        "zof_neutral.inner.nessie.policies",
    ],
)
def test_a_saved_policy_handler_is_left_alone(handler: str) -> None:
    assert legacy_names.module_path(handler) == handler


def test_the_saved_git_credential_helper_prints_no_warning() -> None:
    for args in (
        ("-m", "zof_neutral.git_credential_github", "--help"),
        ("-Ic", "from zof_neutral.git_credential_github import main"),
        ("-Ic", "import zof_neutral.git_credential_github as g; g.main"),
    ):
        result = _run(*args)
        assert (result.returncode, result.stderr) == (0, "")


def test_the_check_an_older_versions_upgrade_runs_still_answers() -> None:
    result = _run(
        "-c", "from zof_neutral.update_check import _read_installed_wheel_info as r; r()"
    )
    assert (result.returncode, result.stderr) == (0, "")


def test_the_console_script_and_the_module_start_the_cli() -> None:
    scripts = {
        e.name: e.value
        for e in importlib.metadata.distribution("zof-neutral").entry_points
        if e.group == "console_scripts"
    }
    assert scripts == {"zof-neutral": "zof_neutral.cli:main"}
    result = _run("-P", "-m", "zof_neutral.cli", "--help")
    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("Usage: python -m zof_neutral.cli ")
