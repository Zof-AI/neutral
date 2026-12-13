from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from zof_neutral.model_relay.config import (
    EnvCredentialConfig,
    FileCredentialConfig,
    ImdsCredentialConfig,
    RelayConfigError,
    load_relay_config,
    parse_relay_config,
)
from zof_neutral.model_relay.limits import RelayLimits

_SECRET_SHAPED = "sk-test-NOTREALxxxxxxxxxxxxxxxxxxxxxxxx"


def _minimal(**overrides: Any) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "upstream": {"base_url": "https://example.openai.azure.com/openai/v1", "auth": "bearer"},
        "credential": {"source": "imds", "resource": "https://cognitiveservices.example.com"},
        "models": [{"name": "gpt-example"}],
    }
    raw.update(overrides)
    return raw


def test_minimal_config_takes_owner_defaults() -> None:
    config = parse_relay_config(_minimal())

    assert config.upstream.base_url == "https://example.openai.azure.com/openai/v1"
    assert config.upstream.auth == "bearer"
    assert config.credential == ImdsCredentialConfig(
        resource="https://cognitiveservices.example.com"
    )
    assert config.limits == RelayLimits()
    assert config.limits.token_idle_s == 7200
    assert config.limits.token_hard_max_s == 86_400
    assert config.sockets.control == Path("/run/zof-relay/control.sock")
    assert config.sockets.data == Path("/run/zof-relay/data.sock")
    assert config.sockets.data_tcp is None
    assert config.sockets.mode == 0o660


def test_full_config_loads_from_yaml(tmp_path: Path) -> None:
    path = tmp_path / "relay.yaml"
    path.write_text(
        """
upstream:
  base_url: https://example.openai.azure.com/openai/v1/
  auth: api-key
credential:
  source: file
  path: /etc/example-relay/key
models:
  - name: fast
    deployment: example-mini
    aliases: [quick]
  - name: example-large
limits:
  relay_tokens_per_day: 1000000
  max_output_tokens: 4096
sockets:
  control: /run/example/control.sock
  data: /run/example/data.sock
  data_tcp: 127.0.0.1:8765
  mode: "0600"
token:
  idle_s: 600
  max_s: 3600
""",
        encoding="utf-8",
    )

    config = load_relay_config(path)

    assert config.upstream.base_url == "https://example.openai.azure.com/openai/v1"
    assert config.upstream.auth == "api-key"
    assert config.credential == FileCredentialConfig(path=Path("/etc/example-relay/key"))
    assert config.limits.relay_tokens_per_day == 1_000_000
    assert config.limits.max_output_tokens == 4096
    assert config.limits.max_live_sessions == 20
    assert config.limits.token_idle_s == 600
    assert config.limits.token_hard_max_s == 3600
    assert config.sockets.data_tcp is not None
    assert (config.sockets.data_tcp.host, config.sockets.data_tcp.port) == ("127.0.0.1", 8765)
    assert config.sockets.mode == 0o600

    core = config.core_config()
    assert core.models == frozenset({"example-mini", "example-large"})
    assert dict(core.aliases) == {"fast": "example-mini", "quick": "example-mini"}
    assert core.limits is config.limits


@pytest.mark.parametrize(
    ("value", "host", "port"),
    [
        ("127.0.0.1:8765", "127.0.0.1", 8765),
        ("127.0.0.2:1", "127.0.0.2", 1),
        ("[::1]:8765", "::1", 8765),
    ],
)
def test_data_tcp_accepts_loopback_literals(value: str, host: str, port: int) -> None:
    tcp = parse_relay_config(_minimal(sockets={"data_tcp": value})).sockets.data_tcp
    assert tcp is not None
    assert (tcp.host, tcp.port) == (host, port)


def test_token_max_alone_may_exceed_default_idle() -> None:
    config = parse_relay_config(_minimal(token={"max_s": 7200}))
    assert config.limits.token_hard_max_s == 7200
    assert config.limits.token_idle_s == 7200


def test_env_credential_source() -> None:
    config = parse_relay_config(_minimal(credential={"source": "env", "name": "EXAMPLE_KEY"}))
    assert config.credential == EnvCredentialConfig(name="EXAMPLE_KEY")


def _error_for(raw: dict[str, Any]) -> RelayConfigError:
    with pytest.raises(RelayConfigError) as raised:
        parse_relay_config(raw)
    return raised.value


