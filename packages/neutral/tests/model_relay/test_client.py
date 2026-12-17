from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest

from tests.model_relay.conftest import FakeCredential, RunningRelay
from zof_neutral.model_relay.client import ModelRelayClient, RelayCallError
from zof_neutral.model_relay.codes import RefusalCode

pytestmark = pytest.mark.posix_only

type RelayFactory = Callable[..., Awaitable[RunningRelay]]


def _client(running: RunningRelay) -> ModelRelayClient:
    sockets = running.config.sockets
    return ModelRelayClient(sockets.control, sockets.data)


async def test_health_reports_ready_and_unavailable_credential(
    relay_factory: RelayFactory,
) -> None:
    ready = await relay_factory()
    assert await _client(ready).health() is True
    await ready.stop()

    unavailable = await relay_factory(credential=FakeCredential(available=False))
    assert await _client(unavailable).health() is False


async def test_missing_socket_is_unavailable(socket_dir: Path) -> None:
    client = ModelRelayClient(socket_dir / "control.sock", socket_dir / "data.sock")

    for call in (client.health(), client.register("s-1", "codex-native", ("gpt-main",))):
        with pytest.raises(RelayCallError) as raised:
            await call
        assert raised.value.code is RefusalCode.MODEL_RELAY_UNAVAILABLE


async def test_register_returns_the_token_and_granted_models(relay_factory: RelayFactory) -> None:
    running = await relay_factory()

    registration = await _client(running).register(
        "s-1", "codex-native", ("zof-fast", "not-on-relay")
    )

    assert registration.token.startswith("zrt_")
    assert registration.models == ("gpt-main", "zof-fast")
    assert registration.expires_at == int(running.clock.now) + 7200
    assert registration.token not in repr(registration)
    models = await running.data.get(
        "/v1/models", headers={"Authorization": f"Bearer {registration.token}"}
    )
    assert models.status_code == 200


async def test_register_refusals_carry_the_relay_code(relay_factory: RelayFactory) -> None:
    running = await relay_factory(max_live_sessions=1)
    client = _client(running)

    with pytest.raises(RelayCallError) as not_allowed:
        await client.register("s-1", "codex-native", ("unknown-model",))
    assert not_allowed.value.code is RefusalCode.MODEL_NOT_ALLOWED

    await client.register("s-1", "codex-native", ("gpt-main",))
    with pytest.raises(RelayCallError) as full:
        await client.register("s-2", "codex-native", ("gpt-main",))
    assert full.value.code is RefusalCode.RELAY_SESSIONS_FULL

    # A request the relay can't parse is our setup error, not the caller's.
    with pytest.raises(RelayCallError) as invalid:
        await client.register("bad id with spaces", "codex-native", ("gpt-main",))
    assert invalid.value.code is RefusalCode.MODEL_RELAY_MISCONFIGURED


async def test_revoke_is_idempotent_and_ends_the_token(relay_factory: RelayFactory) -> None:
    running = await relay_factory()
    client = _client(running)
    registration = await client.register("s-1", "codex-native", ("gpt-main",))
    assert await client.token_is_live(registration.token) is True

    await client.revoke("s-1")
    await client.revoke("s-1")
    await client.revoke("never-registered")

    assert await client.token_is_live(registration.token) is False


async def test_token_check_after_relay_restart_is_not_live(
    relay_factory: RelayFactory,
) -> None:
    first = await relay_factory()
    token = (await _client(first).register("s-1", "codex-native", ("gpt-main",))).token
    await first.stop()

    second = await relay_factory()

    assert await _client(second).token_is_live(token) is False
