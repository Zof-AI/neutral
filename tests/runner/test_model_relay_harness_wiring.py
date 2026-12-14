"""With the model relay on, Codex, OpenCode and Pi use only the relay; no other harness starts."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests.model_relay.conftest import (
    FakeCredential,
    RunningRelay,
    fake_jwt,
    relay_config,
    start_relay,
)
from zof_neutral.errors import ZofNeutralError
from zof_neutral.harnesses.codex_native import app_server as codex_app_server
from zof_neutral.harnesses.opencode_native import app_server as opencode_app_server
from zof_neutral.harnesses.opencode_native import bridge as opencode_bridge
from zof_neutral.harnesses.opencode_native.provider import (
    build_opencode_provider_block,
    opencode_provider_key_env,
    relay_opencode_gateway,
)
from zof_neutral.harnesses.pi_native.credentials import PI_RELAY_KEY_ENV, relay_pi_provider
from zof_neutral.inner.codex_executor import CODEX_PROVIDER_KEY_ENV
from zof_neutral.model_relay.codes import RefusalCode
from zof_neutral.onboarding.provider_config import load_providers
from zof_neutral.runner import model_relay_session
from zof_neutral.runner.model_relay_session import (
    ModelRelayLaunchRefused,
    RelayLaunch,
    ensure_relay_token,
    require_relay_harness,
)
from zof_neutral.runner.native import orchestration
from zof_neutral.runner.native.orchestration import (
    NativeLaunchContext,
    _ensure_native_terminal,
    _launch_native_terminal,
)
from zof_neutral.runner.resource_registry import SessionResourceRegistry
from zof_neutral.runtime.harnesses.process_manager import HarnessProcessManager

pytestmark = pytest.mark.posix_only

# Real-shaped, made-up values: a 3-part JWT like an Entra token and a 32-hex Azure key.
HOST_TOKEN = fake_jwt("host-model-token")
AZURE_KEY = "0123456789abcdef" * 2
RELAY_TOKEN = "zrt_" + "A" * 43

RELAY_PROVIDER = {
    "kind": "gateway",
    "relay": True,
    "openai": {"models": {"default": "gpt-main"}},
}
RELAY_HARNESS_NAMES = ("codex-native", "opencode-native", "pi-native")
BINDINGS = {
    harness: {"provider": "relay", "model_allowlist": ["gpt-main", "zof-fast"]}
    for harness in RELAY_HARNESS_NAMES
}

NON_RELAY_PROVIDERS: dict[str, dict[str, object]] = {
    "api_key_ref": {
        "kind": "gateway",
        "openai": {
            "base_url": "https://gateway.example.com/v1",
            "api_key_ref": "env:ZOF_HOST_MODEL_TOKEN",
        },
    },
    "auth_command": {
        "kind": "gateway",
        "openai": {"base_url": "https://gateway.example.com/v1", "auth_command": "print-token"},
    },
    "relay_false": {
        "kind": "gateway",
        "relay": False,
        "openai": {"base_url": "http://127.0.0.1:9/v1", "api_key_ref": "env:AZURE_OPENAI_API_KEY"},
    },
    "cli_config": {"kind": "cli-config", "cli": "codex", "model_provider": "Example"},
    "subscription": {"kind": "subscription", "cli": "codex"},
}

UNSUPPORTED_HARNESSES = (
    "claude-sdk",
    "claude-native",
    "cursor",
    "cursor-native",
    "goose",
    "hermes",
    "devin",
    "qwen",
    "qwen-native",
    "kimi",
    "antigravity",
    "antigravity-native",
    "acp",
    "acp:example",
    "openai-agents",
    "codex",
    "pi",
    "zof",
)


class _Stop(Exception):
    """Raised where the harness process would start, so nothing real runs."""


@pytest.fixture
def socket_dir() -> Iterator[Path]:
    # macOS caps unix socket paths near 104 bytes, so pytest's tmp_path is too long.
    path = Path(tempfile.mkdtemp(prefix="zr", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "config-home"
    home.mkdir()
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG_HOME", str(home))
    monkeypatch.delenv("ZOF_NEUTRAL_INFERENCE_CONFIG", raising=False)
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    return home


@pytest.fixture
def host_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner env holds real-shaped model credentials, even passed through on purpose."""
    monkeypatch.setenv("ZOF_HOST_MODEL_TOKEN", HOST_TOKEN)
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", AZURE_KEY)
    monkeypatch.setenv(
        "ZOF_NEUTRAL_RUNNER_ENV_PASSTHROUGH", "ZOF_HOST_MODEL_TOKEN,AZURE_OPENAI_API_KEY"
    )


