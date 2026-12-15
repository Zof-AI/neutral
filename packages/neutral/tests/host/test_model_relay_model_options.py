"""The launch picker answers from the relay binding while the model relay is on."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from tests.host.test_connect import _make_host_process
from zof_neutral.host import connect as host_connect
from zof_neutral.host.frames import HostModelOptionsFrame, HostModelOptionsResultFrame
from zof_neutral.runner import model_relay_session

pytestmark = pytest.mark.asyncio

PROVIDERS = {
    "example": {"kind": "gateway", "relay": True, "openai": {"models": {"default": "gpt-main"}}}
}
RELAY = {
    "control_socket": "/tmp/zr-unused/control.sock",
    "data_socket": "/tmp/zr-unused/data.sock",
}


def _binding(**extra: object) -> dict[str, object]:
    return {"provider": "example", **extra}


def _write(home: Path, *, relay: bool, bindings: dict[str, object], providers=None) -> None:
    config: dict[str, object] = {
        "providers": PROVIDERS if providers is None else providers,
        "inference": {"harnesses": bindings},
    }
    if relay:
        config["model_relay"] = RELAY
    (home / "config.yaml").write_text(yaml.safe_dump(config))


@pytest.fixture
def config_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "config-home"
    home.mkdir()
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG_HOME", str(home))
    monkeypatch.delenv("ZOF_NEUTRAL_INFERENCE_CONFIG", raising=False)
    monkeypatch.setenv("EXAMPLE_MODEL_KEY", "placeholder-not-a-credential")
    monkeypatch.setattr(host_connect, "_model_configuration_source_for_harness", lambda h: None)
    return home


@pytest.fixture(autouse=True)
async def reset_relay_state():
    yield
    await model_relay_session.stop_model_relay()


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every catalog probe the picker could start; none may run under the relay."""
    from zof_neutral.harnesses.codex_native import app_server
    from zof_neutral.harnesses.pi_native import credentials as pi_credentials

    calls: list[str] = []

    async def _codex(**_kwargs: object) -> list[dict[str, object]]:
        calls.append("codex")
        return [{"id": "gpt-6-astra", "model": "gpt-6-astra", "isDefault": True}]

    def _pi(*_args: object, **_kwargs: object) -> list[dict[str, object]]:
        calls.append("pi")
        return []

    monkeypatch.setattr(app_server, "codex_launch_catalog", _codex)
    monkeypatch.setattr(pi_credentials, "pi_native_model_options", _pi)
    return calls


async def _ask(harness: str) -> HostModelOptionsResultFrame:
    host = _make_host_process()
    return await host._handle_model_options(HostModelOptionsFrame(request_id="r", harness=harness))


def _rows(*ids: str) -> list[dict[str, object]]:
    return [
        {"id": m, "model": m, "displayName": m, "isDefault": i == 0} for i, m in enumerate(ids)
    ]


async def test_codex_answers_from_the_relay_binding_without_a_probe(
    config_home: Path, probes: list[str]
) -> None:
    bindings = {
        "codex-native": _binding(
            default_model="zof-fast", model_allowlist=["gpt-main", "zof-fast"]
        )
    }
    _write(config_home, relay=True, bindings=bindings)

    result = await _ask("codex-native")

    assert result == HostModelOptionsResultFrame(
        request_id="r",
        status="ok",
        models=_rows("zof-fast", "gpt-main"),
        routable_models=["zof-fast", "gpt-main"],
    )
    assert probes == []


async def test_codex_default_only_binding_lists_just_its_default(
    config_home: Path, probes: list[str]
) -> None:
    _write(config_home, relay=True, bindings={"codex-native": _binding(default_model="gpt-main")})

    result = await _ask("native-codex")

    assert (result.status, result.models) == ("ok", _rows("gpt-main"))
    assert probes == []


async def test_pi_answers_from_the_relay_binding_in_its_qualified_shape(
    config_home: Path, probes: list[str]
) -> None:
    bindings = {"pi-native": _binding(model_allowlist=["gpt-main", "zof-fast"])}
    _write(config_home, relay=True, bindings=bindings)

    result = await _ask("pi-native")

    assert result.status == "ok"
    assert result.models == [
        {
            "id": "zof-neutral-openai/gpt-main",
            "model": "zof-neutral-openai/gpt-main",
            "displayName": "gpt-main",
            "isDefault": True,
        },
        {
            "id": "zof-neutral-openai/zof-fast",
            "model": "zof-neutral-openai/zof-fast",
            "displayName": "zof-fast",
            "isDefault": False,
        },
    ]
    assert result.routable_models == ["zof-neutral-openai/gpt-main", "zof-neutral-openai/zof-fast"]
    assert probes == []


