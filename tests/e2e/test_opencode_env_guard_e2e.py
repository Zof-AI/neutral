"""A real ``opencode serve`` proves the env-guard plugin loaded, or the start is refused.

Opt-in like the wire-contract e2e: set ``ZOF_NEUTRAL_E2E_OPENCODE_NATIVE=1`` with
``opencode`` 2.0.x on ``PATH``. No model credential is needed.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

from zof_neutral.harnesses.opencode_native import app_server
from zof_neutral.harnesses.opencode_native.app_server import (
    OpenCodeEnvGuardError,
    OpenCodeNativeServer,
    OpenCodeVersionError,
)
from zof_neutral.harnesses.opencode_native.bridge import (
    env_guard_ready_path,
    write_opencode_env_guard_plugin,
    xdg_config_home_for_bridge_dir,
)
from zof_neutral.harnesses.opencode_native.provider import (
    build_opencode_config,
    write_opencode_provider_config,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("ZOF_NEUTRAL_E2E_OPENCODE_NATIVE") != "1" or shutil.which("opencode") is None,
    reason="needs `opencode` 2.0.x on PATH and ZOF_NEUTRAL_E2E_OPENCODE_NATIVE=1",
)


def _bridge(tmp_path: Path, *, with_guard: bool) -> tuple[Path, Path]:
    bridge = tmp_path / "bridge"
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True)
    plugins = [str(write_opencode_env_guard_plugin(bridge))] if with_guard else []
    config = build_opencode_config(
        model=None, gateway=None, mcp_servers={}, plugin_paths=plugins, instructions=None
    )
    write_opencode_provider_config(xdg_config_home_for_bridge_dir(bridge), config)
    return bridge, workspace


async def test_real_server_with_the_guard_starts(tmp_path: Path) -> None:
    bridge, workspace = _bridge(tmp_path, with_guard=True)
    server = OpenCodeNativeServer(
        bridge_dir=bridge,
        workspace=workspace,
        extra_env={"ZOF_NEUTRAL_OC_PROVIDER_KEY": "e2e-placeholder"},
        env_guard=True,
    )
    try:
        try:
            await server.start()
        except OpenCodeVersionError as exc:
            pytest.skip(f"installed opencode is outside the supported pin: {exc}")
        assert env_guard_ready_path(bridge).is_file()
    finally:
        await server.close()


async def test_real_server_without_the_guard_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_server, "_ENV_GUARD_TIMEOUT_S", 5.0)
    bridge, workspace = _bridge(tmp_path, with_guard=False)
    server = OpenCodeNativeServer(bridge_dir=bridge, workspace=workspace, env_guard=True)
    try:
        with pytest.raises(OpenCodeEnvGuardError):
            await server.start()
    except OpenCodeVersionError as exc:
        pytest.skip(f"installed opencode is outside the supported pin: {exc}")
    assert server.process is None