def relay_block(socket_dir: Path) -> dict[str, object]:
    return {
        "control_socket": str(socket_dir / "control.sock"),
        "data_socket": str(socket_dir / "data.sock"),
    }


def write_config(
    home: Path,
    *,
    socket_dir: Path | None,
    providers: dict[str, object] | None = None,
    bindings: dict[str, object] | None = None,
) -> None:
    config: dict[str, object] = {
        "providers": {"relay": RELAY_PROVIDER} if providers is None else providers,
        "inference": {"harnesses": BINDINGS if bindings is None else bindings},
    }
    if socket_dir is not None:
        config["model_relay"] = relay_block(socket_dir)
    (home / "config.yaml").write_text(yaml.safe_dump(config))


@pytest.fixture(autouse=True)
async def reset_relay_state() -> AsyncIterator[None]:
    yield
    await model_relay_session.stop_model_relay()


@pytest.fixture
async def relay(socket_dir: Path, config_home: Path) -> AsyncIterator[RunningRelay]:
    running = await start_relay(relay_config(socket_dir), FakeCredential())
    write_config(config_home, socket_dir=socket_dir)
    yield running
    if not running.task.done():
        await running.stop()


def relay_launch(models: tuple[str, ...] = ("gpt-main", "zof-fast")) -> RelayLaunch:
    return RelayLaunch(token=RELAY_TOKEN, base_url="http://127.0.0.1:43210/v1", models=models)


def assert_no_host_credential(text: str) -> None:
    assert HOST_TOKEN not in text
    assert AZURE_KEY not in text


class _SnapshotClient:
    """Answers the launch-config snapshot fetch."""

    def __init__(self, snapshot: dict[str, Any]) -> None:
        self.snapshot = snapshot

    async def get(self, url: str, **_kwargs: Any) -> httpx.Response:
        return httpx.Response(200, json=self.snapshot, request=httpx.Request("GET", url))


# The relay provider shape.


def test_relay_provider_parses_without_url_or_key() -> None:
    entry = load_providers({"providers": {"relay": RELAY_PROVIDER}})["relay"]

    assert entry.relay is True
    assert entry.families["openai"].models == {"default": "gpt-main"}
    assert entry.families["openai"].api_key is None


@pytest.mark.parametrize("field", ["base_url", "api_key", "api_key_ref", "auth_command"])
def test_relay_provider_refuses_its_own_url_or_key(field: str) -> None:
    family = {"models": {"default": "gpt-main"}, field: "https://gateway.example.com/v1"}

    with pytest.raises(ZofNeutralError, match=field):
        load_providers(
            {"providers": {"relay": {"kind": "gateway", "relay": True, "openai": family}}}
        )


def test_relay_flag_belongs_only_to_inline_providers() -> None:
    with pytest.raises(ZofNeutralError, match="relay"):
        load_providers(
            {"providers": {"login": {"kind": "subscription", "cli": "codex", "relay": True}}}
        )


def test_relay_provider_is_unusable_off_the_relay() -> None:
    entry = load_providers({"providers": {"relay": RELAY_PROVIDER}})["relay"]

    # No consumer can read a URL or key for it, so nothing routes it except the relay wiring.
    with pytest.raises(ZofNeutralError, match="model relay"):
        entry.family("openai")


# Only a relay provider may be bound while the relay is on.


@pytest.mark.parametrize("shape", sorted(NON_RELAY_PROVIDERS))
@pytest.mark.parametrize("harness", RELAY_HARNESS_NAMES)
async def test_a_non_relay_provider_means_no_launch(
    relay: RunningRelay, config_home: Path, socket_dir: Path, harness: str, shape: str
) -> None:
    write_config(
        config_home, socket_dir=socket_dir, providers={"relay": NON_RELAY_PROVIDERS[shape]}
    )

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await ensure_relay_token("s-1", harness)

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED
    assert relay.relay is not None


