"""Zof and credential-key settings reach the Compose server without replacing an operator's."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT


def _server_environment(folder: Path, *files: str) -> dict[str, str | None]:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("needs the docker CLI")
    if subprocess.run([docker, "compose", "version"], capture_output=True).returncode != 0:
        pytest.skip("needs Docker Compose")
    chosen = [part for name in files for part in ("-f", name)]
    ran = subprocess.run(
        [docker, "compose", *chosen, "config", "--format", "json"],
        cwd=folder,
        env={name: os.environ[name] for name in ("PATH", "HOME") if name in os.environ},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ran.returncode == 0, ran.stderr
    environment: dict[str, str | None] = json.loads(ran.stdout)["services"]["zof-neutral"][
        "environment"
    ]
    return environment


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    shutil.copy(REPO_ROOT / "deploy/docker/docker-compose.yaml", tmp_path)
    (tmp_path / ".env").write_text("POSTGRES_PASSWORD=example\n")
    return tmp_path


def _operator_override(folder: Path, settings: str) -> None:
    (folder / "override.yaml").write_text("services: {zof-neutral: {env_file: [operator.env]}}\n")
    (folder / "operator.env").write_text(settings)


def test_an_operators_own_env_file_keeps_its_settings(folder: Path) -> None:
    settings = {
        "ZOF_CONSOLE_ORIGIN": "https://console.example.com",
        "ZOF_CONTROL_PLANE_URL": "https://control.example.com",
        "ZOF_NEUTRAL_CREDENTIAL_CIPHER": "vault",
        "ZOF_NEUTRAL_CREDENTIAL_VAULT_KEY": "example",
    }
    _operator_override(folder, "".join(f"{name}={value}\n" for name, value in settings.items()))
    environment = _server_environment(folder, "docker-compose.yaml", "override.yaml")
    assert {name: environment.get(name) for name in settings} == settings


def test_zof_env_reaches_the_server_and_an_operators_file_wins(folder: Path) -> None:
    (folder / "zof.env").write_text(
        "ZOF_CONTROL_PLANE_URL=https://control.example.com\n"
        "ZOF_NEUTRAL_CREDENTIAL_CIPHER=kms\n"
        "ZOF_NEUTRAL_CREDENTIAL_KMS_KEY_ID=alias/example\n"
    )
    environment = _server_environment(folder, "docker-compose.yaml")
    assert environment["ZOF_CONTROL_PLANE_URL"] == "https://control.example.com"
    assert environment["ZOF_NEUTRAL_CREDENTIAL_KMS_KEY_ID"] == "alias/example"
    _operator_override(folder, "ZOF_NEUTRAL_CREDENTIAL_CIPHER=local\n")
    environment = _server_environment(folder, "docker-compose.yaml", "override.yaml")
    assert environment["ZOF_NEUTRAL_CREDENTIAL_CIPHER"] == "local"


def test_without_zof_env_nothing_is_added(folder: Path) -> None:
    environment = _server_environment(folder, "docker-compose.yaml")
    assert not [name for name in environment if name.startswith(("ZOF_CON", "ZOF_NEUTRAL_CRED"))]
