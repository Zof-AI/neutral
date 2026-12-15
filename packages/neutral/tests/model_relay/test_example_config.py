from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from zof_neutral.model_relay.config import (
    FileCredentialConfig,
    ImdsCredentialConfig,
    load_relay_config,
    parse_relay_config,
)
from zof_neutral.model_relay.limits import RelayLimits

_DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
_RELAY_SECRET_VOLUME = "relay-secrets"


def test_example_relay_config_loads_with_owner_limits() -> None:
    config = load_relay_config(_DEPLOY / "relay" / "relay.example.yaml")

    assert config.upstream.base_url == "https://example.openai.azure.com/openai/v1"
    assert isinstance(config.credential, ImdsCredentialConfig)
    assert config.limits == RelayLimits()
    assert config.limits.relay_tokens_per_day == 5_000_000
    assert config.limits.max_live_sessions == 20
    assert config.limits.relay_requests_per_minute == 240
    assert config.limits.session_requests_per_minute == 60
    assert config.limits.session_concurrent_streams == 4
    assert config.limits.max_output_tokens == 32_768


def test_compose_relay_is_behind_a_profile_and_holds_the_only_secret_mount() -> None:
    compose: dict[str, Any] = yaml.safe_load(
        (_DEPLOY / "docker" / "docker-compose.yaml").read_text()
    )
    services = compose["services"]

    assert services["model-relay"]["profiles"] == ["model-relay"]
    assert services["model-relay-socket-dir"]["profiles"] == ["model-relay"]
    for name, service in services.items():
        if name.startswith("model-relay"):
            continue
        assert "profiles" not in service
        assert not any("relay" in str(volume) for volume in service.get("volumes", []))


def test_kubernetes_sidecar_separates_uids_and_mounts_the_secret_only_in_the_sidecar() -> None:
    documents = list(
        yaml.safe_load_all((_DEPLOY / "kubernetes" / "model-relay-sidecar.yaml").read_text())
    )
    config_map = next(doc for doc in documents if doc["kind"] == "ConfigMap")
    relay_config = parse_relay_config(yaml.safe_load(config_map["data"]["relay.yaml"]))
    assert isinstance(relay_config.credential, FileCredentialConfig)
    assert relay_config.sockets.data_tcp is not None
    pod_spec = next(doc for doc in documents if doc["kind"] == "Deployment")["spec"]["template"][
        "spec"
    ]
    containers = {container["name"]: container for container in pod_spec["containers"]}

    assert pod_spec["shareProcessNamespace"] is False
    uids = {
        name: container["securityContext"]["runAsUser"] for name, container in containers.items()
    }
    assert uids["model-relay"] != uids["host"]
    secret_mounts = {
        name
        for name, container in containers.items()
        for mount in container.get("volumeMounts", [])
        if mount["name"] == _RELAY_SECRET_VOLUME
    }
    assert secret_mounts == {"model-relay"}
