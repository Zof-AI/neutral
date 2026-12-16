"""No child process the Neutral server starts inherits a Control Plane bearer."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from tests._helpers.repo_paths import REPO_ROOT
from tests.deploy.test_databricks_app_lakebase_cold_start import (  # noqa: F401 — registers the fixture
    _APP_MODULE,
    _patch_migrations,
    _stub_downstream_boot,
    boot_exit_codes,
)
from zof_neutral.inner import _proc
from zof_neutral.runner.identity import strip_runner_auth_secrets
from zof_neutral.server import web_ui_freshness
from zof_neutral.server import zof_instance_credential as instance
from zof_neutral.server.zof_instance_credential import control_plane_bearer, take_env_credentials

OVERRIDE = "zni_" + "f4K3" * 10 + "abc"
SHARED = "fake-shared-control-plane-token"
STRAY = "zni_fake-short"
BEARER_NAMES = (
    "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL",
    "ZOF_CONTROL_PLANE_TOKEN",
    "ZOF_TEST_STRAY_VALUE",
)
_REPO_ROOT = REPO_ROOT
_PRINT_ENV = "import json, os; print(json.dumps(dict(os.environ)))"


@pytest.fixture(autouse=True)
def _fake_bearers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", OVERRIDE)
    monkeypatch.setenv("ZOF_CONTROL_PLANE_TOKEN", SHARED)
    monkeypatch.setenv("ZOF_TEST_STRAY_VALUE", STRAY)
    monkeypatch.setenv("ZOF_TEST_KEPT_VALUE", "kept")
    instance.configure(None)


def _git_child_env(tmp_path: Path) -> dict[str, str]:
    """The env of a child that the server's git helper starts, through a shell alias."""
    alias = f"alias.zofenv=!{shlex.quote(sys.executable)} -c {shlex.quote(_PRINT_ENV)}"
    completed = web_ui_freshness._git(tmp_path, "-c", alias, "zofenv")
    assert completed is not None and completed.returncode == 0, completed
    return json.loads(completed.stdout)


def _isolated_child_env() -> dict[str, str]:
    completed = _proc.run_isolated(
        [sys.executable, "-c", _PRINT_ENV], capture_output=True, text=True, timeout=30
    )
    return json.loads(completed.stdout)


def _mcp_child_env() -> dict[str, str]:
    """A stdio MCP server with its own env overlays the full parent env (tools/mcp.py)."""
    env = strip_runner_auth_secrets(os.environ) | {"MCP_OWN": "1"}
    completed = subprocess.run(
        [sys.executable, "-c", _PRINT_ENV], env=env, capture_output=True, text=True, check=True
    )
    return json.loads(completed.stdout)


async def _asyncio_child_env() -> dict[str, str]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _PRINT_ENV, stdout=asyncio.subprocess.PIPE
    )
    stdout, _ = await process.communicate()
    return json.loads(stdout)


def _children(tmp_path: Path) -> dict[str, dict[str, str]]:
    return {
        "git": _git_child_env(tmp_path),
        "run_isolated": _isolated_child_env(),
        "mcp_stdio_env": _mcp_child_env(),
        "asyncio": asyncio.run(_asyncio_child_env()),
    }


def _assert_no_bearer(children: dict[str, dict[str, str]]) -> None:
    for path, env in children.items():
        assert env.get("ZOF_TEST_KEPT_VALUE") == "kept", path
        leaked = [name for name in BEARER_NAMES if name in env]
        assert not leaked, f"{path} child inherited {leaked}"
        assert not any(value.startswith("zni_") for value in env.values()), path


def test_the_server_command_keeps_bearers_out_of_every_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """`zof-neutral server` startup, then children started the server's usual ways."""
    import uvicorn.server

    from zof_neutral.cli import cli

    observed: dict[str, Any] = {}

    def serve(self: Any, **kwargs: Any) -> None:
        observed["children"] = _children(tmp_path)
        observed["bearer"] = asyncio.run(control_plane_bearer())

    monkeypatch.setattr(uvicorn.server.Server, "run", serve)
    names_before = set(os.environ)
    try:
        result = CliRunner().invoke(
            cli,
            [
                "server",
                "--port",
                "0",
                "--database-uri",
                f"sqlite:///{tmp_path / 'server.db'}",
                "--artifact-location",
                str(tmp_path / "artifacts"),
            ],
        )
    finally:
        # The command sets server defaults, such as the local credential cipher, straight into
        # os.environ. Left there, they change how a later boot in this session starts.
        for name in set(os.environ) - names_before:
            del os.environ[name]

    assert result.exit_code == 0, result.exception or result.output
    _assert_no_bearer(observed["children"])
    assert observed["bearer"] == OVERRIDE  # the server itself still has it


def test_the_docker_entrypoint_takes_bearers_before_it_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sys.path.insert(0, str(_REPO_ROOT))
    try:
        entrypoint = importlib.import_module("deploy.docker.entrypoint")
    finally:
        sys.path.remove(str(_REPO_ROOT))
    observed: dict[str, Any] = {}

    def resolve_config() -> Any:
        observed["children"] = _children(tmp_path)
        raise RuntimeError("stop after the startup step")

    monkeypatch.setattr(entrypoint, "_resolve_config", resolve_config)
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    with pytest.raises(SystemExit):
        entrypoint.main()

    _assert_no_bearer(observed["children"])


def test_the_databricks_app_takes_bearers_before_it_starts(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The Databricks Apps entry point boots at import; children start during its migrations."""
    exit_codes = request.getfixturevalue("boot_exit_codes")
    observed: dict[str, Any] = {}

    def migrate(_attempt: int) -> None:
        observed["children"] = _children(tmp_path)

    _patch_migrations(monkeypatch, migrate)
    _stub_downstream_boot(monkeypatch)
    importlib.import_module(_APP_MODULE)

    assert exit_codes == []
    _assert_no_bearer(observed["children"])
    assert asyncio.run(control_plane_bearer()) == OVERRIDE  # the app itself still has it


def test_taking_keeps_the_bearer_for_the_server(tmp_path: Path) -> None:
    take_env_credentials()

    _assert_no_bearer(_children(tmp_path))
    assert asyncio.run(control_plane_bearer()) == OVERRIDE


def test_taking_falls_back_to_the_shared_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL")
    take_env_credentials()

    assert "ZOF_CONTROL_PLANE_TOKEN" not in os.environ
    assert asyncio.run(control_plane_bearer()) == SHARED


def test_a_malformed_override_still_fails_closed_after_taking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", "zni_not-a-credential")
    take_env_credentials()

    assert "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL" not in os.environ
    assert asyncio.run(control_plane_bearer()) is None  # never the shared token


def test_a_second_take_keeps_what_the_first_took() -> None:
    take_env_credentials()
    take_env_credentials()

    assert not any(name in os.environ for name in BEARER_NAMES)
    assert asyncio.run(control_plane_bearer()) == OVERRIDE
