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
                "env": ["EXAMPLE_REGION"],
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
    assert launcher._env_names == ("EXAMPLE_REGION",)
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


def test_parse_docker_hardening_and_lifetime_keys() -> None:
    cfg = parse_sandbox_config(
        {
            "provider": "docker",
            "server_url": "http://zof-neutral:8000",
            "docker": {"allow_shared_kernel": True, "max_lifetime_s": 7200},
        }
    )
    assert cfg is not None
    launcher = cfg.default.launcher_factory()
    assert isinstance(launcher, DockerSandboxLauncher)
    assert launcher._allow_shared_kernel is True
    assert launcher._max_lifetime_s == 7200


@pytest.mark.parametrize("name", ["OPENAI_API_KEY", "GIT_TOKEN", "DB_PASSWORD"])
def test_parse_docker_refuses_credentials_in_env(name: str) -> None:
    with pytest.raises(ValueError, match=rf"sandbox\.docker\.env.*{name}"):
        parse_sandbox_config(
            {
                "provider": "docker",
                "server_url": "http://zof-neutral:8000",
                "docker": {"env": ["EXAMPLE_REGION", name]},
            }
        )


@pytest.mark.parametrize("value", [0, -5, "1h", True, 30 * 24 * 3600 + 1])
def test_parse_docker_rejects_bad_lifetime(value: object) -> None:
    with pytest.raises(ValueError, match=r"sandbox\.docker\.max_lifetime_s"):
        parse_sandbox_config(
            {
                "provider": "docker",
                "server_url": "http://zof-neutral:8000",
                "docker": {"max_lifetime_s": value},
            }
        )


def test_parse_docker_max_concurrent() -> None:
    cfg = parse_sandbox_config(
        {
            "provider": "docker",
            "server_url": "http://zof-neutral:8000",
            "docker": {"max_concurrent": 0},
        }
    )
    assert cfg is not None
    launcher = cfg.default.launcher_factory()
    assert isinstance(launcher, DockerSandboxLauncher)
    assert launcher._max_concurrent == 0


@pytest.mark.parametrize("value", [-1, "4", True, 1001])
def test_parse_docker_rejects_bad_max_concurrent(value: object) -> None:
    with pytest.raises(ValueError, match=r"sandbox\.docker\.max_concurrent"):
        parse_sandbox_config(
            {
                "provider": "docker",
                "server_url": "http://zof-neutral:8000",
                "docker": {"max_concurrent": value},
            }
        )


def test_parse_docker_egress_allow_hosts() -> None:
    cfg = parse_sandbox_config(
        {
            "provider": "docker",
            "server_url": "http://zof-neutral:8000",
            "docker": {"network": "egress", "egress_allow_hosts": ["github.com", "*.pypi.org"]},
        }
    )
    assert cfg is not None
    launcher = cfg.default.launcher_factory()
    assert isinstance(launcher, DockerSandboxLauncher)
    assert launcher._egress_allow_hosts == ("github.com", "*.pypi.org")


@pytest.mark.parametrize(
    "section",
    [
        {"network": "egress", "egress_allow_hosts": ["http://x"]},
        {"network": "egress", "egress_allow_hosts": "github.com"},
        {"egress_allow_hosts": ["github.com"]},
    ],
)
def test_parse_docker_rejects_bad_egress_allow_hosts(section: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"sandbox\.docker"):
        parse_sandbox_config(
            {"provider": "docker", "server_url": "http://zof-neutral:8000", "docker": section}
        )


def test_parse_docker_empty_allow_list_means_deny_all() -> None:
    cfg = parse_sandbox_config(
        {
            "provider": "docker",
            "server_url": "http://zof-neutral:8000",
            "docker": {"network": "egress", "egress_allow_hosts": []},
        }
    )
    assert cfg is not None
    launcher = cfg.default.launcher_factory()
    assert isinstance(launcher, DockerSandboxLauncher)
    assert launcher._egress_allow_hosts == ()