async def test_opencode_answers_from_the_relay_binding(
    config_home: Path, probes: list[str]
) -> None:
    _write(
        config_home, relay=True, bindings={"opencode-native": _binding(default_model="gpt-main")}
    )

    result = await _ask("opencode-native")

    assert result.status == "ok"
    assert result.models == [
        {
            "id": "zof-neutral/gpt-main",
            "model": "gpt-main",
            "providerID": "zof-neutral",
            "displayName": "zof-neutral/gpt-main",
            "name": "gpt-main",
            "isDefault": True,
        }
    ]
    assert probes == []


@pytest.mark.parametrize("harness", ["codex-native", "pi-native", "opencode-native"])
async def test_a_binding_a_launch_would_refuse_fails_with_the_fix(
    config_home: Path, probes: list[str], harness: str
) -> None:
    # A provider with its own URL could reach a model around the relay.
    providers = {
        "example": {
            "kind": "gateway",
            "openai": {
                "base_url": "https://models.example.com/v1",
                "api_key_ref": "env:EXAMPLE_MODEL_KEY",
            },
        }
    }
    _write(config_home, relay=True, bindings={harness: _binding()}, providers=providers)

    result = await _ask(harness)

    assert result.status == "failed"
    assert result.error is not None
    assert "model_relay block" in result.error
    assert "models.example.com" not in result.error
    assert probes == []


async def test_an_unreadable_config_fails_without_its_content(
    config_home: Path, probes: list[str]
) -> None:
    (config_home / "config.yaml").write_text("model_relay: [unclosed\nsecret-ish: value\n")

    result = await _ask("codex-native")

    assert result.status == "failed"
    assert result.error is not None
    assert "config.yaml" in result.error
    assert "secret-ish" not in result.error
    assert probes == []


@pytest.mark.parametrize("harness", ["claude-native", "devin-native", "pi"])
async def test_a_harness_the_relay_cannot_serve_fails_with_the_unsupported_sentence(
    config_home: Path, probes: list[str], harness: str
) -> None:
    _write(config_home, relay=True, bindings={"codex-native": _binding(default_model="gpt-main")})

    result = await _ask(harness)

    assert result.status == "failed"
    assert result.error == (
        "This harness can't run while Zof Neutral's model relay is on; use Codex, OpenCode "
        "or Pi on this host."
    )
    assert probes == []


async def test_a_codex_binding_restricts_the_picker_without_the_relay(
    config_home: Path, probes: list[str]
) -> None:
    # The probed catalog names models this deployment doesn't serve; the binding wins.
    providers = {
        "example": {
            "kind": "gateway",
            "openai": {
                "base_url": "https://models.example.com/v1",
                "api_key_ref": "env:EXAMPLE_MODEL_KEY",
            },
        }
    }
    bindings = {"codex-native": _binding(default_model="gpt-main", model_allowlist=["gpt-main"])}
    _write(config_home, relay=False, bindings=bindings, providers=providers)

    result = await _ask("codex-native")

    assert (result.status, result.models) == ("ok", _rows("gpt-main"))
    assert result.routable_models == ["gpt-main"]
    assert probes == []


async def test_without_a_binding_or_relay_codex_still_probes(
    config_home: Path, probes: list[str]
) -> None:
    (config_home / "config.yaml").write_text(yaml.safe_dump({"providers": {}}))

    result = await _ask("codex-native")

    assert result.status == "ok"
    assert probes == ["codex"]


async def test_a_slow_probe_answers_failed_instead_of_hanging(
    config_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.harnesses.codex_native import app_server

    (config_home / "config.yaml").write_text(yaml.safe_dump({"providers": {}}))
    released = asyncio.Event()

    async def _stuck(**_kwargs: object) -> None:
        await released.wait()

    monkeypatch.setattr(app_server, "codex_launch_catalog", _stuck)
    monkeypatch.setattr(host_connect, "_HOST_MODEL_OPTIONS_BUDGET_S", 0.05)

    result = await asyncio.wait_for(_ask("codex-native"), timeout=5.0)

    assert result.status == "failed"
    assert result.error is not None and "retry" in result.error
    released.set()


async def test_the_boot_prewarm_probes_nothing_under_the_relay(
    config_home: Path, probes: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _write(config_home, relay=True, bindings={"codex-native": _binding(default_model="gpt-main")})
    host = _make_host_process()
    claude: list[int] = []

    async def _claude() -> None:
        claude.append(1)

    monkeypatch.setattr(host, "_probed_claude_model_options", _claude)

    await host._prewarm_model_options()

    assert probes == [] and claude == []
