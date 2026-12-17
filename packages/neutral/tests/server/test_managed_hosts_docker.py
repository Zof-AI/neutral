"""Server config parsing for the ``sandbox.provider: docker`` block."""

from __future__ import annotations

import pytest

from zof_neutral.onboarding.sandboxes.docker import DockerSandboxLauncher
from zof_neutral.server.managed_hosts import (
    DOCKER_MANAGED_TOKEN_TTL_S,
    PROVIDERS_WITH_MANAGED_LAUNCH,
    parse_sandbox_config,
)


def test_parse_docker_config_builds_parameterized_launcher() -> None:
    cfg = parse_sandbox_config(
        {
            "provider": "docker",
            "server_url": "http://zof-neutral:8000/",
            "docker": {
                "image": "registry.example.com/neutral-host:1",
                "env": ["EXAMPLE_API_KEY"],
                "network": "egress",
                "runtime": "runsc",
                "cpus": 4,
                "memory_mb": 8192,
                "pids_limit": 2048,
                "instance": "team-a",
                "server_container": "neutral-server",
                "docker_host": "tcp://socket-proxy:2375",
                "allow_insecure_tcp": True,
                "deny_addresses": ["203.0.113.10"],
            },
        }
    )
    assert cfg is not None
    default = cfg.default
    assert default.provider == "docker"
    assert default.server_url == "http://zof-neutral:8000"
    assert default.token_ttl_s == DOCKER_MANAGED_TOKEN_TTL_S
    assert default.managed_launch_supported is True
    launcher = default.launcher_factory()
    assert isinstance(launcher, DockerSandboxLauncher)
    assert launcher._image == "registry.example.com/neutral-host:1"
    assert launcher._env_names == ("EXAMPLE_API_KEY",)
    assert launcher._network == "egress"
    assert launcher._runtime == "runsc"
    assert launcher._cpus == 4
    assert launcher._memory_mb == 8192
    assert launcher._pids_limit == 2048
    assert launcher._instance == "team-a"
    assert launcher._server_container == "neutral-server"
    assert launcher._docker_host == "tcp://socket-proxy:2375"
    assert launcher._allow_insecure_tcp is True
    assert launcher._deny_addresses == ("203.0.113.10",)


def test_parse_docker_without_section_uses_safe_defaults() -> None:
    cfg = parse_sandbox_config({"provider": "docker", "server_url": "http://zof-neutral:8000"})
    assert cfg is not None
    launcher = cfg.default.launcher_factory()
    assert isinstance(launcher, DockerSandboxLauncher)
    assert launcher._network == "none"
    assert launcher._runtime == "auto"
    assert launcher._allow_insecure_tcp is False
    assert "docker" in PROVIDERS_WITH_MANAGED_LAUNCH


@pytest.mark.parametrize(
    ("section", "message"),
    [
        ({"network": "host"}, "sandbox.docker.network"),
        ({"runtime": "kata"}, "sandbox.docker.runtime"),
        ({"privileged": True}, "sandbox.docker"),
        ({"cpus": 0}, "sandbox.docker.cpus"),
        ({"allow_insecure_tcp": "yes"}, "sandbox.docker.allow_insecure_tcp"),
        ({"deny_addresses": ["nope"]}, "sandbox.docker.deny_addresses"),
    ],
)
def test_parse_docker_rejects_bad_values(section: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_sandbox_config(
            {"provider": "docker", "server_url": "http://zof-neutral:8000", "docker": section}
        )
