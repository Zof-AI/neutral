"""The server's own Claude credential reaches Anthropic through each box's proxy, never the box."""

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
from tests.onboarding.sandboxes.test_docker_relay_proxy import (
    _call,
    _relay_config,
    relay,  # noqa: F401 - the stub relay fixture, used by name
)
from zof_neutral.inner.claude_oauth import CLAUDE_OAUTH_BETA
from zof_neutral.onboarding.sandboxes import credential_proxy_sessions as sessions
from zof_neutral.onboarding.sandboxes import docker as docker_sbx
from zof_neutral.onboarding.sandboxes.credential_proxy_sessions import (
    OWN_CLAUDE_PROVIDER,
    PROXIES,
    ProxyPlacement,
)

API_KEY = "sk-ant-api03-SERVER-fake-claude-key-000111222333"
OAUTH_TOKEN = "sk-ant-oat01-SERVER-fake-subscription-token-000111222333"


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
    PROXIES._claude_missing.clear()


class _FakeAnthropic(BaseHTTPRequestHandler):
    seen: list[dict[str, str | None]] = []

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        _FakeAnthropic.seen.append(
            {
                name: self.headers.get(name)
                for name in ("x-api-key", "authorization", "anthropic-beta", "x-app")
            }
        )
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = _answer
    do_GET = _answer

    def log_message(self, format: str, *args: object) -> None:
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


def _box_with(engine: FakeEngine, credential: str, **kwargs: object) -> str:
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")

    async def claude_key() -> str | None:
        return credential

    _start(launcher, sandbox_id, claude_key=claude_key, **kwargs)
    return sandbox_id


def _box(engine: FakeEngine, credential: str) -> str:
    return _box_with(engine, credential)


def _post(port: int, sandbox_id: str, headers: dict[str, str] | None = None) -> httpx.Response:
    token = PROXIES._proxies[sandbox_id].session_token
    return httpx.post(
        f"http://127.0.0.1:{port}/claude-own/v1/messages",
        headers={"x-api-key": token, **(headers or {})},
        json={"model": "m", "messages": []},
        timeout=5,
    )


def test_an_api_key_goes_in_x_api_key(anthropic: str) -> None:
    engine = FakeEngine()
    sandbox_id = _box(engine, API_KEY)
    reply = _post(_relay_port(engine, sandbox_id), sandbox_id)
    assert reply.status_code == 200
    (sent,) = _FakeAnthropic.seen
    assert sent["x-api-key"] == API_KEY
    assert sent["authorization"] is None
    assert sent["anthropic-beta"] is None


def test_a_subscription_token_goes_as_a_bearer_with_the_oauth_beta(
    anthropic: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    engine = FakeEngine()
    sandbox_id = _box(engine, OAUTH_TOKEN)
    box = _box_text(engine)
    assert OAUTH_TOKEN not in box
    assert OWN_CLAUDE_PROVIDER in box
    reply = _post(
        _relay_port(engine, sandbox_id),
        sandbox_id,
        {"anthropic-beta": "interleaved-thinking-2025-05-14", "x-app": "cli"},
    )
    assert reply.status_code == 200
    assert OAUTH_TOKEN not in reply.text
    (sent,) = _FakeAnthropic.seen
    assert sent["authorization"] == f"Bearer {OAUTH_TOKEN}"
    assert sent["x-api-key"] is None
    # The box's own betas stay; the OAuth one is added once.
    assert sent["anthropic-beta"] == f"interleaved-thinking-2025-05-14,{CLAUDE_OAUTH_BETA}"
    assert sent["x-app"] == "cli"
    assert OAUTH_TOKEN not in caplog.text


def test_a_box_that_already_sends_the_oauth_beta_does_not_get_it_twice(anthropic: str) -> None:
    engine = FakeEngine()
    sandbox_id = _box(engine, OAUTH_TOKEN)
    _post(_relay_port(engine, sandbox_id), sandbox_id, {"anthropic-beta": CLAUDE_OAUTH_BETA})
    (sent,) = _FakeAnthropic.seen
    assert sent["anthropic-beta"] == CLAUDE_OAUTH_BETA
    assert sent["x-app"] == "cli"


@pytest.mark.parametrize("path", ["v1/files", "api/oauth/token", "api/oauth/usage"])
def test_a_subscription_token_opens_only_model_calls(anthropic: str, path: str) -> None:
    engine = FakeEngine()
    sandbox_id = _box(engine, OAUTH_TOKEN)
    port = _relay_port(engine, sandbox_id)
    token = PROXIES._proxies[sandbox_id].session_token
    reply = httpx.post(
        f"http://127.0.0.1:{port}/claude-own/{path}", headers={"x-api-key": token}, timeout=5
    )
    assert reply.status_code == 403
    assert _FakeAnthropic.seen == []


def test_the_box_env_never_holds_either_credential(anthropic: str) -> None:
    for credential in (API_KEY, OAUTH_TOKEN):
        engine = FakeEngine()
        _box(engine, credential)
        spec = json.dumps(engine.containers[next(iter(engine.containers))]["Spec"])
        assert credential not in spec


def _plain_box(engine: FakeEngine, **kwargs: object) -> str:
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, **kwargs)
    return sandbox_id


