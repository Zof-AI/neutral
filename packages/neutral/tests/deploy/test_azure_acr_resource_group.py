"""The registry may live in another resource group, with a stub az that refuses every write."""

import os
import subprocess
from pathlib import Path

from tests._helpers.repo_paths import REPO_ROOT

SCRIPT = REPO_ROOT / "deploy/azure/deploy.sh"
STUB = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG"
if [[ "$1 $2" == "acr run" && -n ${STUB_TASK:-} ]]; then
    for arg; do [[ -f $arg/acr-task.yaml ]] && cp "$arg/acr-task.yaml" "$STUB_TASK"; done
    exit 0
fi
if [[ " $* " != *" show "* && " $* " != *" list "* ]]; then
    echo "stub az: write refused" >&2
    exit 97
fi
query=
while [[ $# -gt 0 ]]; do [[ $1 == --query ]] && query=$2; shift; done
case $query in
    location) echo westus ;;
    digest) [[ -n ${STUB_TASK:-} ]] && printf 'sha256:%064d\n' 7 ;;
    "(("*) echo public ;;
    properties.vaultUri) echo https://vault.example.invalid/ ;;
    properties.azureFile.accessMode) echo ReadWrite ;;
    network.publicNetworkAccess) echo Disabled ;;
    "[?name=="*) ;;
    *) echo example-value ;;
esac
"""


def run_deploy(
    tmp_path: Path, extra: dict[str, str]
) -> tuple[subprocess.CompletedProcess[str], Path]:
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    (stub_dir / "az").write_text(STUB)
    (stub_dir / "az").chmod(0o755)
    log = tmp_path / "az.log"
    log.touch()
    result = subprocess.run(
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
    return result, log


def acr_calls(tmp_path: Path, extra: dict[str, str]) -> list[str]:
    _, log = run_deploy(tmp_path, extra)
    return [
        line for line in log.read_text().splitlines() if line.startswith(("acr show", "acr run"))
    ]


def test_registry_group_defaults_to_the_app_group(tmp_path: Path):
    calls = acr_calls(tmp_path, {})
    assert [c for c in calls if c.startswith("acr show")]
    assert [c for c in calls if c.startswith("acr run")]
    assert all("--resource-group app-group" in c for c in calls)


def test_registry_group_can_differ(tmp_path: Path):
    calls = acr_calls(tmp_path, {"AZ_ACR_RESOURCE_GROUP": "shared-group"})
    assert [c for c in calls if c.startswith("acr show")]
    assert [c for c in calls if c.startswith("acr run")]
    assert all("--resource-group shared-group" in c for c in calls)


def test_build_runs_without_the_dependency_scan(tmp_path: Path):
    # az acr build scans the Dockerfile first and cannot parse FROM --platform=$BUILDPLATFORM.
    task = tmp_path / "task.yaml"
    result, log = run_deploy(tmp_path, {"STUB_TASK": str(task)})
    sha = subprocess.run(
        ["git", "-C", str(SCRIPT.parent), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    [call] = [line for line in log.read_text().splitlines() if line.startswith("acr run")]
    assert "acr build" not in log.read_text()
    assert "--platform linux/amd64" in call and "--file acr-task.yaml" in call
    assert f"--set tag={sha}" in call and "--set repo=example-app" in call
    steps = task.read_text()
    assert "docker build --platform linux/amd64 --target azure-pilot" in steps
    assert "--file deploy/docker/Dockerfile" in steps
    assert 'push: ["$Registry/{{.Values.repo}}:{{.Values.tag}}"]' in steps
    [read_back] = [
        line for line in log.read_text().splitlines() if line.startswith("acr repository show")
    ]
    assert f"--image example-app:{sha} --query digest" in read_back
    # The stub digest passed the check, so the script reached the app write.
    assert "ACR build returned no matching image digest" not in result.stderr
    assert "stub az: write refused" in result.stderr