@pytest.mark.parametrize(
    ("raw", "key"),
    [
        (_minimal(extra=1), "extra"),
        (
            _minimal(upstream={"base_url": "https://example.com", "auth": "bearer", "x": 1}),
            "upstream.x",
        ),
        (_minimal(models=[]), "models"),
        (_minimal(models="gpt-example"), "models"),
        (_minimal(models=[{"name": "a", "colour": "blue"}]), "models[0].colour"),
        (_minimal(models=[{"deployment": "a"}]), "models[0].name"),
        (_minimal(models=[{"name": "a"}, {"name": "a"}]), "models[1].name"),
        (_minimal(models=[{"name": "a", "aliases": ["b"]}, {"name": "b"}]), "models[1].name"),
        (
            _minimal(upstream={"base_url": "http://example.com", "auth": "bearer"}),
            "upstream.base_url",
        ),
        (
            _minimal(upstream={"base_url": "https://user:pw@example.com", "auth": "bearer"}),
            "upstream.base_url",
        ),
        (
            _minimal(
                upstream={"base_url": "https://example.com/v1?api-version=1", "auth": "bearer"}
            ),
            "upstream.base_url",
        ),
        (_minimal(upstream={"base_url": "https://example.com", "auth": "basic"}), "upstream.auth"),
        ({k: v for k, v in _minimal().items() if k != "credential"}, "credential"),
        ({k: v for k, v in _minimal().items() if k != "upstream"}, "upstream"),
        ({k: v for k, v in _minimal().items() if k != "models"}, "models"),
        (_minimal(credential={"source": "vault"}), "credential.source"),
        (_minimal(credential={"source": "imds"}), "credential.resource"),
        (_minimal(credential={"source": "env", "name": "1BAD NAME"}), "credential.name"),
        (_minimal(credential={"source": "file", "path": "relative/key"}), "credential.path"),
        (_minimal(credential={"source": "env", "name": "A", "path": "/x"}), "credential.path"),
        (_minimal(limits={"max_live_sessions": 0}), "limits.max_live_sessions"),
        (_minimal(limits={"max_live_sessions": True}), "limits.max_live_sessions"),
        (_minimal(limits={"token_idle_s": 5}), "limits.token_idle_s"),
        (_minimal(token={"idle_s": -1}), "token.idle_s"),
        (_minimal(sockets={"control": "relative.sock"}), "sockets.control"),
        (_minimal(sockets={"data_tcp": "127.0.0.1:99999"}), "sockets.data_tcp"),
        (_minimal(sockets={"data_tcp": "0.0.0.0:8765"}), "sockets.data_tcp"),
        (_minimal(sockets={"data_tcp": "192.0.2.10:8765"}), "sockets.data_tcp"),
        (_minimal(sockets={"data_tcp": "localhost:8765"}), "sockets.data_tcp"),
        (_minimal(sockets={"data_tcp": "relay.example.com:8765"}), "sockets.data_tcp"),
        (_minimal(sockets={"data_tcp": "[::]:8765"}), "sockets.data_tcp"),
        (_minimal(sockets={"data_tcp": "[2001:db8::1]:8765"}), "sockets.data_tcp"),
        (_minimal(sockets={"data_tcp": "::1:8765"}), "sockets.data_tcp"),
        (_minimal(sockets={"data_tcp": "[::1%lo]:8765"}), "sockets.data_tcp"),
        (_minimal(sockets={"data_tcp": "[127.0.0.1]:8765"}), "sockets.data_tcp"),
        (_minimal(token={"max_s": 3600}), "token.max_s"),
        (_minimal(sockets={"mode": "0777"}), "sockets.mode"),
    ],
)
def test_invalid_config_names_the_key(raw: dict[str, Any], key: str) -> None:
    error = _error_for(raw)
    assert error.key == key
    assert f"'{key}'" in str(error)


@pytest.mark.parametrize(
    "raw",
    [
        _minimal(upstream={"base_url": f"http://{_SECRET_SHAPED}.example.com", "auth": "bearer"}),
        _minimal(upstream={"base_url": "https://example.com", "auth": _SECRET_SHAPED}),
        _minimal(credential={"source": "env", "name": _SECRET_SHAPED.replace("-", " ")}),
        _minimal(credential={"source": _SECRET_SHAPED}),
    ],
)
def test_errors_never_carry_the_value(raw: dict[str, Any]) -> None:
    error = _error_for(raw)
    assert "NOTREAL" not in str(error)
    assert "NOTREAL" not in repr(error)
    assert error.__cause__ is None


def test_yaml_errors_do_not_echo_file_content(tmp_path: Path) -> None:
    path = tmp_path / "relay.yaml"
    path.write_text(f"upstream: [{_SECRET_SHAPED}\n", encoding="utf-8")
    with pytest.raises(RelayConfigError) as raised:
        load_relay_config(path)
    assert "NOTREAL" not in str(raised.value)
    assert raised.value.__cause__ is None


def test_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(RelayConfigError):
        load_relay_config(tmp_path / "absent.yaml")


def test_top_level_must_be_a_mapping(tmp_path: Path) -> None:
    path = tmp_path / "relay.yaml"
    path.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(RelayConfigError):
        load_relay_config(path)
