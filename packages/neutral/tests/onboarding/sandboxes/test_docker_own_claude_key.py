"""A person's own Claude key reaches Anthropic through their box's proxy and never the box."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from tests.onboarding.sandboxes.test_docker import FakeEngine, _launcher, _start
from tests.onboarding.sandboxes.test_docker_model_proxy import _box_text, _relay_port
from zof_neutral.inner.local_credential_proxy import Upstream
from zof_neutral.models.inference_config import resolve_bound_provider
from zof_neutral.onboarding.sandboxes import credential_proxy_sessions as sessions
from zof_neutral.onboarding.sandboxes import docker as docker_sbx
from zof_neutral.onboarding.sandboxes.credential_proxy_sessions import (
    OWN_CLAUDE_PROVIDER,
    PROXIES,
    ModelRoute,
    ProxyPlacement,
    box_runtime_config,
    proxied_host_config,
)

OWNER_KEY = "sk-ant-api03-OWNER-fake-claude-key-000111222333"
SERVER_KEY = "sk-SERVER-fake-openai-key-000999888777"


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


class _FakeAnthropic(BaseHTTPRequestHandler):
    """Answers only to the owner's key, and records what each request carried."""

    seen: list[dict[str, str | None]] = []

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        _FakeAnthropic.seen.append(
            {
                "path": self.path,
                "x-api-key": self.headers.get("x-api-key"),
                "authorization": self.headers.get("authorization"),
            }
        )
        ok = self.headers.get("x-api-key") == OWNER_KEY
        body = json.dumps({"ok": ok, "path": self.path}).encode()
        self.send_response(200 if ok else 401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = _answer
    do_GET = _answer

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def anthropic(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    _FakeAnthropic.seen = []
    server = HTTPServer(("127.0.0.1", 0), _FakeAnthropic)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(sessions, "OWN_CLAUDE_BASE_URL", base)
    yield base
    server.shutdown()


def _token(sandbox_id: str) -> str:
    return PROXIES._proxies[sandbox_id].session_token


def _owner_box(engine: FakeEngine, key: list[str | None], **kwargs: object) -> str:
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")

    async def claude_key() -> str | None:
        return key[0]

    _start(launcher, sandbox_id, claude_key=claude_key, **kwargs)
    return sandbox_id


def test_the_owner_key_goes_upstream_and_never_into_the_box(
    anthropic: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    engine = FakeEngine()
    sandbox_id = _owner_box(engine, [OWNER_KEY])

    box = _box_text(engine)
    assert OWNER_KEY not in box
    port = _relay_port(engine, sandbox_id)
    route = f"http://zof-neutral:{port}/claude-own"
    assert route in box
    # The box's Claude Code is bound to the proxy route, holding only the session token.
    assert OWN_CLAUDE_PROVIDER in box and _token(sandbox_id) in box

    reply = httpx.post(
        f"http://127.0.0.1:{port}/claude-own/v1/messages",
        headers={"x-api-key": _token(sandbox_id)},
        json={"model": "m", "messages": []},
        timeout=5,
    )
    assert reply.status_code == 200
    assert reply.json() == {"ok": True, "path": "/v1/messages"}
    (sent,) = _FakeAnthropic.seen
    # The proxy swapped the box's token for the owner's key; the token never left the server.
    assert sent["x-api-key"] == OWNER_KEY
    assert sent["authorization"] is None
    assert OWNER_KEY not in caplog.text


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "v1/files"),
        ("GET", "v1/organizations/usage"),
        ("GET", "v1/messages"),
        ("POST", "v1/models"),
        ("POST", "api/oauth/token"),
    ],
)
def test_the_owner_key_opens_only_model_calls(anthropic: str, method: str, path: str) -> None:
    engine = FakeEngine()
    sandbox_id = _owner_box(engine, [OWNER_KEY])
    port = _relay_port(engine, sandbox_id)
    reply = httpx.request(
        method,
        f"http://127.0.0.1:{port}/claude-own/{path}",
        headers={"x-api-key": _token(sandbox_id)},
        timeout=5,
    )
    assert reply.status_code == 403
    assert _FakeAnthropic.seen == []


def test_a_removed_key_or_the_switch_turned_off_stops_the_running_box(anthropic: str) -> None:
    engine = FakeEngine()
    key: list[str | None] = [OWNER_KEY]
    sandbox_id = _owner_box(engine, key)
    port = _relay_port(engine, sandbox_id)
    key[0] = None  # the owner removed it, or an admin turned the feature off
    reply = httpx.post(
        f"http://127.0.0.1:{port}/claude-own/v1/messages",
        headers={"x-api-key": _token(sandbox_id)},
        json={},
        timeout=5,
    )
    assert reply.status_code == 503
    assert reply.json() == {"error": {"code": "credential_unavailable"}}
    assert _FakeAnthropic.seen == []


