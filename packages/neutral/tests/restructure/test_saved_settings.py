"""Settings, commands and installs made before the modules moved must keep working until 1.0."""

from __future__ import annotations

import importlib.metadata
import os
import subprocess
import sys

import pytest

from zof_neutral._moved_modules import MOVED_MODULES
from zof_neutral.sandbox.providers import registry
from zof_neutral.spec import legacy_names

_LAUNCHERS = [
    meta.launcher_class
    for meta in registry._builtin_contribution().providers.values()
    if registry._provider_module_available(meta.launcher_class)
]


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONWARNINGS"}
    return subprocess.run(
        [sys.executable, *args], capture_output=True, text=True, env=env, timeout=120
    )


@pytest.mark.parametrize("current", _LAUNCHERS)
@pytest.mark.parametrize("prefix", ["zof_neutral", "omnigent"])
def test_a_saved_launcher_class_loads_the_same_class(current: str, prefix: str) -> None:
    saved = current.replace("zof_neutral.sandbox.providers.", f"{prefix}.onboarding.sandboxes.")
    assert saved != current
    assert registry._load_object(saved) is registry._load_object(current)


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


@pytest.mark.parametrize(
    "module",
    [
        "zof_neutral.git_credential_github",
        "zof_neutral.runtime.harnesses._runner",
        "zof_neutral.native.native_cost_popup",
    ],
)
def test_a_command_saved_with_the_old_name_still_runs(module: str) -> None:
    new = next(
        MOVED_MODULES[old] + module[len(old) :]
        for old in sorted(MOVED_MODULES, key=len, reverse=True)
        if module == old or module.startswith(old + ".")
    )
    before, after = _run("-m", module, "--help"), _run("-m", new, "--help")
    assert before.returncode == 0, before.stderr
    assert before.stdout == after.stdout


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


def test_importing_a_cli_helper_does_not_load_every_command() -> None:
    result = _run(
        "-c",
        "import sys, zof_neutral.cli.common, zof_neutral.sandbox.providers.types\n"
        "assert 'zof_neutral.cli.app' not in sys.modules\n"
        "assert 'zof_neutral.sandbox.inner_sandbox' not in sys.modules\n",
    )
    assert result.returncode == 0, result.stderr


def test_plugins_still_register_claude_launchers_under_the_same_group() -> None:
    from zof_neutral.harnesses.claude_launcher import CLAUDE_LAUNCHER_ENTRY_POINT_GROUP

    assert CLAUDE_LAUNCHER_ENTRY_POINT_GROUP == "zof_neutral.claude_launcher"