@pytest.mark.parametrize("harness", ["claude-native", "claude-sdk", "claude"])
def test_with_no_claude_credential_claude_code_is_refused_with_a_clear_message(
    harness: str,
) -> None:
    from zof_neutral.errors import ErrorCode, ZofNeutralError

    engine = FakeEngine()
    _plain_box(engine)
    with pytest.raises(ZofNeutralError) as caught:
        sessions.require_box_claude("host_1", harness, None)
    assert caught.value.code == ErrorCode.HARNESS_NOT_CONFIGURED
    # Where the key is really added, and nothing only an operator would understand.
    assert "Settings > Integrations > Accounts" in str(caught.value)
    assert "sandbox.claude" not in str(caught.value)
    # Other harnesses are unaffected.
    sessions.require_box_claude("host_1", "codex-native", None)


def test_a_box_with_a_claude_credential_or_its_own_claude_setup_is_not_refused() -> None:
    engine = FakeEngine()
    _box(engine, API_KEY)
    sessions.require_box_claude("host_1", "claude-native", None)
    gateway = {
        "providers": {
            "gw": {
                "kind": "gateway",
                "anthropic": {"base_url": "https://gw.example", "auth_command": "gw-token"},
            },
        },
    }
    other = FakeEngine()
    launcher = _launcher(other)
    sandbox_id = launcher.provision("s")
    launcher.start_host(
        sandbox_id,
        token="t",
        host_id="host_2",
        host_name="managed-2",
        server_url="http://zof-neutral:8000",
        host_config=gateway,
    )
    sessions.require_box_claude("host_2", "claude-native", None)


def test_a_session_whose_saved_config_binds_claude_is_not_refused() -> None:
    engine = FakeEngine()
    _plain_box(engine)
    saved: dict[str, object] = {
        "providers": {
            "gw": {
                "kind": "gateway",
                "anthropic": {"base_url": "https://gw.example", "auth_command": "gw-token"},
            }
        },
        "inference": {"harnesses": {"claude-native": {"provider": "gw"}}},
    }
    sessions.require_box_claude("host_1", "claude-native", saved)


def test_an_unknown_host_is_never_refused() -> None:
    # A connected computer, or a box from before a restart: its own setup decides.
    sessions.require_box_claude("someone-elses-laptop", "claude-native", None)


def test_the_note_ends_with_the_box() -> None:
    engine = FakeEngine()
    sandbox_id = _plain_box(engine)
    PROXIES.stop(sandbox_id)
    sessions.require_box_claude("host_1", "claude-native", None)


@pytest.mark.usefixtures("relay")
def test_with_the_relay_on_claude_uses_the_server_credential_and_codex_the_relay(
    anthropic: str,
) -> None:
    engine = FakeEngine()
    sandbox_id = _box_with(engine, OAUTH_TOKEN, host_config=_relay_config())
    port = _relay_port(engine, sandbox_id)
    token = PROXIES._proxies[sandbox_id].session_token
    assert _call(port, token).json()["ok"] is True
    assert _post(port, sandbox_id).status_code == 200
    (sent,) = _FakeAnthropic.seen
    assert sent["authorization"] == f"Bearer {OAUTH_TOKEN}"
    box = _box_text(engine)
    assert OAUTH_TOKEN not in box and OWN_CLAUDE_PROVIDER in box
    sessions.require_box_claude("host_1", "claude-native", None)


@pytest.mark.parametrize(
    "name",
    [
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
        "ZOF_NEUTRAL_CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
    ],
)
def test_a_box_env_that_signs_claude_in_counts_as_its_own_setup(name: str) -> None:
    assert sessions.box_has_claude_setup(None, [name], credential=False)


def test_unrelated_box_env_does_not_count_as_a_claude_setup() -> None:
    assert not sessions.box_has_claude_setup(None, ["LANG", "CLAUDE_CONFIG_DIR"], credential=False)
