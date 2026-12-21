"""Relay providers in a docker sandbox reach this server's model relay through the box's proxy."""

from __future__ import annotations

import asyncio
import json
import secrets
import shutil
import socketserver
import tempfile
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx
import pytest

from tests.onboarding.sandboxes.test_docker import FakeEngine, _launcher, _start
from tests.onboarding.sandboxes.test_docker_model_proxy import (
    _box_text,
    _relay_port,
    _session_tokens,
)
from zof_neutral.onboarding import provider_config
from zof_neutral.onboarding.provider_config import ModelRelaySettings
from zof_neutral.onboarding.sandboxes import docker as docker_sbx
from zof_neutral.onboarding.sandboxes.credential_proxy_sessions import (
    PROXIES,
    ProxyPlacement,
    box_runtime_config,
)
from zof_neutral.onboarding.sandboxes.docker import DockerSandboxError
from zof_neutral.onboarding.sandboxes.relay_tokens import RelayTokens, RelayTokensClosedError


@pytest.fixture(autouse=True)
def _loopback_proxies(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    docker_sbx.reset_sweep_state_for_tests()
    monkeypatch.setattr(
        docker_sbx,
        "proxy_placement",
        lambda **_kwargs: ProxyPlacement("127.0.0.1", "server-container"),
    )
    yield
    for sandbox_id in PROXIES.sandbox_ids():
        PROXIES.stop(sandbox_id)


@dataclass
class StubRelay:
    """The relay's control and data sockets, speaking its wire protocol, with no upstream."""

    directory: Path
    ready: bool = True
    tokens: dict[str, str] = field(default_factory=dict)
    registrations: list[dict[str, Any]] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)
    forwarded: list[str] = field(default_factory=list)

    @property
    def settings(self) -> ModelRelaySettings:
        return ModelRelaySettings(
            control_socket=self.directory / "control.sock",
            data_socket=self.directory / "data.sock",
        )

    def forget_tokens(self) -> None:
        """What a relay restart does."""
        self.tokens.clear()


class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _handler(relay: StubRelay, plane: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def address_string(self) -> str:
            return "relay-client"

        def log_message(self, *_args: object) -> None:
            pass

        def _send(self, status: int, payload: object) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(length) or b"{}")

        def _session(self) -> str | None:
            token = (self.headers.get("Authorization") or "").removeprefix("Bearer ")
            return relay.tokens.get(token)

        def do_GET(self) -> None:
            if plane == "control" and self.path == "/health":
                self._send(200, {"ok": relay.ready, "credential": "ready"})
            elif plane == "data" and self.path == "/v1/models":
                live = self._session() is not None
                self._send(200 if live else 401, {"data": []} if live else {"error": {}})
            else:
                self._send(404, {})

        def do_POST(self) -> None:
            body = self._body()
            if plane == "control" and self.path == "/sessions":
                relay.registrations.append(body)
                for token, session in list(relay.tokens.items()):
                    if session == body["session_id"]:
                        del relay.tokens[token]
                token = "zrt_" + secrets.token_urlsafe(32)[:43].ljust(43, "A")
                relay.tokens[token] = body["session_id"]
                self._send(
                    200,
                    {
                        "token": token,
                        "models": body["models"],
                        "expires_at": int(time.time()) + 60,
                    },
                )
            elif plane == "data":
                session = self._session()
                relay.forwarded.append(self.path)
                self._send(200 if session else 401, {"ok": session is not None, "path": self.path})
            else:
                self._send(404, {})

        def do_DELETE(self) -> None:
            if plane == "control" and self.path.startswith("/sessions/"):
                relay.revoked.append(unquote(self.path.removeprefix("/sessions/")))
                self._send(200, {})
            else:
                self._send(404, {})

    return Handler


@pytest.fixture
def relay(monkeypatch: pytest.MonkeyPatch) -> Iterator[StubRelay]:
    # macOS caps unix socket paths near 104 bytes, so pytest's tmp_path is too long.
    directory = Path(tempfile.mkdtemp(prefix="zr", dir="/tmp"))
    stub = StubRelay(directory)
    servers = [
        _UnixHTTPServer(str(directory / f"{plane}.sock"), _handler(stub, plane))
        for plane in ("control", "data")
    ]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(provider_config, "load_model_relay_settings", lambda: stub.settings)
    yield stub
    for server in servers:
        server.shutdown()
        server.server_close()
    shutil.rmtree(directory, ignore_errors=True)


def _relay_config() -> dict[str, object]:
    return {
        "providers": {
            "relay": {
                "kind": "gateway",
                "relay": True,
                "openai": {"models": {"default": "example-large"}},
            }
        },
        "inference": {
            "harnesses": {
                "codex-native": {
                    "provider": "relay",
                    "model_allowlist": ["example-large", "example-small"],
                }
            }
        },
    }


