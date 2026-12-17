"""The pilot binds Copilot secrets only on request and sizes the app from a Consumption pair."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT

SCRIPT = REPO_ROOT / "deploy" / "azure" / "deploy.sh"
COPILOT = {
    "ZOF_COPILOT_URL": "zof-copilot-url",
    "ZOF_CONTROL_PLANE_URL": "zof-control-plane-url",
    "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL": "zof-control-plane-instance-credential",
}
RETIRED = {"ZOF_COPILOT_SERVICE_TOKEN", "ZOF_TENANT_ID"}
STUB = r"""#!/usr/bin/env bash
echo "stub az: called" >&2
exit 97
"""


@pytest.fixture
def pilot_env(tmp_path: Path) -> dict[str, str]:
    # A dry run never calls az; the stub fails loudly if it does.
    stub = tmp_path / "bin" / "az"
    stub.parent.mkdir()
    stub.write_text(STUB)
    stub.chmod(0o755)
    return {
        "PATH": f"{stub.parent}{os.pathsep}{os.environ['PATH']}",
        "AZ_SUBSCRIPTION_ID": "00000000-0000-0000-0000-000000000000",
        "AZ_RESOURCE_GROUP": "example-group",
        "AZ_LOCATION": "westus",
        "AZ_ACR_NAME": "exampleregistry",
        "AZ_CONTAINERAPPS_ENV": "example-env",
        "AZ_APP_NAME": "example-app",
        "AZ_KEYVAULT_NAME": "example-vault",
        "AZ_POSTGRES_SERVER": "example-db",
        "AZ_IDENTITY_NAME": "example-identity",
        "AZ_ENV_STORAGE_NAME": "example-files",
    }


def dry_run(env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True
    )


def container_and_secrets(result: subprocess.CompletedProcess[str]) -> tuple[dict, set[str]]:
    assert result.returncode == 0, result.stderr
    assert "stub az" not in result.stderr
    manifest, _ = json.JSONDecoder().raw_decode(result.stdout)
    app = manifest["resources"][0]["properties"]
    secrets = {item["name"] for item in app["configuration"]["secrets"]}
    return app["template"]["containers"][0], secrets


@pytest.mark.parametrize("opt_in", [None, "0"])
def test_copilot_secrets_left_out_by_default(pilot_env, opt_in):
    if opt_in is not None:
        pilot_env["ZOF_PILOT_COPILOT"] = opt_in
    container, secrets = container_and_secrets(dry_run(pilot_env))
    env = {item["name"] for item in container["env"]}
    assert not env & COPILOT.keys()
    assert not secrets & set(COPILOT.values())
    assert "database-url" in secrets


def test_copilot_secrets_bound_on_opt_in(pilot_env):
    container, secrets = container_and_secrets(dry_run(dict(pilot_env, ZOF_PILOT_COPILOT="1")))
    env = {item["name"]: item for item in container["env"]}
    for name, secret in COPILOT.items():
        assert env[name] == {"name": name, "secretRef": secret}
        assert secret in secrets
    # Copilot takes the company from the workspace token: no shared secret or tenant is bound.
    assert not env.keys() & RETIRED
    assert not secrets & {"zof-copilot-service-token", "zof-tenant-id"}


@pytest.mark.parametrize("opt_in", ["yes", "true", "2", " 1"])
def test_unknown_opt_in_refused(pilot_env, opt_in):
    result = dry_run(dict(pilot_env, ZOF_PILOT_COPILOT=opt_in))
    assert result.returncode != 0
    assert "ZOF_PILOT_COPILOT" in result.stderr
    assert not result.stdout


def test_default_size_is_half_cpu_one_gib(pilot_env):
    container, _ = container_and_secrets(dry_run(pilot_env))
    assert container["resources"] == {"cpu": 0.5, "memory": "1Gi"}


@pytest.mark.parametrize(("cpu", "memory"), [("0.25", "0.5Gi"), ("1", "2Gi"), ("2", "4Gi")])
def test_valid_size_applied(pilot_env, cpu, memory):
    env = dict(pilot_env, AZ_APP_CPU=cpu, AZ_APP_MEMORY=memory)
    container, _ = container_and_secrets(dry_run(env))
    assert container["resources"] == {"cpu": float(cpu), "memory": memory}


@pytest.mark.parametrize(
    ("cpu", "memory"),
    [("0.5", "2Gi"), ("1", "1Gi"), ("0.5", "1G"), ("", "2Gi"), (".5", "1Gi"), ("8", "16Gi")],
)
def test_invalid_size_refused(pilot_env, cpu, memory):
    result = dry_run(dict(pilot_env, AZ_APP_CPU=cpu, AZ_APP_MEMORY=memory))
    assert result.returncode != 0
    assert "Consumption pair" in result.stderr
    assert not result.stdout
