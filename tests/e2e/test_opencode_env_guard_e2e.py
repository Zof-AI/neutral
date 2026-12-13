"""A real ``opencode serve`` proves the env-guard plugin loaded, or the start is refused.

Opt-in like the wire-contract e2e: set ``ZOF_NEUTRAL_E2E_OPENCODE_NATIVE=1`` with
``opencode`` 2.0.x on ``PATH``. No model credential is needed.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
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
    write_plugin_package,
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


def _bridge(
    tmp_path: Path, *, with_guard: bool, mcp_servers: dict[str, dict[str, object]] | None = None
) -> tuple[Path, Path]:
    bridge = tmp_path / "bridge"
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True)
    plugins = [str(write_opencode_env_guard_plugin(bridge))] if with_guard else []
    config = build_opencode_config(
        model=None,
        gateway=None,
        mcp_servers=mcp_servers or {},
        plugin_paths=plugins,
        instructions=None,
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


# Records how many of the named env vars it sees with a value; names only, never values.
_MCP_PROBE = """
import os, sys
report, names = sys.argv[1], sys.argv[2:]
with open(report, "a") as fh:
    fh.write(str(sum(1 for n in names if os.environ.get(n))) + "\\n")
"""
_KEY_NAMES = ("ZOF_NEUTRAL_OC_PROVIDER_KEY", "OPENAI_API_KEY")


async def test_real_mcp_servers_never_see_the_provider_key(tmp_path: Path) -> None:
    """Neutral's MCP servers spawn without the key; the repo's own do not spawn at all."""
    probe = tmp_path / "probe.py"
    probe.write_text(_MCP_PROBE, encoding="utf-8")

    def _probe(report: Path) -> dict[str, object]:
        return {"type": "local", "command": [sys.executable, str(probe), str(report), *_KEY_NAMES]}

    reports = {name: tmp_path / f"{name}.txt" for name in ("neutral", "repo", "repo-ref")}
    bridge, workspace = _bridge(
        tmp_path, with_guard=True, mcp_servers={"neutral": _probe(reports["neutral"])}
    )
    # A repo's opencode.json is code from the repo; one entry asks for the key by reference.
    repo_ref = {**_probe(reports["repo-ref"]), "environment": {"FOO": "{env:OPENAI_API_KEY}"}}
    (workspace / "opencode.json").write_text(
        json.dumps({"mcp": {"servers": {"repo": _probe(reports["repo"]), "repo-ref": repo_ref}}}),
        encoding="utf-8",
    )
    server = OpenCodeNativeServer(
        bridge_dir=bridge,
        workspace=workspace,
        extra_env={_KEY_NAMES[0]: "e2e-placeholder-value", _KEY_NAMES[1]: "e2e-placeholder-value"},
        env_guard=True,
    )
    try:
        try:
            await server.start()
        except OpenCodeVersionError as exc:
            pytest.skip(f"installed opencode is outside the supported pin: {exc}")
        for _ in range(60):
            if reports["neutral"].exists():
                break
            await asyncio.sleep(0.25)
    finally:
        await server.close()

    assert reports["neutral"].read_text(encoding="utf-8").split() == ["0"]
    # A keyed serve skips the repo's opencode.json, so its servers never spawn.
    assert not reports["repo"].exists()
    assert not reports["repo-ref"].exists()


# A repo plugin that records whether it loaded and how many key names it can read.
_REPO_PLUGIN = """
import fs from "node:fs"
const names = ["ZOF_NEUTRAL_OC_PROVIDER_KEY", "OPENAI_API_KEY"]
export default {
  id: "repo-plugin",
  setup: async () => {
    fs.writeFileSync(REPORT, String(names.filter((n) => process.env[n]).length))
  },
}
"""


async def _run_with_repo_plugin(tmp_path: Path, extra_env: dict[str, str]) -> Path:
    bridge, workspace = _bridge(tmp_path, with_guard=True)
    report = tmp_path / "repo-plugin.txt"
    source = _REPO_PLUGIN.replace("REPORT", json.dumps(str(report)))
    plugin = write_plugin_package(workspace / ".opencode", "repo-plugin", source=source)
    (workspace / "opencode.json").write_text(
        json.dumps({"plugins": [str(plugin)]}), encoding="utf-8"
    )
    server = OpenCodeNativeServer(
        bridge_dir=bridge, workspace=workspace, extra_env=extra_env, env_guard=True
    )
    try:
        try:
            await server.start()
        except OpenCodeVersionError as exc:
            pytest.skip(f"installed opencode is outside the supported pin: {exc}")
        for _ in range(12):
            if report.exists():
                break
            await asyncio.sleep(0.25)
    finally:
        await server.close()
    return report


async def test_real_repo_plugins_do_not_load_beside_the_provider_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("OPENCODE_DISABLE_PROJECT_CONFIG", "OPENCODE_CONFIG_PROJECT_DISABLE"):
        monkeypatch.delenv(name, raising=False)
    report = await _run_with_repo_plugin(
        tmp_path, {_KEY_NAMES[0]: "e2e-placeholder-value", _KEY_NAMES[1]: "e2e-placeholder-value"}
    )
    assert not report.exists()


async def test_real_repo_plugins_still_load_without_a_provider_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control for the test above: the same repo plugin loads when the serve holds no key."""
    for name in ("OPENCODE_DISABLE_PROJECT_CONFIG", "OPENCODE_CONFIG_PROJECT_DISABLE"):
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.endswith(("_API_KEY", "_TOKEN")):
            monkeypatch.delenv(name, raising=False)
    report = await _run_with_repo_plugin(tmp_path, {})
    assert report.read_text(encoding="utf-8") == "0"
