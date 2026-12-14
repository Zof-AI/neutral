"""With the model relay on, session titles come only from a short-lived relay registration."""

from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.model_relay.conftest import (
    FakeCredential,
    FakeUpstream,
    RunningRelay,
    fake_jwt,
    json_handler,
    relay_config,
    start_relay,
)
from tests.model_relay.conftest import upstream as upstream  # re-exported fixture
from zof_neutral.model_relay.client import ModelRelayClient
from zof_neutral.runner import model_relay_session
from zof_neutral.runner.background_titles import service
from zof_neutral.runner.background_titles.service import (
    BackgroundTitleContext,
    BackgroundTitleUnsupported,
)
from zof_neutral.runner.model_relay_session import ensure_relay_token

pytestmark = pytest.mark.posix_only

RELAY_HARNESS_NAMES = ("codex-native", "opencode-native", "pi-native")
PROVIDERS = {
    "example": {"kind": "gateway", "relay": True, "openai": {"models": {"default": "gpt-main"}}}
}
# The title asks only for the binding's default model, which the relay resolves (alias).
BINDINGS = {
    harness: {
        "provider": "example",
        "default_model": "zof-fast",
        "model_allowlist": ["gpt-main", "zof-fast"],
    }
    for harness in RELAY_HARNESS_NAMES
}
HOST_TOKEN = fake_jwt("host-model-token")
PROMPT = "please fix the login bug"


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
    monkeypatch.setenv("ZOF_HOST_MODEL_TOKEN", HOST_TOKEN)
    return home


def write_config(
    home: Path, socket_dir: Path | None, bindings: dict[str, object] | None = None
) -> None:
    config: dict[str, object] = {
        "providers": PROVIDERS,
        "inference": {"harnesses": BINDINGS if bindings is None else bindings},
    }
    if socket_dir is not None:
        config["model_relay"] = {
            "control_socket": str(socket_dir / "control.sock"),
            "data_socket": str(socket_dir / "data.sock"),
        }
    (home / "config.yaml").write_text(yaml.safe_dump(config))


TITLE_ANSWER = {
    "id": "resp_1",
    "output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "content": [{"type": "output_text", "text": "  Fix Login Bug\n"}]},
    ],
    "usage": {"total_tokens": 9},
}


@pytest.fixture(autouse=True)
async def reset_relay_state() -> AsyncIterator[None]:
    yield
    await model_relay_session.stop_model_relay()


@pytest.fixture
async def relay(
    socket_dir: Path, config_home: Path, upstream: FakeUpstream
) -> AsyncIterator[RunningRelay]:
    upstream.handler = json_handler(200, TITLE_ANSWER)
    running = await start_relay(
        relay_config(socket_dir), FakeCredential(), upstream_port=upstream.port
    )
    write_config(config_home, socket_dir)
    yield running
    if not running.task.done():
        await running.stop()


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, tuple[str, ...]]]:
    calls: list[tuple[str, str, tuple[str, ...]]] = []
    original = ModelRelayClient.register

    async def spy(self: ModelRelayClient, session_id: str, harness: str, models: Any) -> Any:
        calls.append((session_id, harness, tuple(models)))
        return await original(self, session_id, harness, models)

    monkeypatch.setattr(ModelRelayClient, "register", spy)
    return calls


