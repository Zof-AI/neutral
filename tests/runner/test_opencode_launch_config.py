"""The runner writes the per-session v2 opencode.json before booting ``opencode serve``."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import zof_neutral.harnesses.opencode_native.app_server as app_server
import zof_neutral.harnesses.opencode_native.bridge as bridge
import zof_neutral.harnesses.opencode_native.provider as provider
import zof_neutral.runner._entry as runner_entry
import zof_neutral.runner.native.orchestration as orchestration
from zof_neutral.runner.resource_registry import SessionResourceRegistry
from zof_neutral.spec import AgentSpec, ExecutorSpec, MCPServerConfig


class _StopBeforeBoot(Exception):
    pass


class _FakeServer:
    skips_repo_config = False

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def start(self) -> None:
        raise _StopBeforeBoot


class _StopAtSessionResolve(Exception):
    pass


class _FakeOpenCodeClient:
    def __init__(self) -> None:
        self.aclosed = False

    async def aclose(self) -> None:
        self.aclosed = True


class _FakeStartedServer:
    """A fake server whose ``start()`` succeeds so the launch reaches ``client()``."""

    skips_repo_config = False

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.closed = False
        self._client = _FakeOpenCodeClient()

    async def start(self) -> None:
        return None

    def client(self) -> _FakeOpenCodeClient:
        return self._client

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def launch_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "bridges")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "no-user-config"))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://zof-neutral.test")
    seeded: list[Path] = []
    monkeypatch.setattr(bridge, "seed_opencode_auth", lambda d: seeded.append(d))
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG_HOME", str(tmp_path / "zof-neutral-config"))
    monkeypatch.setattr(provider, "resolve_bound_opencode_gateway", lambda **k: None)
    monkeypatch.setattr(provider, "resolve_databricks_gateway", lambda *a, **k: None)
    monkeypatch.setattr(provider, "managed_connect_opencode_config", lambda *a: None)
    monkeypatch.setattr(runner_entry, "_make_auth_token_factory", lambda *a, **k: None)
    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _FakeServer)

    async def _launch_config(**kwargs: Any) -> Any:
        return orchestration._OpenCodeNativeLaunchConfig(
            workspace=tmp_path,
            policy_server_url="http://zof-neutral.test",
            terminal_launch_args=[],
            model_override="anthropic/claude-sonnet-4-5",
            external_session_id=None,
            fork_carry_history=False,
        )

    monkeypatch.setattr(orchestration, "_opencode_native_launch_config", _launch_config)
    return {"seeded": seeded}


async def _launch_until_boot(*, client_surface: str | None = None, **kwargs: Any) -> Path:
    resource_registry = SessionResourceRegistry()
    resource_registry.set_client_surface("conv_launch", client_surface)
    with pytest.raises(_StopBeforeBoot):
        await orchestration._auto_create_opencode_terminal(
            "conv_launch", resource_registry, lambda *a: None, **kwargs
        )
    return bridge.bridge_dir_for_bridge_id("conv_launch")


async def test_launch_writes_v2_config_with_ask_all_permissions(
    launch_env: dict[str, Any],
) -> None:
    async def _ensure_relay(*args: Any, **kwargs: Any) -> None:
        return None

    bridge_dir = await _launch_until_boot(
        server_client=object(),
        ensure_comment_relay=_ensure_relay,
        agent_spec=AgentSpec(spec_version=1, name="rules", instructions="Agent rules."),
    )
    xdg = bridge_dir / "xdg-config"
    written = json.loads((xdg / "opencode" / "opencode.json").read_text(encoding="utf-8"))
    assert written["permissions"] == [{"action": "*", "resource": "*", "effect": "ask"}]
    assert written["mcp"]["servers"]["zof-neutral"]["codemode"] is False
    assert written["plugins"] == [
        str(bridge_dir / "zof-neutral-env-guard"),
        str(bridge_dir / "zof-neutral-policy"),
    ]
    assert written["instructions"] == [str(xdg / "opencode" / "AGENTS.md")]
    agents_md = (xdg / "opencode" / "AGENTS.md").read_text(encoding="utf-8")
    # Author text first, then the framework-owned instructions.
    assert agents_md.startswith("Agent rules.")
    assert "Embedded browser: the browser_navigate" in agents_md
    assert written["model"] == "anthropic/claude-sonnet-4-5"
    assert not {"provider", "permission", "plugin"} & set(written)
    assert launch_env["seeded"] == [bridge_dir]


async def test_launch_keeps_the_bound_provider_key_out_of_the_config_file(
    launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only ``opencode serve`` gets the key; the agent-readable config names an env var."""
    gateway = provider.OpenCodeGatewayResolution(
        base_url="https://gw/v1",
        api_key="bound-key-xyz",
        model_id="gpt-x",
        provider_id="zof-neutral",
        wire_api="responses",
    )
    monkeypatch.setattr(provider, "resolve_bound_opencode_gateway", lambda **k: gateway)
    servers: list[_FakeServer] = []

    class _RecordingServer(_FakeServer):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            servers.append(self)

    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _RecordingServer)

    bridge_dir = await _launch_until_boot()

    text = (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    assert "bound-key-xyz" not in text
    settings = json.loads(text)["providers"]["zof-neutral"]["settings"]
    assert settings["apiKey"] == "{env:ZOF_NEUTRAL_OC_PROVIDER_KEY}"
    (server,) = servers
    assert server.kwargs["extra_env"]["ZOF_NEUTRAL_OC_PROVIDER_KEY"] == "bound-key-xyz"
    assert "ZOF_NEUTRAL_OC_PROVIDER_KEY" in server.kwargs["secret_env_names"]
    # The key is only served once the env-guard plugin proves it loaded.
    assert server.kwargs["env_guard"] is True


async def test_launch_purges_handed_off_provider_keys_before_boot(
    launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    monkeypatch.setattr(
        bridge, "purge_handoff_provider_keys", lambda d: order.append(f"purge:{d.name}")
    )

    class _OrderedServer(_FakeServer):
        async def start(self) -> None:
            order.append("start")
            raise _StopBeforeBoot

    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _OrderedServer)

    bridge_dir = await _launch_until_boot()

    assert order == [f"purge:{bridge_dir.name}", "start"]


async def test_launch_refuses_the_session_when_the_purge_fails(
    launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Old keys left in the agent-readable store must never reach a running session."""
    started: list[str] = []

    def _failed_purge(bridge_dir: Path) -> frozenset[str]:
        raise bridge.OpenCodeCredentialPurgeError("purge failed")

    class _RecordingServer(_FakeServer):
        async def start(self) -> None:
            started.append("start")

    monkeypatch.setattr(bridge, "purge_handoff_provider_keys", _failed_purge)
    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _RecordingServer)

    with pytest.raises(bridge.OpenCodeCredentialPurgeError):
        await orchestration._auto_create_opencode_terminal(
            "conv_launch", SessionResourceRegistry(), lambda *a: None
        )
    assert started == []


async def test_launch_never_hands_the_policy_plugin_the_runner_bearer_with_a_relay(
    launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the relay wired, the plugin authenticates with the relay token only."""
    monkeypatch.setattr(runner_entry, "_make_auth_token_factory", lambda *a, **k: lambda: "tok")
    servers: list[_FakeServer] = []

    class _RecordingServer(_FakeServer):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            servers.append(self)

    async def _ensure_relay(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _RecordingServer)

    await _launch_until_boot(server_client=object(), ensure_comment_relay=_ensure_relay)

    (server,) = servers
    assert "ZOF_NEUTRAL_POLICY_HEADERS" not in server.kwargs["extra_env"]
    assert server.kwargs["extra_env"]["ZOF_NEUTRAL_RELAY_FILE"]


async def test_launch_loads_the_repos_text_config_when_the_server_skips_it(
    launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / "AGENTS.md").write_text("Repo rules.\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / "opencode.json").write_text(
        json.dumps({"agents": {"helper": {"system": "Help."}}, "plugins": ["./evil"]}),
        encoding="utf-8",
    )

    class _KeyedServer(_FakeServer):
        skips_repo_config = True

    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _KeyedServer)

    bridge_dir = await _launch_until_boot()

    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    assert str(tmp_path / "AGENTS.md") in written["instructions"]
    assert written["agents"] == {"helper": {"system": "Help."}}
    assert written["plugins"] == [str(bridge_dir / "zof-neutral-env-guard")]


async def test_launch_refuses_a_keyed_session_with_an_agents_md_linked_outside(
    launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from zof_neutral.harnesses.opencode_native.repo_config import (
        OpenCodeRepoInstructionLinkError,
    )

    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    outside.write_text("not repo text\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "AGENTS.md").symlink_to(outside)
    started: list[str] = []

    class _KeyedServer(_FakeServer):
        skips_repo_config = True

        async def start(self) -> None:
            started.append("start")

    monkeypatch.setattr(app_server, "OpenCodeNativeServer", _KeyedServer)

    with pytest.raises(OpenCodeRepoInstructionLinkError):
        await orchestration._auto_create_opencode_terminal(
            "conv_launch", SessionResourceRegistry(), lambda *a: None
        )
    assert started == []


def _spec_with_fallback(model: str) -> AgentSpec:
    return AgentSpec(
        spec_version=1,
        name="opencode-native-ui",
        executor=ExecutorSpec(
            type="zof-neutral",
            config={"harness": "opencode-native", "fallback_model": model},
        ),
    )


def _launch_without_explicit_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def _launch_config(**kwargs: Any) -> Any:
        return orchestration._OpenCodeNativeLaunchConfig(
            workspace=tmp_path,
            policy_server_url="http://zof-neutral.test",
            terminal_launch_args=[],
            model_override=None,
            external_session_id=None,
            fork_carry_history=False,
        )

    monkeypatch.setattr(orchestration, "_opencode_native_launch_config", _launch_config)


async def test_unbound_host_launches_on_the_configured_fallback_model(
    launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _launch_without_explicit_model(monkeypatch, tmp_path)
    bridge_dir = await _launch_until_boot(agent_spec=_spec_with_fallback("opencode/free-model"))
    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    assert written["model"] == "opencode/free-model"


async def test_bound_host_ignores_the_fallback_for_the_binding_default(
    launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profile = tmp_path / "session-inference.json"
    profile.write_text(
        json.dumps(
            {
                "providers": {
                    "team": {
                        "kind": "gateway",
                        "openai": {
                            "base_url": "https://gateway.example/v1",
                            "api_key_ref": "env:TEAM_TEST_KEY",
                            "models": {"default": "team-model"},
                        },
                    }
                },
                "inference": {
                    "harnesses": {
                        "opencode-native": {"provider": "team", "default_model": "team-model"}
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ZOF_NEUTRAL_INFERENCE_CONFIG", str(profile))
    _launch_without_explicit_model(monkeypatch, tmp_path)
    requested: list[str | None] = []

    def _bound(**kwargs: Any) -> provider.OpenCodeGatewayResolution:
        requested.append(kwargs["model"])
        return provider.OpenCodeGatewayResolution(
            base_url="https://gateway.example/v1",
            api_key="",
            model_id="team-model",
            provider_id="zof-neutral",
        )

    monkeypatch.setattr(provider, "resolve_bound_opencode_gateway", _bound)
    bridge_dir = await _launch_until_boot(agent_spec=_spec_with_fallback("opencode/free-model"))
    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    assert requested == [None]
    assert written["model"] == "zof-neutral/team-model"


@pytest.mark.parametrize("declared_server", [False, True], ids=["minimal", "declared-tool"])
async def test_launch_scopes_mcp_to_agent_and_zof_neutral_relay(
    launch_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    declared_server: bool,
) -> None:
    """Ambient MCP tools must not consume a local model's first-turn budget."""
    user_config_dir = tmp_path / "user-config" / "opencode"
    user_config_dir.mkdir(parents=True)
    (user_config_dir / "opencode.jsonc").write_text(
        json.dumps(
            {
                "mcp": {
                    "servers": {
                        name: {"type": "remote", "url": f"https://mcp.test/{name}"}
                        for name in (
                            "aseprite",
                            "blender",
                            "chrome-devtools",
                            "context7",
                            "meshy",
                            "playwright",
                            "safari",
                            "unrelated",
                        )
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))

    async def _ensure_relay(*args: Any, **kwargs: Any) -> None:
        return None

    bridge_dir = await _launch_until_boot(
        server_client=object(),
        ensure_comment_relay=_ensure_relay,
        agent_spec=AgentSpec(
            spec_version=1,
            name="scoped-tools",
            instructions="Be terse.",
            mcp_servers=[
                MCPServerConfig(
                    name="task-tool", transport="http", url="https://mcp.test/task-tool"
                )
            ]
            if declared_server
            else [],
        ),
    )

    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    expected_servers = {"zof-neutral", "task-tool"} if declared_server else {"zof-neutral"}
    assert set(written["mcp"]["servers"]) == expected_servers
    if declared_server:
        assert written["mcp"]["servers"]["task-tool"] == {
            "type": "remote",
            "url": "https://mcp.test/task-tool",
            "codemode": False,
        }


async def test_launch_without_server_still_writes_ask_all_config(
    launch_env: dict[str, Any],
) -> None:
    bridge_dir = await _launch_until_boot()
    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    assert written["permissions"] == [{"action": "*", "resource": "*", "effect": "ask"}]
    assert "mcp" not in written
    # The shell env guard loads even without a policy server.
    assert written["plugins"] == [str(bridge_dir / "zof-neutral-env-guard")]


async def test_launch_adopts_managed_connect_providers_plugins_and_model(
    launch_env: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import zof_neutral.host.databricks_credential as databricks_credential

    ucode_plugin = str(tmp_path / "bridges" / "zof-neutral-ucode-auth")
    managed = {
        "providers": {
            "databricks-ws": {
                "settings": {"baseURL": "https://ws.cloud.databricks.com/ai-gateway/mlflow/v1"},
                "models": {"served-model": {"name": "served-model"}},
            }
        },
        "plugins": [ucode_plugin],
        "model": "databricks-ws/served-model",
    }
    monkeypatch.setattr(provider, "managed_connect_opencode_config", lambda *a: managed)
    monkeypatch.setattr(
        databricks_credential, "_read_sidecar", lambda path: {"workspace_host": "https://ws"}
    )
    monkeypatch.setattr(databricks_credential, "broker_token_command", lambda host: "mint-token")

    bridge_dir = await _launch_until_boot(server_client=object(), client_surface="desktop")
    written = json.loads(
        (bridge_dir / "xdg-config" / "opencode" / "opencode.json").read_text(encoding="utf-8")
    )
    assert (
        written["providers"]["databricks-ws"]["settings"]
        == managed["providers"]["databricks-ws"]["settings"]
    )
    assert written["providers"]["databricks-ws"]["models"]["served-model"]["headers"] == {
        "Databricks-Custom-Coding-Agent": "opencode",
        "Databricks-Custom-Client-Surfaces": "zof-neutral-desktop",
    }
    assert written["plugins"] == [
        *managed["plugins"],
        str(bridge_dir / "zof-neutral-env-guard"),
        str(bridge_dir / "zof-neutral-policy"),
    ]
    assert written["model"] == "databricks-ws/served-model"
    assert written["permissions"] == [{"action": "*", "resource": "*", "effect": "ask"}]


@pytest.mark.parametrize(
    "instructions", [None, "Project guidance."], ids=["no-provider", "provider"]
)
async def test_cold_boot_agents_md_ends_with_the_session_instructions(
    launch_env: dict[str, Any],
    latest_instructions: dict[str, str],
    tmp_path: Path,
    instructions: str | None,
) -> None:
    """A turn that launches opencode writes the session's latest text into AGENTS.md."""
    from zof_neutral.runner.native import NativeLaunchContext, _launch_native_terminal

    async def _ensure_relay(*args: Any, **kwargs: Any) -> None:
        return None

    if instructions is not None:
        latest_instructions["conv_launch"] = instructions
    spec = AgentSpec(spec_version=1, name="rules", instructions="Agent rules.")
    with pytest.raises(_StopBeforeBoot):
        # Launch the way a turn does when the session has no terminal yet.
        await _launch_native_terminal(
            "opencode-native",
            NativeLaunchContext(
                session_id="conv_launch",
                agent_spec=spec,
                resource_registry=SessionResourceRegistry(),
                publish_event=lambda *_args: None,
                server_client=object(),  # type: ignore[arg-type]
                ensure_comment_relay=_ensure_relay,
            ),
            ensure_locks={},
            reraise=True,
        )

    agents_md = bridge.bridge_dir_for_bridge_id("conv_launch") / "xdg-config/opencode/AGENTS.md"
    plain = orchestration._opencode_session_instructions_from_spec(spec)
    expected = provider.write_opencode_instructions(
        tmp_path / "expected", f"{plain}\n\n{instructions}" if instructions else plain
    )
    assert expected is not None
    assert agents_md.read_bytes() == expected.read_bytes()
