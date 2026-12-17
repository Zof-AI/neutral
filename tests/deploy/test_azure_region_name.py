"""Compare the environment region by name, with a stub az that refuses every write."""

import os
import subprocess
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT

SCRIPT = REPO_ROOT / "deploy/azure/deploy.sh"
REGION_CHECK = "Check public environment ingress, location"
STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG"
if [[ " $* " != *" show "* && " $* " != *" list "* ]]; then
    echo "stub az: write refused" >&2
    exit 97
fi
query=
while [[ $# -gt 0 ]]; do [[ $1 == --query ]] && query=$2; shift; done
case $query in
    location) printf '%s\n' "$STUB_REGION" ;;
    "(("*) echo public ;;
    properties.vaultUri) echo https://vault.example.invalid/ ;;
    properties.azureFile.accessMode) echo ReadWrite ;;
    network.publicNetworkAccess) echo Disabled ;;
    "[?name=="*) ;;
    *) echo example-value ;;
esac
"""


def deploy(
    tmp_path: Path, reported: str, configured: str
) -> tuple[subprocess.CompletedProcess[str], str]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "az"
    stub.write_text(STUB)
    stub.chmod(0o755)
    log = tmp_path / "az.log"
    log.touch()
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "STUB_REGION": reported,
            "AZ_SUBSCRIPTION_ID": "00000000-0000-0000-0000-000000000000",
            "AZ_RESOURCE_GROUP": "example-group",
            "AZ_LOCATION": configured,
            "AZ_ACR_NAME": "exampleregistry",
            "AZ_CONTAINERAPPS_ENV": "example-environment",
            "AZ_APP_NAME": "example-app",
            "AZ_KEYVAULT_NAME": "example-vault",
            "AZ_POSTGRES_SERVER": "example-postgres",
            "AZ_IDENTITY_NAME": "startup-identity",
            "AZ_ENV_STORAGE_NAME": "example-files",
        },
        capture_output=True,
        text=True,
    )
    return result, log.read_text()


@pytest.mark.parametrize("reported", ["West US", "westus", "WESTUS"])
def test_display_name_matches_short_name(tmp_path: Path, reported: str):
    result, calls = deploy(tmp_path, reported, "westus")
    assert REGION_CHECK not in result.stderr
    # The check passed: the script went on to the first write, which the stub refused.
    assert "stub az: write refused" in result.stderr
    assert any(line.startswith("acr run") for line in calls.splitlines())


@pytest.mark.parametrize("reported", ["West US 2", "East US", ""])
def test_other_region_stops_before_build(tmp_path: Path, reported: str):
    result, calls = deploy(tmp_path, reported, "westus")
    assert result.returncode != 0
    assert REGION_CHECK in result.stderr
    assert "acr run" not in calls