async def test_a_pushed_provider_with_a_key_means_no_launch(
    relay: RunningRelay, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed = tmp_path / "inference.json"
    pushed.write_text(
        json.dumps(
            {
                "providers": {"relay": NON_RELAY_PROVIDERS["api_key_ref"]},
                "inference": {"harnesses": BINDINGS},
            }
        )
    )
    monkeypatch.setenv("ZOF_NEUTRAL_INFERENCE_CONFIG", str(pushed))

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await ensure_relay_token("s-1", "codex-native")

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED


async def test_a_relay_provider_registers(relay: RunningRelay) -> None:
    launch = await ensure_relay_token("s-1", "pi-native")

    assert launch is not None
    assert launch.models == ("gpt-main", "zof-fast")


# Every other harness is refused while the relay is on.


@pytest.mark.parametrize("harness", UNSUPPORTED_HARNESSES)
async def test_other_harnesses_are_refused_while_the_relay_is_on(
    config_home: Path, socket_dir: Path, harness: str
) -> None:
    write_config(config_home, socket_dir=socket_dir)

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await require_relay_harness(harness)

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_UNSUPPORTED_HARNESS
    assert "model_relay_unsupported_harness" in refused.value.message


async def test_relay_harnesses_pass_and_nothing_changes_without_the_relay(
    config_home: Path, socket_dir: Path
) -> None:
    write_config(config_home, socket_dir=None)
    for harness in (*RELAY_HARNESS_NAMES, *UNSUPPORTED_HARNESSES):
        assert await require_relay_harness(harness) is False

    write_config(config_home, socket_dir=socket_dir)
    for harness in RELAY_HARNESS_NAMES:
        assert await require_relay_harness(harness) is True


async def test_harness_processes_outside_the_relay_never_spawn(
    config_home: Path, socket_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(config_home, socket_dir=socket_dir)
    spawned: list[list[str]] = []

    async def spawn(_self: Any, argv: list[str], _env: dict[str, str]) -> Any:
        spawned.append(argv)
        raise _Stop

    monkeypatch.setattr(HarnessProcessManager, "_spawn_harness_process", spawn)
    manager = HarnessProcessManager(tmp_parent=tmp_path)
    await manager.start(sweep_orphans=False)
    try:
        for harness in ("claude-sdk", "codex", "pi", "openai-agents", "acp", "goose"):
            with pytest.raises(ModelRelayLaunchRefused):
                await manager.get_client(f"conv-{harness}", harness)
        assert spawned == []

        with pytest.raises(_Stop):
            await manager.get_client("conv-codex-native", "codex-native")
        assert len(spawned) == 1
    finally:
        await manager.shutdown()


async def test_relay_harness_processes_get_no_host_credential(
    config_home: Path,
    socket_dir: Path,
    tmp_path: Path,
    host_credentials: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config(config_home, socket_dir=socket_dir)
    envs: list[dict[str, str]] = []

    async def spawn(_self: Any, _argv: list[str], env: dict[str, str]) -> Any:
        envs.append(env)
        raise _Stop

    monkeypatch.setattr(HarnessProcessManager, "_spawn_harness_process", spawn)
    manager = HarnessProcessManager(tmp_parent=tmp_path)
    await manager.start(sweep_orphans=False)
    try:
        with pytest.raises(_Stop):
            await manager.get_client("conv-1", "pi-native")
    finally:
        await manager.shutdown()

    assert_no_host_credential(json.dumps(envs))


def _context(session_id: str, tmp_path: Path, published: list[Any]) -> NativeLaunchContext:
    return NativeLaunchContext(
        session_id=session_id,
        resource_registry=SessionResourceRegistry(),
        publish_event=lambda sid, event: published.append((sid, event)),
        server_client=_SnapshotClient({"workspace": str(tmp_path)}),  # type: ignore[arg-type]
    )


async def test_native_terminals_outside_the_relay_never_start(
    config_home: Path, socket_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(config_home, socket_dir=socket_dir)
    started: list[str] = []

    async def adapter(*_args: Any, **_kwargs: Any) -> Any:
        started.append("claude")
        raise _Stop

    monkeypatch.setattr(orchestration, "_auto_create_claude_terminal", adapter)
    monkeypatch.setattr(orchestration, "_auto_create_cursor_terminal", adapter)
    published: list[Any] = []

    launched = await _launch_native_terminal(
        "claude-native", _context("s-1", tmp_path, published), ensure_locks={}
    )
    response = await _ensure_native_terminal(
        "cursor", _context("s-2", tmp_path, []), ensure_locks={}
    )

    assert launched is False
    assert "model_relay_unsupported_harness" in json.dumps(published)
    assert response is not None and response.status_code >= 400
    assert b"model_relay_unsupported_harness" in bytes(response.body)
    assert started == []


async def test_the_direct_qwen_terminal_path_is_refused(
    config_home: Path, socket_dir: Path, tmp_path: Path
) -> None:
    write_config(config_home, socket_dir=socket_dir)

    with pytest.raises(ModelRelayLaunchRefused):
        await orchestration._auto_create_qwen_terminal(
            "s-1",
            SessionResourceRegistry(),
            lambda *_a: None,
            server_client=_SnapshotClient({"workspace": str(tmp_path)}),  # type: ignore[arg-type]
        )


# Codex.


def test_codex_relay_launch_points_at_the_forwarder(config_home: Path) -> None:
    write_config(config_home, socket_dir=None)

    launch = codex_app_server.resolve_native_codex_launch(model=None, relay=relay_launch())

    overrides = "\n".join(launch.config_overrides)
    assert '"http://127.0.0.1:43210/v1"' in overrides
    assert f'env_key="{CODEX_PROVIDER_KEY_ENV}"' in overrides
    assert 'wire_api="responses"' in overrides
    assert RELAY_TOKEN not in overrides
    assert dict(launch.env) == {CODEX_PROVIDER_KEY_ENV: RELAY_TOKEN}
    assert launch.model == "gpt-main"
    assert launch.relay is True
    assert launch.login_required is False


@pytest.mark.parametrize("shape", sorted(NON_RELAY_PROVIDERS))
def test_codex_relay_launch_refuses_a_non_relay_provider(config_home: Path, shape: str) -> None:
    write_config(config_home, socket_dir=None, providers={"relay": NON_RELAY_PROVIDERS[shape]})

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        codex_app_server.resolve_native_codex_launch(model=None, relay=relay_launch())

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED


def test_codex_server_gets_the_relay_token_and_no_host_credential(
    config_home: Path, tmp_path: Path, host_credentials: None
) -> None:
    write_config(config_home, socket_dir=None)
    launch = codex_app_server.resolve_native_codex_launch(model=None, relay=relay_launch())

    server = codex_app_server.build_codex_native_server(
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        cwd=tmp_path,
        model=launch.model,
        profile=None,
        bridge_dir=tmp_path / "bridge",
        codex_path="/usr/bin/true",
        extra_config_overrides=list(launch.config_overrides),
        launch_env=launch.env,
        model_relay=launch.relay,
    )

    assert server.model_relay is True
    assert server.env[CODEX_PROVIDER_KEY_ENV] == RELAY_TOKEN
    assert_no_host_credential(json.dumps(server.env))
    assert_no_host_credential(json.dumps(server.config_overrides))
    assert RELAY_TOKEN not in json.dumps(server.config_overrides)


def test_codex_relay_home_never_links_the_subscription_login(tmp_path: Path) -> None:
    source = tmp_path / "source-home"
    source.mkdir()
    (source / "auth.json").write_text('{"tokens": {"access_token": "made-up"}}')
    (source / "config.toml").write_text('model_provider = "example"\n')
    target = tmp_path / "session-home"
    target.mkdir()
    # A home reused from a launch before the relay still holds the bridged login and config.
    (target / "auth.json").symlink_to(source / "auth.json")
    (target / "config.toml").write_text(
        '[model_providers.old]\nbase_url = "https://gateway.example.com/v1"\n'
    )

    codex_app_server.bridge_session_codex_home(target, source, model_relay=True)

    assert not (target / "auth.json").exists() and not (target / "auth.json").is_symlink()
    assert not (target / ".credentials.json").exists()
    # Neither the host config nor the reused home's provider tables survive.
    assert not (target / "config.toml").exists()

    fresh = tmp_path / "fresh-home"
    fresh.mkdir()
    codex_app_server.bridge_session_codex_home(fresh, source, model_relay=True)
    assert not (fresh / "config.toml").exists()

    plain = tmp_path / "plain-home"
    plain.mkdir()
    codex_app_server.bridge_session_codex_home(plain, source, model_relay=False)
    assert (plain / "auth.json").is_symlink()


@pytest.mark.parametrize(
    ("held_token", "launch_token", "reused"),
    [
        (RELAY_TOKEN, RELAY_TOKEN, True),
        (RELAY_TOKEN, "zrt_" + "B" * 43, False),
        (None, RELAY_TOKEN, False),
    ],
    ids=["same-token", "renewed-token", "unrelayed-server"],
)
async def test_a_reused_codex_app_server_restarts_when_the_relay_token_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    held_token: str | None,
    launch_token: str,
    reused: bool,
) -> None:
    """Drives the real reuse branch: only a live server holding this launch's token is reused."""
    from zof_neutral.harnesses.codex_native import app_server as codex_app_mod
    from zof_neutral.harnesses.codex_native import bridge as codex_bridge

    session_id = "s-reuse"
    thread_id = "thread-1"
    listen_url = "ws://127.0.0.1:1"
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    relay = RelayLaunch(token=launch_token, base_url="http://127.0.0.1:43210/v1", models=())
    launch_config = orchestration._CodexNativeLaunchConfig(
        workspace=tmp_path,
        policy_server_url="http://127.0.0.1:8123",
        terminal_launch_args=None,
        model_override=None,
        external_session_id=thread_id,
        fork_source_id=None,
        fork_source_external_id=None,
        fork_carry_history=False,
        bypass_sandbox=False,
        relay=relay,
    )

    class _Process:
        returncode = None

    class _AppServer:
        proc = _Process()
        codex_home = tmp_path / "codex-home"
        env = {} if held_token is None else {CODEX_PROVIDER_KEY_ENV: held_token}

    async def launch_config_for(**_kwargs: Any) -> Any:
        return launch_config

    reused_with: list[Any] = []

    async def launch_tui(*_args: Any, app_server: Any, **_kwargs: Any) -> Any:
        reused_with.append(app_server)

        class _Launched:
            view = "reused-view"

        return _Launched()

    def fresh_launch(**_kwargs: Any) -> Any:
        raise _Stop

    state = type(
        "State",
        (),
        {
            "thread_id": thread_id,
            "socket_path": listen_url,
            "codex_home": str(tmp_path / "codex-home"),
            "session_id": session_id,
        },
    )()
    _AppServer.listen_url = listen_url  # type: ignore[attr-defined]
    app_server = _AppServer()
    forwarder = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(orchestration, "_codex_native_launch_config", launch_config_for)
    monkeypatch.setattr(orchestration, "_launch_codex_native_tui", launch_tui)
    monkeypatch.setattr(codex_bridge, "prepare_bridge_dir", lambda _id: bridge_dir)
    monkeypatch.setattr(codex_bridge, "read_bridge_state", lambda _dir: state)
    monkeypatch.setattr(codex_app_mod, "resolve_native_codex_launch", fresh_launch)
    monkeypatch.setitem(orchestration._AUTO_CODEX_APP_SERVERS, session_id, app_server)
    monkeypatch.setitem(orchestration._AUTO_FORWARDER_TASKS, session_id, forwarder)
    try:
        if reused:
            view = await orchestration._auto_create_codex_terminal(
                session_id, SessionResourceRegistry(), lambda *_a: None
            )
            assert view == "reused-view"
            assert reused_with == [app_server]
        else:
            # Past the reuse branch, the fresh launch resolves its provider: stop there.
            with pytest.raises(_Stop):
                await orchestration._auto_create_codex_terminal(
                    session_id, SessionResourceRegistry(), lambda *_a: None
                )
            assert reused_with == []
    finally:
        forwarder.cancel()


# OpenCode.


def test_opencode_relay_gateway_points_at_the_forwarder(config_home: Path) -> None:
    write_config(config_home, socket_dir=None)

    gateway = relay_opencode_gateway(relay_launch(), model=None)

    assert RELAY_TOKEN not in repr(gateway)

    block = build_opencode_provider_block(gateway)
    settings = block[gateway.provider_id]["settings"]
    assert isinstance(settings, dict)
    assert settings["baseURL"] == "http://127.0.0.1:43210/v1"
    assert settings["apiKey"] == "{env:ZOF_NEUTRAL_OC_PROVIDER_KEY}"
    assert RELAY_TOKEN not in json.dumps(block)
    assert opencode_provider_key_env(gateway) == {"ZOF_NEUTRAL_OC_PROVIDER_KEY": RELAY_TOKEN}
    assert gateway.model_id == "gpt-main"
    assert gateway.model_ids == ("gpt-main", "zof-fast")


@pytest.mark.parametrize("shape", sorted(NON_RELAY_PROVIDERS))
def test_opencode_relay_gateway_refuses_a_non_relay_provider(
    config_home: Path, shape: str
) -> None:
    write_config(config_home, socket_dir=None, providers={"relay": NON_RELAY_PROVIDERS[shape]})

    with pytest.raises(ModelRelayLaunchRefused):
        relay_opencode_gateway(relay_launch(), model=None)


def test_opencode_server_env_has_no_host_credential(
    tmp_path: Path, host_credentials: None
) -> None:
    env = opencode_app_server.filtered_server_env(
        bridge_dir=tmp_path,
        auth_secret="made-up-password",
        extra_env={"ZOF_NEUTRAL_OC_PROVIDER_KEY": RELAY_TOKEN},
        env_guard=True,
        model_relay=True,
    )

    assert env["ZOF_NEUTRAL_OC_PROVIDER_KEY"] == RELAY_TOKEN
    assert_no_host_credential(json.dumps(env))


async def test_opencode_launch_uses_only_the_relay(
    relay: RunningRelay,
    tmp_path: Path,
    host_credentials: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    servers: list[dict[str, Any]] = []
    seeded: list[Path] = []

    class _Server:
        skips_repo_config = True

        def __init__(self, **kwargs: Any) -> None:
            servers.append(kwargs)

        async def start(self) -> None:
            raise _Stop

    # A user OpenCode config with its own provider must not ride along.
    user_config = tmp_path / "user-opencode.json"
    user_config.write_text(
        json.dumps(
            {
                "provider": {
                    "direct": {
                        "options": {
                            "baseURL": "https://direct.example.com/v1",
                            "apiKey": AZURE_KEY,
                        }
                    }
                },
                "model": "direct/gpt-main",
            }
        )
    )
    monkeypatch.setattr(opencode_app_server, "OpenCodeNativeServer", _Server)
    monkeypatch.setattr(opencode_bridge, "seed_opencode_auth", seeded.append)
    monkeypatch.setenv("OPENCODE_CONFIG", str(user_config))

    with pytest.raises(_Stop):
        await orchestration._auto_create_opencode_terminal(
            "s-1",
            SessionResourceRegistry(),
            lambda *_a: None,
            server_client=_SnapshotClient({"workspace": str(tmp_path)}),  # type: ignore[arg-type]
        )

    (server,) = servers
    assert server["model_relay"] is True
    token = server["extra_env"]["ZOF_NEUTRAL_OC_PROVIDER_KEY"]
    assert token.startswith("zrt_")
    assert seeded == []
    xdg = opencode_bridge.xdg_config_home_for_bridge_dir(server["bridge_dir"])
    written = (xdg / "opencode" / "opencode.json").read_text()
    config = json.loads(written)
    assert list(config["providers"]) == ["zof-neutral"]
    assert config["providers"]["zof-neutral"]["settings"]["baseURL"].startswith(
        "http://127.0.0.1:"
    )
    assert config["model"] == "zof-neutral/gpt-main"
    assert token not in written
    assert_no_host_credential(written)


# Pi.


def test_pi_relay_provider_points_at_the_forwarder(config_home: Path) -> None:
    write_config(config_home, socket_dir=None)

    provider = relay_pi_provider(relay_launch(), model=None)

    rendered = provider.to_models_config()
    (payload,) = rendered["providers"].values()
    assert payload["baseUrl"] == "http://127.0.0.1:43210/v1"
    assert payload["api"] == "openai-responses"
    assert payload["apiKey"] == "${" + PI_RELAY_KEY_ENV + "}"
    assert [model["id"] for model in payload["models"]] == ["gpt-main", "zof-fast"]
    assert RELAY_TOKEN not in json.dumps(rendered)
    assert provider.model == "gpt-main"


@pytest.mark.parametrize("shape", sorted(NON_RELAY_PROVIDERS))
def test_pi_relay_provider_refuses_a_non_relay_provider(config_home: Path, shape: str) -> None:
    write_config(config_home, socket_dir=None, providers={"relay": NON_RELAY_PROVIDERS[shape]})

    with pytest.raises(ModelRelayLaunchRefused):
        relay_pi_provider(relay_launch(), model=None)


async def test_pi_launch_uses_only_the_relay(
    relay: RunningRelay,
    tmp_path: Path,
    host_credentials: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zof_neutral.harnesses.pi_native import main as pi_main

    specs: list[Any] = []

    async def launch_required_terminal(_self: Any, **kwargs: Any) -> Any:
        specs.append(kwargs["spec"])
        raise _Stop

    monkeypatch.setattr(pi_main, "resolve_pi_executable", lambda: "/usr/bin/true")
    monkeypatch.setattr(pi_main, "pi_version", lambda _command: None)
    monkeypatch.setattr(
        SessionResourceRegistry, "launch_required_terminal", launch_required_terminal
    )

    with pytest.raises(_Stop):
        await orchestration._auto_create_pi_terminal(
            "s-1",
            SessionResourceRegistry(),
            lambda *_a: None,
            server_client=_SnapshotClient({"workspace": str(tmp_path)}),  # type: ignore[arg-type]
        )

    (spec,) = specs
    token = spec.env[PI_RELAY_KEY_ENV]
    assert token.startswith("zrt_")
    assert {"ZOF_HOST_MODEL_TOKEN", "AZURE_OPENAI_API_KEY"} <= set(spec.env_unset)
    assert_no_host_credential(json.dumps(spec.env))
    argv = json.dumps([spec.command, *spec.args])
    assert token not in argv
    assert_no_host_credential(argv)
    models_json = Path(spec.env["PI_CODING_AGENT_DIR"]) / "models.json"
    written = models_json.read_text()
    assert token not in written
    assert_no_host_credential(written)
    (payload,) = json.loads(written)["providers"].values()
    assert payload["apiKey"] == "${" + PI_RELAY_KEY_ENV + "}"
    assert payload["baseUrl"].startswith("http://127.0.0.1:")


async def test_pi_launch_with_its_own_provider_args_is_refused(
    relay: RunningRelay, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.harnesses.pi_native import main as pi_main

    monkeypatch.setattr(pi_main, "resolve_pi_executable", lambda: "/usr/bin/true")
    monkeypatch.setattr(pi_main, "pi_version", lambda _command: None)

    with pytest.raises((ModelRelayLaunchRefused, ValueError)):
        await orchestration._auto_create_pi_terminal(
            "s-1",
            SessionResourceRegistry(),
            lambda *_a: None,
            server_client=_SnapshotClient(  # type: ignore[arg-type]
                {"workspace": str(tmp_path), "terminal_launch_args": ["--provider", "openai"]}
            ),
        )


async def test_relay_env_names_cover_configured_key_references(
    config_home: Path, socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(
        config_home,
        socket_dir=socket_dir,
        providers={
            "relay": RELAY_PROVIDER,
            "spare": {
                "kind": "key",
                "openai": {
                    "base_url": "https://api.example.com/v1",
                    "api_key_ref": "env:EXAMPLE_SPARE_KEY",
                },
            },
        },
    )

    names = await asyncio.to_thread(model_relay_session.relay_credential_env_names)

    assert {"ZOF_HOST_MODEL_TOKEN", "AZURE_OPENAI_API_KEY", "EXAMPLE_SPARE_KEY"} <= names
    assert os.environ.get("EXAMPLE_SPARE_KEY") is None


def test_a_relay_provider_is_ready_exactly_when_the_relay_is_on(
    config_home: Path, socket_dir: Path
) -> None:
    from zof_neutral.onboarding.harness_readiness import _provider_entry_locally_credentialed

    entry = load_providers({"providers": {"relay": RELAY_PROVIDER}})["relay"]

    write_config(config_home, socket_dir=socket_dir)
    assert _provider_entry_locally_credentialed(entry, "openai") is True

    write_config(config_home, socket_dir=None)
    assert _provider_entry_locally_credentialed(entry, "openai") is False


def test_a_relay_provider_says_which_config_file_is_broken_once(
    config_home: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.onboarding import harness_readiness

    monkeypatch.setattr(harness_readiness, "_last_unreadable_config_warning", None)
    entry = load_providers({"providers": {"relay": RELAY_PROVIDER}})["relay"]
    (config_home / "config.yaml").write_text("api_key: sk-test-made-up\nproviders: [\n  - x: {\n")

    with caplog.at_level("WARNING", logger="zof_neutral.onboarding.harness_readiness"):
        assert harness_readiness._provider_entry_locally_credentialed(entry, "openai") is False
        assert harness_readiness._provider_entry_locally_credentialed(entry, "openai") is False

    [record] = caplog.records
    assert str(config_home / "config.yaml") in record.getMessage()
    assert "line " in record.getMessage() and "fix it, then retry" in record.getMessage()
    assert "sk-test" not in caplog.text


class _ConfigReadClient:
    def __init__(self, provider: str) -> None:
        self.provider = provider

    async def request(self, method: str, _params: dict[str, object]) -> dict[str, object]:
        assert method == "config/read"
        return {"result": {"config": {"model_provider": self.provider}}}


@pytest.mark.parametrize("model_relay", [True, False])
async def test_a_managed_codex_provider_over_the_relay_pin_refuses_the_launch(
    tmp_path: Path, model_relay: bool
) -> None:
    server = codex_app_server.build_codex_native_server(
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        cwd=tmp_path,
        model="gpt-main",
        profile=None,
        bridge_dir=tmp_path / "bridge",
        codex_path="/usr/bin/true",
        model_relay=model_relay,
    )
    server.codex_cli_version = (0, 166, 0)
    server.config_overrides = ['model_provider="zof_neutral_relay"', 'model="gpt-main"']
    client: Any = _ConfigReadClient("ManagedExample")

    if model_relay:
        with pytest.raises(ModelRelayLaunchRefused) as refused:
            await server._pin_effective_model_provider(client)
        assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED
        assert server.config_overrides[0] == 'model_provider="zof_neutral_relay"'
    else:
        await server._pin_effective_model_provider(client)
        assert server.config_overrides[0] == 'model_provider="ManagedExample"'

    # The relay pin itself, read back unchanged, launches.
    server.config_overrides = ['model_provider="zof_neutral_relay"', 'model="gpt-main"']
    await server._pin_effective_model_provider(_ConfigReadClient("zof_neutral_relay"))  # type: ignore[arg-type]
    assert server.config_overrides[0] == 'model_provider="zof_neutral_relay"'


class _FailingConfigReadClient:
    def __init__(self, response: dict[str, object] | None) -> None:
        self.response = response
        self.calls = 0

    async def request(self, _method: str, _params: dict[str, object]) -> dict[str, object]:
        self.calls += 1
        if self.response is None:
            raise RuntimeError("config/read unavailable")
        return self.response


@pytest.mark.parametrize(
    ("version", "response"),
    [
        ((0, 166, 0), None),
        ((0, 165, 9), {"result": {"config": {"model_provider": "zof_neutral_relay"}}}),
        ((0, 166, 0), {"result": {"config": {}}}),
        ((0, 166, 0), {"result": {"config": {"model_provider": 42}}}),
        ((0, 166, 0), {"result": None}),
    ],
    ids=["read-fails", "codex-too-old", "provider-missing", "provider-not-a-string", "no-result"],
)
async def test_an_unverifiable_codex_provider_refuses_a_relay_launch(
    tmp_path: Path, version: tuple[int, int, int], response: dict[str, object] | None
) -> None:
    def server(model_relay: bool) -> Any:
        built = codex_app_server.build_codex_native_server(
            socket_path=tmp_path / "codex.sock",
            codex_home=tmp_path / "codex-home",
            cwd=tmp_path,
            model="gpt-main",
            profile=None,
            bridge_dir=tmp_path / "bridge",
            codex_path="/usr/bin/true",
            model_relay=model_relay,
        )
        built.codex_cli_version = version
        built.config_overrides = ['model_provider="zof_neutral_relay"', 'model="gpt-main"']
        return built

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await server(True)._pin_effective_model_provider(_FailingConfigReadClient(response))
    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED

    # Off the relay the launch keeps its own pin, as before.
    plain = server(False)
    await plain._pin_effective_model_provider(_FailingConfigReadClient(response))
    assert plain.config_overrides[0] == 'model_provider="zof_neutral_relay"'


async def test_a_relay_launch_with_no_provider_pin_is_refused(tmp_path: Path) -> None:
    server = codex_app_server.build_codex_native_server(
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        cwd=tmp_path,
        model="gpt-main",
        profile=None,
        bridge_dir=tmp_path / "bridge",
        codex_path="/usr/bin/true",
        model_relay=True,
    )
    server.codex_cli_version = (0, 166, 0)
    server.config_overrides = ['model="gpt-main"']
    client: Any = _ConfigReadClient("zof_neutral_relay")

    with pytest.raises(ModelRelayLaunchRefused):
        await server._pin_effective_model_provider(client)


async def test_a_stalled_codex_config_read_refuses_a_relay_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _Stalled:
        async def request(self, _method: str, _params: dict[str, object]) -> dict[str, object]:
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

    monkeypatch.setattr(codex_app_server, "_MODEL_PROVIDER_READ_TIMEOUT_SECONDS", 0.05)
    server = codex_app_server.build_codex_native_server(
        socket_path=tmp_path / "codex.sock",
        codex_home=tmp_path / "codex-home",
        cwd=tmp_path,
        model="gpt-main",
        profile=None,
        bridge_dir=tmp_path / "bridge",
        codex_path="/usr/bin/true",
        model_relay=True,
    )
    server.codex_cli_version = (0, 166, 0)
    server.config_overrides = ['model_provider="zof_neutral_relay"', 'model="gpt-main"']
    client: Any = _Stalled()

    with pytest.raises(ModelRelayLaunchRefused):
        await server._pin_effective_model_provider(client)
