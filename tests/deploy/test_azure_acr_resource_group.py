"""The registry may live in another resource group, with a stub az that refuses every write."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/azure/deploy.sh"
STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG"
if [[ " $* " != *" show "* && " $* " != *" list "* ]]; then
    echo "stub az: write refused" >&2
    exit 97
fi
query=
while [[ $# -gt 0 ]]; do [[ $1 == --query ]] && query=$2; shift; done
case $query in
    location) echo westus ;;
    "(("*) echo public ;;
    properties.vaultUri) echo https://vault.example.invalid/ ;;
    properties.azureFile.accessMode) echo ReadWrite ;;
    network.publicNetworkAccess) echo Disabled ;;
    "[?name=="*) ;;
    *) echo example-value ;;
esac
"""


def acr_calls(tmp_path: Path, extra: dict[str, str]) -> list[str]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    (stub_dir / "az").write_text(STUB)
    (stub_dir / "az").chmod(0o755)
    log = tmp_path / "az.log"
    log.touch()
    subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
            "STUB_LOG": str(log),
            "AZ_SUBSCRIPTION_ID": "00000000-0000-0000-0000-000000000000",
            "AZ_RESOURCE_GROUP": "app-group",
            "AZ_LOCATION": "westus",
            "AZ_ACR_NAME": "exampleregistry",
            "AZ_CONTAINERAPPS_ENV": "example-environment",
            "AZ_APP_NAME": "example-app",
            "AZ_KEYVAULT_NAME": "example-vault",
            "AZ_POSTGRES_SERVER": "example-postgres",
            "AZ_IDENTITY_NAME": "startup-identity",
            "AZ_ENV_STORAGE_NAME": "example-files",
            **extra,
        },
        capture_output=True,
        text=True,
    )
    return [line for line in log.read_text().splitlines() if line.startswith("acr ")]


def test_registry_group_defaults_to_the_app_group(tmp_path: Path):
    calls = acr_calls(tmp_path, {})
    assert [c for c in calls if c.startswith("acr show")]
    assert [c for c in calls if c.startswith("acr build")]
    assert all("--resource-group app-group" in c for c in calls)


def test_registry_group_can_differ(tmp_path: Path):
    calls = acr_calls(tmp_path, {"AZ_ACR_RESOURCE_GROUP": "shared-group"})
    assert [c for c in calls if c.startswith("acr show")]
    assert [c for c in calls if c.startswith("acr build")]
    assert all("--resource-group shared-group" in c for c in calls)
