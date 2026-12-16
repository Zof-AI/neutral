"""The in-session picker and launches keep to the harness binding's models."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tests.runner.conftest import _build_app_for_spec, _runner_client
from tests.runner.native_helpers import _harness_spec
from zof_neutral.harnesses.codex_native import app_server as codex_app_server
from zof_neutral.harnesses.codex_native import bridge as codex_bridge
from zof_neutral.models.inference_config import ModelNotAllowedError
from zof_neutral.runner import model_relay_session

RELAY_PROVIDERS = {
    "example": {"kind": "gateway", "relay": True, "openai": {"models": {"default": "gpt-main"}}}
}
URL_PROVIDERS = {
    "example": {
        "kind": "gateway",
        "openai": {
            "base_url": "https://models.example.com/v1",
            "api_key_ref": "env:EXAMPLE_MODEL_KEY",
            "models": {"default": "gpt-main"},
        },
    }
}
RELAY = {
    "control_socket": "/tmp/zr-unused/control.sock",
    "data_socket": "/tmp/zr-unused/data.sock",
}
CONV = "d2f0a2d856bc03c1674d3d634b4f250c"


@pytest.fixture
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "config-home"
    home.mkdir()
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG_HOME", str(home))
    monkeypatch.delenv("ZOF_NEUTRAL_INFERENCE_CONFIG", raising=False)
    monkeypatch.setenv("EXAMPLE_MODEL_KEY", "placeholder-not-a-credential")
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8123")
    return home


@pytest.fixture(autouse=True)
async def reset_relay_state():
    yield
    await model_relay_session.stop_model_relay()


def _write(home: Path, *, relay: bool, binding: dict[str, object], providers) -> None:
    config: dict[str, object] = {
        "providers": providers,
        "inference": {"harnesses": {"codex-native": {"provider": "example", **binding}}},
    }
    if relay:
        config["model_relay"] = RELAY
    (home / "config.yaml").write_text(yaml.safe_dump(config))


@pytest.fixture
def no_codex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The session listing must never reach Codex's own catalog for a bound harness."""

    def _refuse(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the in-session picker reached Codex's catalog")

    monkeypatch.setattr(codex_bridge, "_BRIDGE_ROOT", tmp_path / "codex-bridge")
    monkeypatch.setattr(codex_app_server, "client_for_transport", _refuse)


async def _session_models(path: str) -> tuple[int, dict[str, object]]:
    app, _ = await _build_app_for_spec(_harness_spec("codex-native"))
    async with _runner_client(app) as client:
        created = await client.post("/v1/sessions", json={"session_id": CONV, "agent_id": "ag_1"})
        assert created.status_code == 201, created.text
        response = await client.get(f"/v1/sessions/{CONV}/{path}")
    return response.status_code, response.json()


def _ids(body: dict[str, object]) -> list[tuple[object, object]]:
    rows = body["models"]
    assert isinstance(rows, list)
    return [(row["id"], row["isDefault"]) for row in rows]


@pytest.mark.parametrize("path", ["model-options", "codex-model-options"])
async def test_session_picker_lists_the_relay_binding(
    config_home: Path, no_codex: None, path: str
) -> None:
    binding = {"default_model": "zof-fast", "model_allowlist": ["gpt-main", "zof-fast"]}
    _write(config_home, relay=True, binding=binding, providers=RELAY_PROVIDERS)

    status, body = await _session_models(path)

    assert status == 200
    assert _ids(body) == [("zof-fast", True), ("gpt-main", False)]


async def test_session_picker_refusal_is_retryable_with_the_fix(
    config_home: Path, no_codex: None
) -> None:
    _write(config_home, relay=True, binding={}, providers=URL_PROVIDERS)

    status, body = await _session_models("model-options")

    assert status == 503
    assert body["error"] == "codex_native_model_options_failed"
    assert "model_relay block" in str(body["detail"])


async def test_session_picker_keeps_to_the_binding_without_the_relay(
    config_home: Path, no_codex: None
) -> None:
    _write(
        config_home, relay=False, binding={"default_model": "gpt-main"}, providers=URL_PROVIDERS
    )

    status, body = await _session_models("model-options")

    assert status == 200
    assert _ids(body) == [("gpt-main", True)]


def test_relay_launch_refuses_a_model_outside_a_default_only_binding(config_home: Path) -> None:
    _write(
        config_home, relay=True, binding={"default_model": "gpt-main"}, providers=RELAY_PROVIDERS
    )

    assert model_relay_session.relay_model("codex-native", None) == "gpt-main"
    assert model_relay_session.relay_model("codex-native", "gpt-main") == "gpt-main"
    with pytest.raises(ModelNotAllowedError) as refused:
        model_relay_session.relay_model("codex-native", "gpt-6-astra")
    assert refused.value.allowed_models == ("gpt-main",)


def test_codex_launch_refuses_a_model_outside_its_binding_before_any_call(
    config_home: Path,
) -> None:
    _write(
        config_home, relay=False, binding={"default_model": "gpt-main"}, providers=URL_PROVIDERS
    )

    assert codex_app_server.resolve_native_codex_launch(model=None).model == "gpt-main"
    with pytest.raises(ModelNotAllowedError) as refused:
        codex_app_server.resolve_native_codex_launch(model="gpt-6-astra")
    assert refused.value.allowed_models == ("gpt-main",)
