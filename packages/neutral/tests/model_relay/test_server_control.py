from __future__ import annotations

import asyncio
import logging
import os
import socket
import stat
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from tests.model_relay.conftest import (
    Clock,
    FakeCredential,
    FakeUpstream,
    RunningRelay,
    relay_config,
    start_relay,
)
from zof_neutral.inner.credential_lifecycle import CredentialUnavailableError
from zof_neutral.model_relay import server
from zof_neutral.model_relay.config import TcpAddress
from zof_neutral.model_relay.credentials import RelayCredential

pytestmark = pytest.mark.posix_only

type RelayFactory = Callable[..., Awaitable[RunningRelay]]


async def test_health_reports_a_ready_credential(relay_factory: RelayFactory) -> None:
    running = await relay_factory()

    response = await running.control.get("/health")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "credential": "ready"}


async def test_register_answers_the_token_once_with_models_and_expiry(
    relay_factory: RelayFactory,
) -> None:
    running = await relay_factory()

    response = await running.control.post(
        "/sessions",
        json={"session_id": "s-1", "harness": "codex", "models": ["zof-fast", "unknown"]},
    )

    assert response.status_code == 200
    payload = response.json()
    assert set(payload) == {"token", "models", "expires_at"}
    assert payload["token"].startswith("zrt_") and len(payload["token"]) == 47
    assert payload["models"] == ["gpt-main", "zof-fast"]
    assert payload["expires_at"] == int(running.clock.now) + 7200
    # The clear token is never stored, so nothing can hand it out a second time.
    assert all(payload["token"] not in repr(entry) for entry in running.relay.table.entries())


async def test_reregistering_a_session_revokes_its_old_token(relay_factory: RelayFactory) -> None:
    running = await relay_factory()
    old = await running.register("s-1")
    await running.register("s-1")

    response = await running.data.get("/v1/models", headers={"Authorization": f"Bearer {old}"})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "relay_token_revoked"


async def test_delete_session_is_idempotent_and_revokes(relay_factory: RelayFactory) -> None:
    running = await relay_factory()
    token = await running.register("s-1")

    first = await running.control.delete("/sessions/s-1")
    second = await running.control.delete("/sessions/s-1")
    never = await running.control.delete("/sessions/never-registered")
    after = await running.data.get("/v1/models", headers={"Authorization": f"Bearer {token}"})

    assert [first.status_code, second.status_code, never.status_code] == [200, 200, 200]
    assert after.json()["error"]["code"] == "relay_token_revoked"


async def test_sessions_full_is_429_with_retry_after(relay_factory: RelayFactory) -> None:
    running = await relay_factory(max_live_sessions=2)
    await running.register("s-1")
    await running.register("s-2")

    response = await running.control.post(
        "/sessions", json={"session_id": "s-3", "harness": "codex", "models": ["gpt-main"]}
    )

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "relay_sessions_full"
    assert int(response.headers["retry-after"]) > 0


@pytest.mark.parametrize(
    "payload",
    [
        b"not json",
        b"[]",
        b'{"session_id": "s", "harness": "codex"}',
        b'{"session_id": "", "harness": "codex", "models": ["gpt-main"]}',
        b'{"session_id": "has space", "harness": "codex", "models": ["gpt-main"]}',
        b'{"session_id": "s", "harness": "codex", "models": "gpt-main"}',
        b'{"session_id": "s", "harness": "codex", "models": ["gpt-main"], "extra": 1}',
    ],
)
async def test_register_with_an_invalid_body_is_400(
    relay_factory: RelayFactory, payload: bytes
) -> None:
    running = await relay_factory()

    response = await running.control.post("/sessions", content=payload)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "body_invalid"


async def test_register_cannot_add_a_model_the_relay_does_not_serve(
    relay_factory: RelayFactory,
) -> None:
    running = await relay_factory()

    response = await running.control.post(
        "/sessions", json={"session_id": "s", "harness": "codex", "models": ["gpt-elsewhere"]}
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "model_not_allowed"


async def test_control_routes_are_404_on_the_data_socket_and_back(
    relay_factory: RelayFactory,
) -> None:
    running = await relay_factory()
    token = await running.register()

    on_data = await running.data.post(
        "/sessions", json={"session_id": "s", "harness": "codex", "models": ["gpt-main"]}
    )
    health_on_data = await running.data.get("/health")
    on_control = await running.control.get(
        "/v1/models", headers={"Authorization": f"Bearer {token}"}
    )
    wrong_method = await running.control.put("/health")

    for response in (on_data, health_on_data, on_control, wrong_method):
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "route_not_allowed"


class _DownSource:
    name = "imds"

    async def fetch(self) -> str:
        raise CredentialUnavailableError("down")

    def changed(self) -> bool:
        return False

    async def close(self) -> None:
        return None


async def _parked_sleep(_: float) -> None:
    await asyncio.Future()


async def test_credential_down_at_start_still_serves_and_says_unavailable(
    socket_dir: Path, upstream: FakeUpstream
) -> None:
    credential = RelayCredential(_DownSource(), sleep=_parked_sleep)
    running = await start_relay(relay_config(socket_dir), credential, upstream_port=upstream.port)
    try:
        token = await running.register()
        health = await running.control.get("/health")
        call = await running.data.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "gpt-main", "input": "hi"},
        )
    finally:
        await running.stop()

    assert health.json() == {"ok": False, "credential": "unavailable"}
    assert call.status_code == 503
    assert call.json()["error"]["code"] == "credential_unavailable"
    assert int(call.headers["retry-after"]) > 0
    assert upstream.calls == []


