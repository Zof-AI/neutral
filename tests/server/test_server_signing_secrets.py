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

_PACKAGE = Path(__file__).resolve().parents[2] / "zof_neutral"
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


def test_server_command_removes_secrets_right_after_reading_auth() -> None:
    tree = ast.parse((_PACKAGE / "cli.py").read_text(encoding="utf-8"))
    found = False
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for index, statement in enumerate(body):
            if (
                isinstance(statement, ast.Assign)
                and isinstance(statement.value, ast.Call)
                and getattr(statement.value.func, "id", None) == "create_auth_provider"
            ):
                following = [ast.unparse(item) for item in body[index + 1 : index + 3]]
                assert "take_server_secrets_from_environment()" in following, following
                found = True
    assert found


def test_server_secrets_leave_the_environment_and_every_child(
    signing_secrets: dict[str, str],
) -> None:
    configured_key = bytes.fromhex(signing_secrets["ZOF_NEUTRAL_BROWSER_SESSION_KEY"])

    browser_session_key.take_server_secrets_from_environment()

    assert not SERVER_SIGNING_SECRET_ENV_VARS & set(os.environ)
    assert browser_session_key.current() == configured_key
    child = subprocess.run(
        [sys.executable, "-c", "import os; print('\\n'.join(os.environ))"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert not SERVER_SIGNING_SECRET_ENV_VARS & set(child.stdout.split())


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


def test_configured_browser_key_must_be_long_hex(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_BROWSER_SESSION_KEY", "ab" * 16)
    with pytest.raises(RuntimeError, match="at least 32 bytes"):
        browser_session_key.current()
