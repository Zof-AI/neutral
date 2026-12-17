"""The server's signing secrets never reach a process it starts."""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from zof_neutral.inner.terminal import terminal_pane_environment
from zof_neutral.planes import supervisor
from zof_neutral.runner.identity import SERVER_SIGNING_SECRET_ENV_VARS, strip_runner_auth_secrets
from zof_neutral.server import browser_session_key
from zof_neutral.server.auth import create_server_auth_provider

_PACKAGE = Path(__file__).resolve().parents[2] / "src" / "zof_neutral"
_CONSTANT_NAMES = (
    "ACCOUNTS_COOKIE_SECRET_ENV_VAR",
    "OIDC_COOKIE_SECRET_ENV_VAR",
    "BROWSER_SESSION_KEY_ENV_VAR",
    "SERVER_SIGNING_SECRET_ENV_VARS",
)
_SECRET_REFERENCE = re.compile(
    "|".join(re.escape(name) for name in (*SERVER_SIGNING_SECRET_ENV_VARS, *_CONSTANT_NAMES))
)
_SPAWN = re.compile(
    r"subprocess\.(Popen|run|call|check_call|check_output)\(|create_subprocess_(exec|shell)\("
    r"|os\.(exec[lv]p?e?|posix_spawnp?|spawn[lv]p?e?|fork|forkpty)\(|pty\.spawn\("
)
# Modules that read a secret to configure the server, or that start a server and must
# hand it the secret. Nothing else may name one.
_READERS = {
    "runner/identity.py": "defines the names and the strip list",
    "server/accounts_config.py": "reads the accounts secret at startup",
    "server/oidc.py": "reads the OIDC secret at startup",
    "server/accounts_secret.py": "loads or creates the persisted accounts secret",
    "server/browser_session_key.py": "removes the secrets from the server's environment",
}
_SERVER_LAUNCHERS = {
    "cli.py": "the server command reads the secret, then removes it before serving",
    "chat.py": "starts a local server for `zof-neutral run`",
    "host/local_server.py": "starts the local server daemon",
}


@pytest.fixture(autouse=True)
def _fresh_browser_key():
    browser_session_key.reset_for_tests()
    yield
    browser_session_key.reset_for_tests()


@pytest.fixture()
def signing_secrets(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    values = {name: os.urandom(32).hex() for name in SERVER_SIGNING_SECRET_ENV_VARS}
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


def test_only_readers_and_server_launchers_name_a_signing_secret() -> None:
    spawning: list[str] = []
    naming: dict[str, bool] = {}
    for path in sorted(_PACKAGE.rglob("*.py")):
        relative = path.relative_to(_PACKAGE).as_posix()
        source = path.read_text(encoding="utf-8")
        if _SPAWN.search(source):
            spawning.append(relative)
        if _SECRET_REFERENCE.search(source):
            naming[relative] = bool(_SPAWN.search(source))
    # Guard the scan itself: it must see the spawn paths it is meant to police.
    assert len(spawning) > 50, spawning
    unexpected = sorted(set(naming) - set(_READERS) - set(_SERVER_LAUNCHERS))
    assert not unexpected, f"name a server signing secret outside the allowlist: {unexpected}"
    for relative, spawns in naming.items():
        if relative in _READERS:
            assert not spawns, f"{relative} reads a signing secret and also starts processes"


def test_server_start_paths_take_secrets_with_the_auth_provider() -> None:
    # Only the server helper builds a serving provider, so no start path can skip the removal.
    start_paths = [
        *sorted(_PACKAGE.rglob("*.py")),
        *sorted((_PACKAGE.parents[3] / "deploy").rglob("*.py")),
    ]
    direct = []
    for path in start_paths:
        if path == _PACKAGE / "server" / "auth.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) in {
                "create_auth_provider",
                "take_server_secrets_from_environment",
            }:
                direct.append(f"{path.relative_to(_PACKAGE.parent)}:{node.lineno}")
    assert not direct, f"call create_server_auth_provider() instead: {direct}"


def _child_environment() -> set[str]:
    child = subprocess.run(
        [sys.executable, "-c", "import os; print('\\n'.join(os.environ))"],
        capture_output=True,
        text=True,
        check=True,
    )
    return set(child.stdout.split())


class _AppBuilt(Exception):
    pass


@pytest.fixture()
def accounts_server_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, signing_secrets: dict[str, str]
) -> dict[str, set[str]]:
    """Accounts mode with every signing secret set; ``create_app`` records what a child sees."""
    from zof_neutral.server import app as app_module

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZOF_NEUTRAL_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("ZOF_NEUTRAL_AUTH_PROVIDER", "accounts")
    monkeypatch.setenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", "http://localhost:8000")
    monkeypatch.setenv("ZOF_NEUTRAL_ACCOUNTS_AUTO_OPEN", "0")
    seen: dict[str, set[str]] = {}

    def record(**kwargs: object) -> None:
        seen["server"] = set(os.environ)
        seen["child"] = _child_environment()
        raise _AppBuilt

    monkeypatch.setattr(app_module, "create_app", record)
    return seen