def test_another_persons_box_cannot_use_the_owner_key(anthropic: str) -> None:
    engine = FakeEngine()
    owner_box = _owner_box(engine, [OWNER_KEY])
    owner_port = _relay_port(engine, owner_box)
    other_launcher = _launcher(engine)
    other_box = other_launcher.provision("s")
    config = {
        "providers": {
            "company": {
                "kind": "key",
                "openai": {"base_url": "https://models.example/v1", "api_key": SERVER_KEY},
            }
        }
    }
    # Same room, different person: their box starts with no claude_key of its own.
    other_launcher.start_host(
        other_box,
        token="other-launch-token",
        host_id="host_2",
        host_name="managed-2",
        server_url="http://zof-neutral:8000",
        host_config=config,
    )
    other_port = _relay_port(engine, other_box)
    other_text = json.dumps(engine.containers[other_box]["Spec"])
    assert OWNER_KEY not in other_text and "claude-own" not in other_text
    # Their own proxy has no such route.
    on_their_proxy = httpx.post(
        f"http://127.0.0.1:{other_port}/claude-own/v1/messages",
        headers={"x-api-key": _token(other_box)},
        json={},
        timeout=5,
    )
    assert on_their_proxy.status_code == 404
    # And their token does not open the owner's proxy.
    on_owner_proxy = httpx.post(
        f"http://127.0.0.1:{owner_port}/claude-own/v1/messages",
        headers={"x-api-key": _token(other_box)},
        json={},
        timeout=5,
    )
    assert on_owner_proxy.status_code == 401
    assert _FakeAnthropic.seen == []
    assert box_runtime_config("host_2", config) is not None
    assert OWN_CLAUDE_PROVIDER not in json.dumps(box_runtime_config("host_2", config))


def test_without_a_key_the_box_keeps_the_server_setup() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id)
    assert OWN_CLAUDE_PROVIDER not in _box_text(engine)
    assert PROXIES.sandbox_ids() == []


def test_the_saved_session_config_sent_to_the_box_binds_claude_to_its_own_route(
    anthropic: str,
) -> None:
    engine = FakeEngine()
    sandbox_id = _owner_box(engine, [OWNER_KEY])
    port = _relay_port(engine, sandbox_id)
    saved = {
        "providers": {"azure": {"kind": "gateway", "relay": True, "openai": {"models": {}}}},
        "inference": {
            "harnesses": {
                "claude": {"provider": "azure"},
                "codex-native": {"provider": "azure", "model_allowlist": ["m"]},
            }
        },
    }
    # The saved relay provider has no route in this box, so leave it out of this check.
    sent = box_runtime_config("host_1", {"inference": {"harnesses": {}}, "providers": {}})
    assert sent is not None
    family = sent["providers"][OWN_CLAUDE_PROVIDER]["anthropic"]  # type: ignore[index]
    assert family == {
        "base_url": f"http://zof-neutral:{port}/claude-own",
        "api_key": _token(sandbox_id),
    }
    bound = proxied_host_config(saved, "http://p", "t" * 32, [_own_route()])
    harnesses = bound["inference"]["harnesses"]  # type: ignore[index]
    assert harnesses["claude-native"] == {"provider": OWN_CLAUDE_PROVIDER}
    assert harnesses["claude-sdk"] == {"provider": OWN_CLAUDE_PROVIDER}
    # The old "claude" spelling is replaced, not left as a duplicate binding.
    assert "claude" not in harnesses
    assert harnesses["codex-native"] == saved["inference"]["harnesses"]["codex-native"]  # type: ignore[index]
    assert OWNER_KEY not in json.dumps(sent) + json.dumps(bound)
    # The box's runner reads it as a valid binding to the proxy route.
    for harness in ("claude-native", "claude-sdk"):
        provider = resolve_bound_provider(sent, harness)
        assert provider is not None and provider.name == OWN_CLAUDE_PROVIDER
        family = provider.family("anthropic")
        assert family is not None and family.base_url.endswith("/claude-own")


def test_relay_harnesses_keep_the_relay_while_claude_uses_the_owner_key() -> None:
    relay = ModelRoute(
        "azure",
        "openai",
        Upstream(name="model-1", base_url="https://relay.example", auth="bearer", secret=str),
        relay=True,
    )
    config = {
        "providers": {"azure": {"kind": "gateway", "relay": True, "openai": {"models": {}}}},
        "inference": {"harnesses": {"codex-native": {"provider": "azure"}}},
    }
    sent = proxied_host_config(config, "http://p:1", "t" * 32, [relay, _own_route()])
    providers = sent["providers"]  # type: ignore[index]
    assert providers["azure"]["openai"]["base_url"] == "http://p:1/model-1"
    assert "relay" not in providers["azure"]
    assert providers[OWN_CLAUDE_PROVIDER]["anthropic"]["base_url"] == "http://p:1/claude-own"
    harnesses = sent["inference"]["harnesses"]  # type: ignore[index]
    assert harnesses["codex-native"] == {"provider": "azure"}
    assert harnesses["claude-native"] == {"provider": OWN_CLAUDE_PROVIDER}


def _own_route() -> ModelRoute:
    async def claude_key() -> str | None:
        return OWNER_KEY

    return sessions.own_claude_route(claude_key)
