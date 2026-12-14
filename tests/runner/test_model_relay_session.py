"""The runner registers each native session with the model relay before its harness starts."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

import zof_neutral.harnesses.codex_native.bridge as codex_bridge
import zof_neutral.harnesses.opencode_native.bridge as opencode_bridge
import zof_neutral.harnesses.pi_native.bridge as pi_bridge
from tests.model_relay.conftest import FakeCredential, RunningRelay, relay_config, start_relay
from tests.runner.helpers import NullServerClient
from zof_neutral.entities.session_resources import terminal_resource_id
from zof_neutral.model_relay.codes import RefusalCode
from zof_neutral.runner import create_runner_app, model_relay_session
from zof_neutral.runner.model_relay_session import (
    ModelRelayLaunchRefused,
    RelayLaunch,
    ensure_relay_token,
    revoke_relay_session,
)
from zof_neutral.runner.native import orchestration
from zof_neutral.runner.native.orchestration import (
    NativeLaunchContext,
    _CodexNativeLaunchConfig,
    _ensure_native_terminal,
    _launch_native_terminal,
)
from zof_neutral.runner.resource_registry import SessionResourceRegistry
from zof_neutral.terminals import TerminalRegistry
from zof_neutral.terminals.pane_reaper import PaneRef

pytestmark = pytest.mark.posix_only

# While the relay is on, only a relay provider (no URL or key of its own) may be bound.
PROVIDERS = {
    "example": {"kind": "gateway", "relay": True, "openai": {"models": {"default": "gpt-main"}}}
}
BINDINGS = {
    harness: {"provider": "example", "model_allowlist": ["gpt-main", "zof-fast"]}
    for harness in ("codex-native", "opencode-native", "pi-native")
}


class _Stop(Exception):
    """Raised by the first harness step after the launch config, so no process starts."""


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


def write_config(
    home: Path,
    *,
    relay: dict[str, object] | None,
    bindings: dict[str, object] | None = None,
) -> None:
    config: dict[str, object] = {
        "providers": PROVIDERS,
        "inference": {"harnesses": BINDINGS if bindings is None else bindings},
    }
    if relay is not None:
        config["model_relay"] = relay
    (home / "config.yaml").write_text(yaml.safe_dump(config))


def relay_block(socket_dir: Path) -> dict[str, object]:
    return {
        "control_socket": str(socket_dir / "control.sock"),
        "data_socket": str(socket_dir / "data.sock"),
    }


@pytest.fixture(autouse=True)
async def reset_relay_state() -> AsyncIterator[None]:
    yield
    await model_relay_session.stop_model_relay()


@pytest.fixture
async def relay(socket_dir: Path, config_home: Path) -> AsyncIterator[RunningRelay]:
    running = await start_relay(relay_config(socket_dir), FakeCredential())
    write_config(config_home, relay=relay_block(socket_dir))
    yield running
    if not running.task.done():
        await running.stop()


async def token_is_live(running: RunningRelay, token: str) -> bool:
    response = await running.data.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
    return response.status_code == 200


class _SnapshotClient:
    """Answers the launch-config snapshot fetch."""

    def __init__(self, snapshot: dict[str, Any]) -> None:
        self.snapshot = snapshot

    async def get(self, url: str, **_kwargs: Any) -> httpx.Response:
        return httpx.Response(200, json=self.snapshot, request=httpx.Request("GET", url))


@pytest.fixture
def stop_before_harness(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every native launch prepares its bridge dir right after its launch config."""
    reached: list[str] = []

    def stop(*_args: Any, **_kwargs: Any) -> Path:
        reached.append("bridge")
        raise _Stop

    for module in (codex_bridge, opencode_bridge, pi_bridge):
        monkeypatch.setattr(module, "prepare_bridge_dir", stop)
    return reached