def test_cli_server_children_inherit_no_signing_secret(
    accounts_server_env: dict[str, set[str]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    db_uri: str,
) -> None:
    from click.testing import CliRunner

    from zof_neutral.cli import cli
    from zof_neutral.host import local_server

    monkeypatch.setattr("zof_neutral.cli._default_db_uri", lambda: db_uri)
    monkeypatch.setattr(
        "zof_neutral.cli._default_artifact_location", lambda: str(tmp_path / "artifacts")
    )
    monkeypatch.setattr(local_server, "pick_local_port", lambda port: port)
    monkeypatch.setattr(local_server, "local_server_url_if_healthy", lambda *a, **k: None)

    result = CliRunner().invoke(cli, ["server", "--no-open"])

    assert isinstance(result.exception, _AppBuilt), result.output
    assert not SERVER_SIGNING_SECRET_ENV_VARS & accounts_server_env["server"]
    assert not SERVER_SIGNING_SECRET_ENV_VARS & accounts_server_env["child"]


def _docker_entrypoint():
    import importlib

    sys.path.insert(0, str(_PACKAGE.parent))
    try:
        return importlib.import_module("deploy.docker.entrypoint")
    finally:
        sys.path.remove(str(_PACKAGE.parent))


def test_docker_entrypoint_children_inherit_no_signing_secret(
    accounts_server_env: dict[str, set[str]], monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_uri)

    with pytest.raises(_AppBuilt):
        _docker_entrypoint().build_app()

    assert not SERVER_SIGNING_SECRET_ENV_VARS & accounts_server_env["server"]
    assert not SERVER_SIGNING_SECRET_ENV_VARS & accounts_server_env["child"]


def test_malformed_browser_key_stops_the_docker_entrypoint(
    accounts_server_env: dict[str, set[str]], monkeypatch: pytest.MonkeyPatch, db_uri: str
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_uri)
    monkeypatch.setenv("ZOF_NEUTRAL_BROWSER_SESSION_KEY", "not-hex")

    with pytest.raises(RuntimeError, match="ZOF_NEUTRAL_BROWSER_SESSION_KEY must be a hex string"):
        _docker_entrypoint().build_app()
    assert "server" not in accounts_server_env


def test_server_secrets_leave_the_environment_and_every_child(
    signing_secrets: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    configured_key = bytes.fromhex(signing_secrets["ZOF_NEUTRAL_BROWSER_SESSION_KEY"])
    monkeypatch.setenv("ZOF_NEUTRAL_AUTH_PROVIDER", "accounts")
    monkeypatch.setenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", "http://localhost:8000")

    create_server_auth_provider()

    assert not SERVER_SIGNING_SECRET_ENV_VARS & set(os.environ)
    assert browser_session_key.current() == configured_key
    assert not SERVER_SIGNING_SECRET_ENV_VARS & _child_environment()


def test_child_environment_filters_strip_signing_secrets(signing_secrets: dict[str, str]) -> None:
    assert not SERVER_SIGNING_SECRET_ENV_VARS & set(strip_runner_auth_secrets(os.environ))
    pane = terminal_pane_environment(inherit_env=True, env={}, env_unset=(), sandbox_policy=None)
    assert not SERVER_SIGNING_SECRET_ENV_VARS & set(pane)


def test_plane_children_receive_the_browser_key_over_a_pipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = os.urandom(32)
    parent_read, parent_write = os.pipe()
    monkeypatch.setenv(supervisor.TOKEN, "plane-token")
    monkeypatch.setenv(supervisor.INTERNAL_SOCKET, "session.sock")
    monkeypatch.setenv(supervisor.PROJECT_SOCKET, "project.sock")
    monkeypatch.setenv(supervisor.PARENT_FD, str(parent_read))
    monkeypatch.setenv(supervisor.BROWSER_KEY_FD, str(supervisor._browser_key_pipe(key)))
    try:
        transport = supervisor.consume_child_transport(supervised=True)
    finally:
        os.close(parent_read)
        os.close(parent_write)

    assert transport is not None
    assert transport.browser_session_key == key
    assert supervisor.BROWSER_KEY_FD not in os.environ


@pytest.mark.parametrize(
    ("value", "message"), [("ab" * 16, "at least 32 bytes"), ("zz" * 32, "hex string")]
)
def test_malformed_browser_key_stops_server_startup(
    monkeypatch: pytest.MonkeyPatch, value: str, message: str
) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_BROWSER_SESSION_KEY", value)
    with pytest.raises(RuntimeError, match=message):
        create_server_auth_provider()