def _call(port: int, token: str, path: str = "responses") -> httpx.Response:
    return httpx.post(
        f"http://127.0.0.1:{port}/model-1/{path}",
        headers={"authorization": f"Bearer {token}"},
        json={"model": "example-large"},
        timeout=10,
    )


def test_a_relay_provider_reaches_the_relay_through_the_proxy_and_the_box_sees_a_plain_endpoint(
    relay: StubRelay,
) -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, host_config=_relay_config())
    port = _relay_port(engine, sandbox_id)
    (proxy_token,) = _session_tokens()
    everything = _box_text(engine)
    assert f"http://zof-neutral:{port}/model-1" in everything
    assert str(relay.directory) not in everything
    assert '"relay": true' not in everything and "relay: true" not in everything

    reply = _call(port, proxy_token)

    assert reply.status_code == 200
    assert reply.json() == {"ok": True, "path": "/v1/responses"}
    (registration,) = relay.registrations
    assert registration == {
        "session_id": f"sandbox:{sandbox_id}:relay",
        "harness": "sandbox",
        "models": ["example-large", "example-small"],
    }
    # The relay token never reaches the box.
    for token in relay.tokens:
        assert token not in everything


def test_the_session_inference_config_for_a_relay_provider_points_at_the_proxy(
    relay: StubRelay,
) -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    runtime = _relay_config()
    _start(launcher, sandbox_id, host_config=runtime)
    port = _relay_port(engine, sandbox_id)
    (proxy_token,) = _session_tokens()

    sent = box_runtime_config("host_1", runtime)

    assert sent is not None
    provider = sent["providers"]["relay"]  # type: ignore[index]
    assert "relay" not in provider
    assert provider["openai"] == {
        "models": {"default": "example-large"},
        "base_url": f"http://zof-neutral:{port}/model-1",
        "api_key": proxy_token,
    }
    assert sent["inference"] == runtime["inference"]


def test_a_relay_the_relay_forgot_is_registered_again(relay: StubRelay) -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, host_config=_relay_config())
    port = _relay_port(engine, sandbox_id)
    (proxy_token,) = _session_tokens()
    assert _call(port, proxy_token).status_code == 200
    assert _call(port, proxy_token).status_code == 200
    assert len(relay.registrations) == 1
    relay.forget_tokens()
    assert _call(port, proxy_token).status_code == 200
    assert len(relay.registrations) == 2


def test_terminate_revokes_the_sandbox_relay_session(relay: StubRelay) -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, host_config=_relay_config())
    port = _relay_port(engine, sandbox_id)
    (proxy_token,) = _session_tokens()
    assert _call(port, proxy_token).status_code == 200
    PROXIES.stop(sandbox_id)
    deadline = time.monotonic() + 5
    while not relay.revoked and time.monotonic() < deadline:
        time.sleep(0.05)
    assert relay.revoked == [f"sandbox:{sandbox_id}:relay"]


def test_a_relay_that_is_down_refuses_the_launch(relay: StubRelay) -> None:
    relay.ready = False
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    with pytest.raises(DockerSandboxError) as caught:
        _start(launcher, sandbox_id, host_config=_relay_config())
    assert caught.value.reason == "credential_proxy_unavailable"
    assert sandbox_id not in engine.containers
    assert PROXIES.sandbox_ids() == []


def test_a_relay_provider_on_a_server_without_a_relay_refuses_the_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(provider_config, "load_model_relay_settings", lambda: None)
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    with pytest.raises(DockerSandboxError) as caught:
        _start(launcher, sandbox_id, host_config=_relay_config())
    assert caught.value.reason == "credential_proxy_unavailable"
    assert "model_relay" in str(caught.value)
    assert sandbox_id not in engine.containers


def test_unreadable_relay_settings_refuse_the_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable() -> None:
        raise provider_config.ModelRelayConfigError("model_relay is malformed")

    monkeypatch.setattr(provider_config, "load_model_relay_settings", unreadable)
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    with pytest.raises(DockerSandboxError) as caught:
        _start(launcher, sandbox_id, host_config=_relay_config())
    assert caught.value.reason == "credential_proxy_unavailable"
    assert sandbox_id not in engine.containers


def test_a_revoked_relay_session_never_registers_again(relay: StubRelay) -> None:
    tokens = RelayTokens(relay.settings, "sandbox:s:relay", ("example-large",))
    assert asyncio.run(tokens()).startswith("zrt_")
    tokens.revoke()
    # A request still running after the proxy's stop timeout must not bring the session back.
    with pytest.raises(RelayTokensClosedError):
        asyncio.run(tokens())
    assert len(relay.registrations) == 1