@pytest.fixture
def built_configs(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Records each launch config the real builders return."""
    built: list[Any] = []
    for name in (
        "_codex_native_launch_config",
        "_opencode_native_launch_config",
        "_pi_native_launch_config",
    ):
        original = getattr(orchestration, name)

        async def spy(*args: Any, _original: Any = original, **kwargs: Any) -> Any:
            config = await _original(*args, **kwargs)
            built.append(config)
            return config

        monkeypatch.setattr(orchestration, name, spy)
    return built


def launch_context(session_id: str, tmp_path: Path, published: list[Any]) -> NativeLaunchContext:
    return NativeLaunchContext(
        session_id=session_id,
        resource_registry=SessionResourceRegistry(),
        publish_event=lambda sid, event: published.append((sid, event)),
        server_client=_SnapshotClient({"workspace": str(tmp_path)}),  # type: ignore[arg-type]
    )


# Unit behaviour of ensure / revoke.


async def test_without_a_model_relay_block_nothing_changes(config_home: Path) -> None:
    write_config(config_home, relay=None)

    for harness in ("codex-native", "opencode-native", "pi-native"):
        assert await ensure_relay_token("s-1", harness) is None
    await revoke_relay_session("s-1")

    assert model_relay_session._sessions is None


async def test_relay_down_refuses_with_unavailable(config_home: Path, socket_dir: Path) -> None:
    write_config(config_home, relay=relay_block(socket_dir))

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await ensure_relay_token("s-1", "codex-native")

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_UNAVAILABLE
    assert "model relay isn't running on this host" in refused.value.message


async def test_relay_without_a_credential_refuses_with_unavailable(
    config_home: Path, socket_dir: Path
) -> None:
    running = await start_relay(relay_config(socket_dir), FakeCredential(available=False))
    write_config(config_home, relay=relay_block(socket_dir))
    try:
        with pytest.raises(ModelRelayLaunchRefused) as refused:
            await ensure_relay_token("s-1", "codex-native")
    finally:
        await running.stop()

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_UNAVAILABLE


async def test_registration_refused_carries_the_relay_code(
    relay: RunningRelay, config_home: Path, socket_dir: Path
) -> None:
    write_config(
        config_home,
        relay=relay_block(socket_dir),
        bindings={"codex-native": {"provider": "example", "default_model": "not-on-relay"}},
    )

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await ensure_relay_token("s-1", "codex-native")

    assert refused.value.relay_code is RefusalCode.MODEL_NOT_ALLOWED


@pytest.mark.parametrize(
    "block",
    [
        {"control_socket": "relative.sock", "data_socket": "/run/example/data.sock"},
        {"control_socket": "/run/example/control.sock"},
        "on",
    ],
)
async def test_malformed_block_refuses_with_misconfigured(
    config_home: Path, block: object
) -> None:
    write_config(config_home, relay=block)  # type: ignore[arg-type]  # deliberately malformed

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await ensure_relay_token("s-1", "pi-native")

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED


@pytest.mark.parametrize("content", ["providers: [unclosed\n", "- a list\n"])
async def test_unparseable_config_refuses_with_misconfigured(
    config_home: Path, content: str
) -> None:
    # A config the runner can't read must not quietly turn the relay off.
    (config_home / "config.yaml").write_text(content)

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await ensure_relay_token("s-1", "codex-native")

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED


async def test_unreadable_config_refuses_with_misconfigured(config_home: Path) -> None:
    (config_home / "config.yaml").mkdir()

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await ensure_relay_token("s-1", "opencode-native")

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED


@pytest.mark.parametrize(
    ("content", "where"),
    [
        # The flow sequence opened on line 2 is broken by the mapping on line 3.
        ("api_key: sk-test-made-up-value\nproviders: [\n  - name: {x\n", "line "),
        ("- sk-test-made-up-value\n", None),
        (None, None),
    ],
    ids=["parse-error", "not-a-mapping", "unreadable"],
)
async def test_a_broken_config_file_names_the_file_and_never_its_content(
    config_home: Path, content: str | None, where: str | None
) -> None:
    path = config_home / "config.yaml"
    if content is None:
        path.mkdir()
    else:
        path.write_text(content)

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await ensure_relay_token("s-1", "codex-native")

    message = refused.value.message
    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED
    assert message.startswith(f"Zof Neutral couldn't read {path}")
    assert message.endswith(": fix it, then retry.")
    assert ("line " in message and ", column " in message) is (where is not None)
    # A file that may hold no relay at all gets no relay wording, and no value leaks.
    assert "relay" not in message.lower()
    assert "sk-test" not in message and "{x" not in message


def test_a_parse_error_names_the_parsers_line_and_column(config_home: Path) -> None:
    from zof_neutral.onboarding.provider_config import (
        ConfigFileUnreadableError,
        load_model_relay_settings,
    )

    (config_home / "config.yaml").write_text("providers:\n  a: 1\n b: 2\n")

    with pytest.raises(ConfigFileUnreadableError) as error:
        load_model_relay_settings()

    assert "(line 3, column 2)" in str(error.value)


def test_a_config_under_home_is_shown_from_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.onboarding.provider_config import (
        ConfigFileUnreadableError,
        load_model_relay_settings,
    )

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ZOF_NEUTRAL_CONFIG_HOME", raising=False)
    (tmp_path / ".zof-neutral").mkdir()
    (tmp_path / ".zof-neutral" / "config.yaml").write_text("- not a mapping\n")

    with pytest.raises(ConfigFileUnreadableError) as error:
        load_model_relay_settings()

    assert str(error.value) == (
        "Zof Neutral couldn't read ~/.zof-neutral/config.yaml: fix it, then retry."
    )


@pytest.mark.parametrize("harness", ["codex-native", "claude-native", "codex", "claude-sdk"])
async def test_background_titles_never_spawn_a_harness_while_the_relay_is_on(
    config_home: Path, socket_dir: Path, monkeypatch: pytest.MonkeyPatch, harness: str
) -> None:
    from zof_neutral.runner.background_titles import service

    write_config(config_home, relay=relay_block(socket_dir))
    spawned: list[str] = []

    async def generator(context: Any) -> str:
        spawned.append(context.harness)
        return "title"

    monkeypatch.setattr(service, "load_object", lambda _path: generator)
    context = service.BackgroundTitleContext(
        prompt="hi",
        harness=harness,
        spawn_env={},
        process_manager=None,  # type: ignore[arg-type]
    )

    assert await service.generate_background_title(context) is None
    assert spawned == []

    write_config(config_home, relay=None)
    assert await service.generate_background_title(context) == "title"


async def test_session_end_without_a_relay_reads_no_config(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected() -> None:
        raise AssertionError("config read on a runner that never had a relay")

    monkeypatch.setattr(model_relay_session, "load_model_relay_settings", unexpected)

    await revoke_relay_session("s-1")


async def test_concurrent_launches_share_one_registration_and_free_the_lock(
    relay: RunningRelay,
) -> None:
    first, second = await asyncio.gather(
        ensure_relay_token("s-1", "codex-native"), ensure_relay_token("s-1", "codex-native")
    )
    assert first is not None and second is not None and first.token == second.token

    await asyncio.gather(revoke_relay_session("s-1"), ensure_relay_token("s-1", "codex-native"))

    sessions = model_relay_session._sessions
    assert sessions is not None and sessions._locks == {}


@pytest.mark.parametrize(
    ("binding", "requested"),
    [
        (
            {"provider": "example", "model_allowlist": ["zof-fast", "gpt-other"]},
            ["zof-fast", "gpt-other"],
        ),
        ({"provider": "example", "default_model": "gpt-main"}, ["gpt-main"]),
    ],
)
async def test_register_asks_for_the_binding_models(
    relay: RunningRelay,
    config_home: Path,
    socket_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    binding: dict[str, object],
    requested: list[str],
) -> None:
    write_config(config_home, relay=relay_block(socket_dir), bindings={"pi-native": binding})
    asked: list[tuple[str, ...]] = []
    register = model_relay_session.ModelRelayClient.register

    async def record(self: Any, session_id: str, harness: str, models: tuple[str, ...]) -> Any:
        asked.append(models)
        return await register(self, session_id, harness, models)

    monkeypatch.setattr(model_relay_session.ModelRelayClient, "register", record)

    launch = await ensure_relay_token("s-1", "pi-native")

    assert asked == [tuple(requested)]
    assert launch is not None and await token_is_live(relay, launch.token)


@pytest.mark.parametrize(
    "bindings", [{}, {"pi-native": {"provider": "example", "model_allowlist": []}}]
)
async def test_no_usable_binding_means_no_launch(
    relay: RunningRelay, config_home: Path, socket_dir: Path, bindings: dict[str, object]
) -> None:
    write_config(config_home, relay=relay_block(socket_dir), bindings=bindings)

    with pytest.raises(ModelRelayLaunchRefused) as refused:
        await ensure_relay_token("s-1", "pi-native")

    assert refused.value.relay_code is RefusalCode.MODEL_RELAY_MISCONFIGURED
    assert relay.relay.table.entries() == ()


async def test_token_is_cached_per_session_and_renewed_after_a_relay_restart(
    relay: RunningRelay, socket_dir: Path
) -> None:
    first = await ensure_relay_token("s-1", "codex-native")
    again = await ensure_relay_token("s-1", "codex-native")
    assert first is not None and again is not None
    assert again.token == first.token

    await relay.stop()
    restarted = await start_relay(relay_config(socket_dir), FakeCredential())
    try:
        renewed = await ensure_relay_token("s-1", "codex-native")
        assert renewed is not None and renewed.token != first.token
        assert await token_is_live(restarted, renewed.token)
    finally:
        await restarted.stop()


async def test_revoke_is_idempotent_and_resume_gets_a_new_token(relay: RunningRelay) -> None:
    first = await ensure_relay_token("s-1", "pi-native")
    assert first is not None

    await revoke_relay_session("s-1")
    await revoke_relay_session("s-1")
    await revoke_relay_session("never-launched")

    assert not await token_is_live(relay, first.token)
    resumed = await ensure_relay_token("s-1", "pi-native")
    assert resumed is not None and resumed.token != first.token
    assert await token_is_live(relay, resumed.token)


async def test_relay_down_at_revoke_is_logged_not_raised(
    relay: RunningRelay, caplog: pytest.LogCaptureFixture
) -> None:
    launch = await ensure_relay_token("s-1", "codex-native")
    assert launch is not None
    await relay.stop()

    with caplog.at_level(logging.WARNING, logger=model_relay_session.__name__):
        await revoke_relay_session("s-1")

    assert "model_relay_unavailable" in caplog.text
    assert launch.token not in caplog.text and "zrt_" not in caplog.text


async def test_token_stays_in_memory_only(
    relay: RunningRelay, config_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    saved = tmp_path / "inference.json"
    saved.write_text(json.dumps({"providers": PROVIDERS, "inference": {"harnesses": BINDINGS}}))
    monkeypatch.setenv("ZOF_NEUTRAL_INFERENCE_CONFIG", str(saved))
    before = {path: path.read_bytes() for path in (saved, config_home / "config.yaml")}

    launch = await ensure_relay_token("s-1", "opencode-native")

    assert launch is not None
    assert launch.token not in repr(launch)
    assert launch.harness_env("ZOF_NEUTRAL_OC_PROVIDER_KEY") == {
        "ZOF_NEUTRAL_OC_PROVIDER_KEY": launch.token
    }
    assert launch.base_url.startswith("http://127.0.0.1:") and launch.base_url.endswith("/v1")
    assert {path: path.read_bytes() for path in before} == before
    assert all(launch.token not in value for value in os.environ.values())


# Every launch path goes through a builder that registers before the harness starts.


async def test_launch_native_terminal_needs_a_relay_token(
    config_home: Path,
    socket_dir: Path,
    tmp_path: Path,
    stop_before_harness: list[str],
    built_configs: list[Any],
) -> None:
    write_config(config_home, relay=relay_block(socket_dir))
    published: list[Any] = []

    launched = await _launch_native_terminal(
        "codex-native", launch_context("s-1", tmp_path, published), ensure_locks={}
    )

    assert launched is False
    assert stop_before_harness == []
    assert "model_relay_unavailable" in json.dumps(published)

    running = await start_relay(relay_config(socket_dir), FakeCredential())
    try:
        with pytest.raises(_Stop):
            await _launch_native_terminal(
                "codex-native",
                launch_context("s-1", tmp_path, published),
                ensure_locks={},
                reraise=True,
            )
        relay_launch = built_configs[-1].relay
        assert isinstance(relay_launch, RelayLaunch)
        assert await token_is_live(running, relay_launch.token)
    finally:
        await running.stop()


async def test_ensure_native_terminal_needs_a_relay_token(
    config_home: Path,
    socket_dir: Path,
    tmp_path: Path,
    stop_before_harness: list[str],
    built_configs: list[Any],
) -> None:
    write_config(config_home, relay=relay_block(socket_dir))

    response = await _ensure_native_terminal(
        "pi", launch_context("s-1", tmp_path, []), ensure_locks={}
    )

    assert response is not None and response.status_code >= 400
    assert stop_before_harness == []
    assert b"model_relay_unavailable" in bytes(response.body)

    running = await start_relay(relay_config(socket_dir), FakeCredential())
    try:
        response = await _ensure_native_terminal(
            "pi", launch_context("s-1", tmp_path, []), ensure_locks={}
        )
        assert stop_before_harness == ["bridge"]
        relay_launch = built_configs[-1].relay
        assert isinstance(relay_launch, RelayLaunch)
        assert await token_is_live(running, relay_launch.token)
    finally:
        await running.stop()


async def test_opencode_relaunch_from_native_controls_needs_a_relay_token(
    config_home: Path,
    socket_dir: Path,
    tmp_path: Path,
    stop_before_harness: list[str],
    built_configs: list[Any],
) -> None:
    write_config(config_home, relay=relay_block(socket_dir))
    client = _SnapshotClient({"workspace": str(tmp_path)})

    async def relaunch() -> None:
        # The /clear control calls the OpenCode builder directly, outside the launch shell.
        await orchestration._auto_create_opencode_terminal(
            "s-1",
            SessionResourceRegistry(),
            lambda *_a: None,
            server_client=client,  # type: ignore[arg-type]  # answers only the snapshot fetch
            fresh=True,
        )

    with pytest.raises(ModelRelayLaunchRefused):
        await relaunch()
    assert stop_before_harness == []

    running = await start_relay(relay_config(socket_dir), FakeCredential())
    try:
        with pytest.raises(_Stop):
            await relaunch()
        relay_launch = built_configs[-1].relay
        assert isinstance(relay_launch, RelayLaunch)
        assert await token_is_live(running, relay_launch.token)
    finally:
        await running.stop()


async def test_codex_relaunch_on_thread_needs_a_relay_token(
    relay: RunningRelay, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[str] = []
    launched: list[_CodexNativeLaunchConfig] = []

    class _Registry:
        async def close_terminal(self, session_id: str, terminal_id: str) -> bool:
            closed.append(terminal_id)
            return True

    async def resolve_cli(**_kwargs: Any) -> list[str]:
        return ["codex"]

    async def launch_tui(*_args: Any, launch_config: _CodexNativeLaunchConfig, **_kw: Any) -> None:
        launched.append(launch_config)

    monkeypatch.setattr(orchestration, "_resolve_codex_terminal_cli", resolve_cli)
    monkeypatch.setattr(orchestration, "_launch_codex_native_tui", launch_tui)
    base = _CodexNativeLaunchConfig(
        workspace=tmp_path,
        policy_server_url="http://127.0.0.1:8123",
        terminal_launch_args=None,
        model_override=None,
        external_session_id="thread_old",
        fork_source_id=None,
        fork_source_external_id=None,
        fork_carry_history=False,
        bypass_sandbox=False,
    )

    async def relaunch(config: _CodexNativeLaunchConfig) -> None:
        await orchestration._relaunch_codex_native_tui_on_thread(
            "s-1",
            "thread_new",
            resource_registry=_Registry(),  # type: ignore[arg-type]
            publish_event=lambda *_a: None,
            app_server=object(),  # type: ignore[arg-type]
            launch_config=config,
            bridge_dir=tmp_path,
            agent_spec=None,
        )

    with pytest.raises(ModelRelayLaunchRefused):
        await relaunch(base)
    assert closed == [] and launched == []

    relay_launch = await ensure_relay_token("s-1", "codex-native")
    assert relay_launch is not None
    await relaunch(orchestration.dataclasses.replace(base, relay=relay_launch))
    assert launched[-1].relay == relay_launch


async def test_pi_resume_registers_again_after_the_session_was_reaped(
    relay: RunningRelay,
    tmp_path: Path,
    stop_before_harness: list[str],
    built_configs: list[Any],
) -> None:
    async def launch(snapshot: dict[str, Any]) -> RelayLaunch:
        with pytest.raises(_Stop):
            await orchestration._auto_create_pi_terminal(
                "s-1",
                SessionResourceRegistry(),
                lambda *_a: None,
                server_client=_SnapshotClient(snapshot),  # type: ignore[arg-type]
            )
        relay_launch = built_configs[-1].relay
        assert isinstance(relay_launch, RelayLaunch)
        return relay_launch

    first = await launch({"workspace": str(tmp_path)})
    await revoke_relay_session("s-1")
    resumed = await launch({"workspace": str(tmp_path), "external_session_id": "pi-session-1"})

    assert resumed.token != first.token
    assert not await token_is_live(relay, first.token)
    assert await token_is_live(relay, resumed.token)


# Session end revokes.


@pytest.mark.parametrize("route", ["/v1/sessions/{id}", "/v1/sessions/{id}/resources"])
async def test_session_delete_and_cleanup_revoke(relay: RunningRelay, route: str) -> None:
    launch = await ensure_relay_token("conv_relay", "codex-native")
    assert launch is not None
    app = create_runner_app(server_client=NullServerClient())  # type: ignore[arg-type]
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        response = await client.delete(route.format(id="conv_relay"))

    assert response.status_code == 200
    assert not await token_is_live(relay, launch.token)


async def test_idle_reap_revokes(relay: RunningRelay, tmp_path: Path) -> None:
    launch = await ensure_relay_token("conv_reaped", "codex-native")
    assert launch is not None
    app = create_runner_app(
        server_client=NullServerClient(),  # type: ignore[arg-type]
        terminal_registry=TerminalRegistry(),
    )
    reaper = app.state.native_pane_reaper
    assert reaper is not None

    await reaper._reap(
        PaneRef(
            "conv_reaped", terminal_resource_id("codex", "main"), "codex", tmp_path / "tmux.sock"
        )
    )

    assert not await token_is_live(relay, launch.token)


async def test_runner_lifespan_starts_one_forwarder_only_with_the_block(
    config_home: Path, socket_dir: Path
) -> None:
    write_config(config_home, relay=None)
    await model_relay_session.start_model_relay()
    assert model_relay_session._sessions is None

    write_config(config_home, relay=relay_block(socket_dir))
    await model_relay_session.start_model_relay()
    sessions = model_relay_session._sessions
    assert sessions is not None
    await model_relay_session.start_model_relay()
    assert model_relay_session._sessions is sessions
    assert sessions.base_url.startswith("http://127.0.0.1:")

    await model_relay_session.stop_model_relay()
    assert model_relay_session._sessions is None


@pytest.mark.parametrize(
    ("code", "sentence"),
    [
        (
            RefusalCode.MODEL_RELAY_UNAVAILABLE,
            "Zof Neutral's model relay isn't running on this host; start it, then retry.",
        ),
        (
            RefusalCode.MODEL_RELAY_MISCONFIGURED,
            "Zof Neutral's model relay settings on this host are invalid; fix the model_relay "
            "block or this harness's inference binding, then retry.",
        ),
        (
            RefusalCode.MODEL_RELAY_UNSUPPORTED_HARNESS,
            "This harness can't run while Zof Neutral's model relay is on; use Codex, OpenCode "
            "or Pi on this host.",
        ),
    ],
)
def test_start_failure_card_names_the_relay_refusal(code: RefusalCode, sentence: str) -> None:
    """The card's headline says what the relay needs, not the generic harness-setup line."""
    payload = orchestration._native_terminal_start_error_payload(
        ModelRelayLaunchRefused(code), "OpenCode", session_id="s-1"
    )

    assert payload["code"] == "harness_not_configured"
    assert payload["title"] == sentence
    assert payload["message"].startswith(f"{sentence} ({code.value})")


def test_unreadable_config_card_headline_does_not_repeat_its_detail() -> None:
    detail = "config.yaml cannot be parsed at line 2, column 3; fix it, then retry."

    refused = ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED, detail)

    assert refused.message == detail
    assert refused.title == "Zof Neutral can't read config.yaml on this host; fix it, then retry."
