"""Model keys in a docker sandbox's config stay in the server; the box gets a proxy route."""

from __future__ import annotations

import base64
import json
import re
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import httpx
import pytest

from tests.onboarding.sandboxes.test_docker import FakeEngine, _launcher, _start
from zof_neutral.onboarding.sandboxes import docker as docker_sbx
from zof_neutral.onboarding.sandboxes.credential_proxy_sessions import PROXIES, ProxyPlacement
from zof_neutral.onboarding.sandboxes.docker import DockerSandboxError

REAL_MODEL_KEY = "sk-REAL-fake-model-key-7b-000111"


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


class _FakeModels(BaseHTTPRequestHandler):
    """An OpenAI-compatible upstream that answers only to the real key."""

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        ok = self.headers.get("Authorization") == f"Bearer {REAL_MODEL_KEY}"
        body = json.dumps({"ok": ok, "path": self.path}).encode()
        self.send_response(200 if ok else 401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def models() -> Iterator[str]:
    server = HTTPServer(("127.0.0.1", 0), _FakeModels)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/v1"
    server.shutdown()


def _config(family: dict[str, Any], family_name: str = "openai") -> dict[str, object]:
    return {"providers": {"company-key": {"kind": "key", family_name: family}}}


def _relay_port(engine: FakeEngine, sandbox_id: str) -> int:
    gateway_cmd = engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    return int(gateway_cmd.split(" --extra-relay ", 1)[1].split("=", 1)[0])


@pytest.mark.parametrize(
    "credential",
    [{"api_key": "$ZOF_TEST_MODEL_KEY"}, {"api_key": REAL_MODEL_KEY}],
    ids=["env-reference", "literal"],
)
def test_a_keyed_model_goes_through_the_proxy_and_its_key_never_reaches_the_box(
    monkeypatch: pytest.MonkeyPatch, models: str, credential: dict[str, str]
) -> None:
    monkeypatch.setenv("ZOF_TEST_MODEL_KEY", REAL_MODEL_KEY)
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    _start(launcher, sandbox_id, host_config=_config({"base_url": models, **credential}))
    everything = _box_text(engine)
    assert REAL_MODEL_KEY not in everything
    port = _relay_port(engine, sandbox_id)
    assert f"http://zof-neutral:{port}/model-1" in everything
    # The box holds the session token, which is what its harness sends to the proxy.
    (proxy_token,) = _session_tokens()
    assert proxy_token in everything
    reply = httpx.post(
        f"http://127.0.0.1:{port}/model-1/chat/completions",
        headers={"authorization": f"Bearer {proxy_token}"},
        json={"model": "m"},
        timeout=5,
    )
    assert reply.status_code == 200
    assert reply.json() == {"ok": True, "path": "/v1/chat/completions"}


def _box_text(engine: FakeEngine) -> str:
    """Every container spec, plus each base64 payload in it decoded (the config travels so)."""
    text = json.dumps([spec["Spec"] for spec in engine.containers.values()])
    decoded = []
    for blob in re.findall(r"[A-Za-z0-9+/]{40,}={0,2}", text):
        try:
            decoded.append(base64.b64decode(blob, validate=True).decode())
        except (ValueError, UnicodeDecodeError):
            continue
    return "\n".join([text, *decoded])


def _session_tokens() -> list[str]:
    return [PROXIES._proxies[sandbox_id].session_token for sandbox_id in PROXIES.sandbox_ids()]


def test_a_keyed_family_the_proxy_cannot_carry_refuses_the_launch() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    config = _config({"base_url": "https://models.example", "api_key": REAL_MODEL_KEY}, "gemini")
    with pytest.raises(DockerSandboxError) as caught:
        _start(launcher, sandbox_id, host_config=config)
    assert caught.value.reason == "credential_proxy_unavailable"
    assert REAL_MODEL_KEY not in str(caught.value)
    assert sandbox_id not in engine.containers
    assert PROXIES.sandbox_ids() == []


def test_an_unset_key_variable_refuses_the_launch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZOF_TEST_UNSET_MODEL_KEY", raising=False)
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    unset = "$ZOF_TEST_UNSET_MODEL_KEY"
    config = _config({"base_url": "https://models.example/v1", "api_key": unset})
    with pytest.raises(DockerSandboxError) as caught:
        _start(launcher, sandbox_id, host_config=config)
    assert caught.value.reason == "credential_proxy_unavailable"
    assert sandbox_id not in engine.containers


def test_a_plain_http_remote_model_url_refuses_the_launch() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    config = _config({"base_url": "http://models.example/v1", "api_key": REAL_MODEL_KEY})
    with pytest.raises(DockerSandboxError):
        _start(launcher, sandbox_id, host_config=config)
    assert sandbox_id not in engine.containers


def test_families_without_a_key_in_config_are_left_alone() -> None:
    engine = FakeEngine()
    launcher = _launcher(engine)
    sandbox_id = launcher.provision("s")
    config = _config({"base_url": "https://models.example/v1", "auth_command": "print-token"})
    _start(launcher, sandbox_id, host_config=config)
    assert " --extra-relay " not in engine.containers[f"{sandbox_id}-gw"]["Spec"]["Cmd"][-1]
    assert "https://models.example/v1" in _box_text(engine)
    assert PROXIES.sandbox_ids() == []