async def test_restart_forgets_tokens_and_reuses_socket_paths(
    socket_dir: Path, upstream: FakeUpstream
) -> None:
    config = relay_config(socket_dir)
    first = await start_relay(config, FakeCredential(), upstream_port=upstream.port)
    token = await first.register()
    await first.stop()
    # A crash leaves socket files behind; the next start must replace them.
    for path in (config.sockets.control, config.sockets.data):
        stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        if not path.exists():
            stale.bind(str(path))
        stale.close()

    second = await start_relay(config, FakeCredential(), upstream_port=upstream.port)
    try:
        response = await second.data.get(
            "/v1/models", headers={"Authorization": f"Bearer {token}"}
        )
    finally:
        await second.stop()

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "relay_token_unknown"


async def test_sockets_never_pass_through_a_wider_mode(
    socket_dir: Path, upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[int] = []
    real_chmod = os.chmod

    def recording_chmod(path: str | Path, mode: int) -> None:
        seen.append(stat.S_IMODE(os.stat(path).st_mode))
        real_chmod(path, mode)

    monkeypatch.setattr(server.os, "chmod", recording_chmod)
    config = relay_config(socket_dir)
    running = await start_relay(config, FakeCredential(), upstream_port=upstream.port)
    try:
        modes = [
            stat.S_IMODE(os.stat(p).st_mode) for p in (config.sockets.control, config.sockets.data)
        ]
    finally:
        await running.stop()

    assert len(seen) == 2
    assert all(mode & 0o117 == 0 for mode in seen)
    assert modes == [0o660, 0o660]


def test_bind_refuses_a_path_that_is_not_a_socket(socket_dir: Path) -> None:
    path = socket_dir / "control.sock"
    path.write_text("not a socket")

    with pytest.raises(server.RelayStartError):
        server.bind_unix_socket(path, 0o660)

    assert path.read_text() == "not a socket"


def test_bind_refuses_a_socket_another_relay_is_serving(socket_dir: Path) -> None:
    path = socket_dir / "control.sock"
    live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    live.bind(str(path))
    live.listen(1)
    try:
        with pytest.raises(server.RelayStartError):
            server.bind_unix_socket(path, 0o660)
    finally:
        live.close()


async def test_data_tcp_serves_the_data_app_on_loopback(
    socket_dir: Path, upstream: FakeUpstream
) -> None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    base = relay_config(socket_dir)
    config = replace(base, sockets=replace(base.sockets, data_tcp=TcpAddress("127.0.0.1", port)))
    running = await start_relay(config, FakeCredential(), upstream_port=upstream.port)
    try:
        token = await running.register()
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as client:
            response = await client.get("/v1/models", headers={"Authorization": f"Bearer {token}"})
            control = await client.get("/health")
    finally:
        await running.stop()

    assert response.status_code == 200
    assert control.status_code == 404


async def test_stop_drains_an_open_stream(socket_dir: Path, upstream: FakeUpstream) -> None:
    release = asyncio.Event()

    async def slow_stream(
        scope: object, receive: object, send: Callable[..., Awaitable[None]]
    ) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream")],
            }
        )
        await send({"type": "http.response.body", "body": b"data: {}\n\n", "more_body": True})
        await release.wait()
        await send({"type": "http.response.body", "body": b"data: [DONE]\n\n"})

    upstream.handler = slow_stream
    running = await start_relay(
        relay_config(socket_dir), FakeCredential(), upstream_port=upstream.port
    )
    token = await running.register()
    chunks: list[bytes] = []
    async with running.data.stream(
        "POST",
        "/v1/responses",
        headers={"Authorization": f"Bearer {token}"},
        json={"model": "gpt-main", "input": "hi", "stream": True},
    ) as response:
        stream = response.aiter_raw()
        chunks.append(await anext(stream))
        running.relay.request_stop()
        await asyncio.sleep(0.3)
        assert not running.task.done()
        release.set()
        chunks.extend([chunk async for chunk in stream])
    await running.stop()

    assert b"".join(chunks) == b"data: {}\n\ndata: [DONE]\n\n"


def test_main_reports_a_bad_config_by_key_only(
    socket_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "sk-test-NOTREALabcdefghijklmnopqrstuvwxyz0123"
    path = socket_dir / "relay.yaml"
    path.write_text(f"upstream:\n  base_url: http://{secret}.example.com\n  auth: bearer\n")

    from zof_neutral.model_relay.__main__ import main

    with caplog.at_level(logging.ERROR):
        code = main(["--config", str(path)])

    assert code == 2
    assert "upstream.base_url" in caplog.text
    assert secret not in caplog.text


def test_cli_command_calls_the_same_entry(
    socket_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.cli import cli

    seen: list[Path] = []

    def fake_entry(path: Path) -> int:
        seen.append(path)
        return 0

    monkeypatch.setattr(server, "run_relay_from_path", fake_entry)
    path = socket_dir / "relay.yaml"
    path.write_text("{}")

    result = CliRunner().invoke(cli, ["model-relay", "--config", str(path)])

    assert result.exit_code == 0, result.output
    assert seen == [path]


async def test_clock_is_injected_for_expiry(relay_factory: RelayFactory) -> None:
    clock = Clock()
    running = await relay_factory(clock=clock)
    token = await running.register()
    clock.now += 7201

    response = await running.data.get("/v1/models", headers={"Authorization": f"Bearer {token}"})

    assert response.json()["error"]["code"] == "relay_token_expired"