@pytest.fixture
def no_other_route(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Any harness process or registered (non-relay) title generator is a failure."""
    attempts: list[str] = []

    async def spawn(*args: Any, **_kwargs: Any) -> Any:
        attempts.append(f"spawn:{args[0]}")
        raise AssertionError("a title process started")

    def load(path: str) -> Any:
        attempts.append(f"generator:{path}")
        raise AssertionError("a non-relay title generator ran")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(service, "load_object", load)
    return attempts


def title_context(harness: str, session_id: str | None = "s-1") -> BackgroundTitleContext:
    return BackgroundTitleContext(
        prompt=PROMPT,
        harness=harness,
        spawn_env={"ZOF_HOST_MODEL_TOKEN": HOST_TOKEN},
        process_manager=None,  # type: ignore[arg-type]
        session_id=session_id,
    )


def live_sessions(running: RunningRelay) -> set[str]:
    return {entry.session_id for entry in running.relay.table.live_entries(running.clock())}


@pytest.mark.parametrize("harness", RELAY_HARNESS_NAMES)
async def test_title_goes_through_its_own_relay_registration_and_is_revoked(
    relay: RunningRelay,
    upstream: FakeUpstream,
    registered: list[tuple[str, str, tuple[str, ...]]],
    no_other_route: list[str],
    harness: str,
) -> None:
    session = await ensure_relay_token("s-1", harness)
    assert session is not None

    title = await service.generate_background_title(title_context(harness))

    assert title == "Fix Login Bug"
    title_id, title_harness, title_models = registered[-1]
    assert title_id.startswith("s-1:title:") and title_id[len("s-1:title:") :].isdigit()
    assert (title_harness, title_models) == (harness, ("zof-fast",))
    [request] = upstream.calls
    assert request.path == "/openai/v1/responses"
    body = json.loads(request.body)
    assert body["model"] == "gpt-main"
    assert body["stream"] is False
    assert PROMPT in body["input"] and "<user_message>" in body["input"]
    # The relay added its own credential; neither the relay token nor a host credential left.
    assert request.headers["authorization"] == f"Bearer {fake_jwt('first')}"
    assert HOST_TOKEN not in request.body.decode()
    # Only the title's registration is gone; the session keeps its own token.
    assert live_sessions(relay) == {"s-1"}
    assert no_other_route == []


async def test_relay_down_means_no_title_and_nothing_else_runs(
    config_home: Path, socket_dir: Path, no_other_route: list[str]
) -> None:
    write_config(config_home, socket_dir)

    assert await service.generate_background_title(title_context("codex-native")) is None
    assert no_other_route == []


async def test_refused_registration_means_no_title(
    relay: RunningRelay,
    upstream: FakeUpstream,
    config_home: Path,
    socket_dir: Path,
    no_other_route: list[str],
) -> None:
    write_config(
        config_home,
        socket_dir,
        bindings={"codex-native": {"provider": "example", "default_model": "not-on-relay"}},
    )

    assert await service.generate_background_title(title_context("codex-native")) is None
    assert upstream.calls == [] and no_other_route == []


async def test_a_title_cancelled_mid_call_still_revokes_its_token(
    relay: RunningRelay, upstream: FakeUpstream, no_other_route: list[str]
) -> None:
    async def hang(_scope: Any, receive: Any, _send: Any) -> None:
        await upstream.wait_disconnect(receive)

    upstream.handler = hang
    await ensure_relay_token("s-1", "codex-native")

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.5):
            await service.generate_background_title(title_context("codex-native"))

    assert len(upstream.calls) == 1
    assert live_sessions(relay) == {"s-1"}
    assert no_other_route == []


async def test_overlapping_titles_register_apart_and_both_finish(
    relay: RunningRelay,
    upstream: FakeUpstream,
    registered: list[tuple[str, str, tuple[str, ...]]],
    no_other_route: list[str],
) -> None:
    both_in_flight = asyncio.Event()
    answer = json_handler(200, TITLE_ANSWER)

    async def hold_until_both(scope: Any, receive: Any, send: Any) -> None:
        if len(upstream.calls) == 2:
            both_in_flight.set()
        await both_in_flight.wait()
        await answer(scope, receive, send)

    upstream.handler = hold_until_both

    titles = await asyncio.gather(
        service.generate_background_title(title_context("codex-native")),
        service.generate_background_title(title_context("codex-native")),
    )

    # Distinct ids, so neither registration replaced or revoked the other's token.
    assert titles == ["Fix Login Bug", "Fix Login Bug"]
    assert len({call[0] for call in registered}) == 2
    assert live_sessions(relay) == set() and no_other_route == []


async def test_failed_title_call_means_no_title_and_the_token_is_revoked(
    relay: RunningRelay,
    upstream: FakeUpstream,
    caplog: pytest.LogCaptureFixture,
    no_other_route: list[str],
) -> None:
    upstream.handler = json_handler(500, {"error": {"message": "boom"}})

    assert await service.generate_background_title(title_context("pi-native")) is None
    assert len(upstream.calls) == 1
    assert live_sessions(relay) == set()
    assert "boom" not in caplog.text and no_other_route == []


async def test_a_title_needs_a_session_id_while_the_relay_is_on(
    relay: RunningRelay, upstream: FakeUpstream, no_other_route: list[str]
) -> None:
    title = await service.generate_background_title(title_context("codex-native", None))

    assert title is None
    assert upstream.calls == [] and no_other_route == []


@pytest.mark.parametrize("harness", ["claude-native", "claude-sdk", "codex"])
async def test_harnesses_the_relay_cannot_serve_get_no_title(
    relay: RunningRelay, upstream: FakeUpstream, no_other_route: list[str], harness: str
) -> None:
    assert await service.generate_background_title(title_context(harness)) is None
    assert upstream.calls == [] and no_other_route == []


async def test_unreadable_config_keeps_titles_off(
    config_home: Path, no_other_route: list[str]
) -> None:
    (config_home / "config.yaml").write_text("providers: [unclosed\n")

    assert await service.generate_background_title(title_context("codex-native")) is None
    assert no_other_route == []


async def test_without_a_relay_block_titles_run_as_today(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_config(config_home, None)
    seen: list[str] = []

    async def generator(context: BackgroundTitleContext) -> str:
        seen.append(context.harness)
        return "title"

    monkeypatch.setattr(service, "load_object", lambda _path: generator)

    assert await service.generate_background_title(title_context("codex-native")) == "title"
    assert seen[0] == "codex-native"
    assert model_relay_session._sessions is None


@pytest.mark.parametrize("harness", ["opencode-native", "pi-native"])
async def test_relay_only_title_harnesses_stay_unsupported_without_the_relay(
    config_home: Path, harness: str
) -> None:
    write_config(config_home, None)

    with pytest.raises(BackgroundTitleUnsupported):
        await service.generate_background_title(title_context(harness))
