"""Plain `zof-neutral start` turns accounts on, except in a folder used without them."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from zof_neutral.cli import cli
from zof_neutral.host import local_server

_ENABLED = "ZOF_NEUTRAL_AUTH_ENABLED"


@pytest.fixture()
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An unpinned auth environment over an empty data folder."""
    path = tmp_path / "data"
    monkeypatch.setenv("ZOF_NEUTRAL_DATA_DIR", str(path))
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("ZOF_NEUTRAL_AUTH_PROVIDER", raising=False)
    monkeypatch.delenv("ZOF_NEUTRAL_DATABASE_URI", raising=False)
    # Empty means unset, and registering the key restores it after the test.
    monkeypatch.setenv(_ENABLED, "")
    return path


_USERS = (
    "CREATE TABLE users (workspace_id INTEGER, id TEXT, is_admin BOOLEAN, deleted_at INTEGER,"
    " password_hash TEXT, created_at INTEGER, last_login_at INTEGER, account_generation TEXT)"
)


def _db(path: Path, *rows: tuple[str, str | None, int | None, int | None]) -> Path:
    """A users table holding *rows* of (id, password_hash, created_at, deleted_at)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute(_USERS)
        conn.executemany(
            "INSERT INTO users (workspace_id, id, is_admin, password_hash, created_at, deleted_at)"
            " VALUES (0, ?, 0, ?, ?, ?)",
            rows,
        )
    conn.close()
    return path


def _single_user_dir(path: Path) -> None:
    """Used single-user: the header-mode ``local`` row has no password or creation time."""
    _db(path / "chat.db", ("local", None, None, None))


def _accounts_dir(path: Path, accounts: int = 1) -> None:
    """Has accounts, with no cookie secret file: it may come from the env or be lost."""
    _db(
        path / "chat.db",
        ("local", None, None, None),
        *((f"member{i}", "hash", 1, None) for i in range(accounts)),
    )


def _start(monkeypatch: pytest.MonkeyPatch, *args: str) -> tuple[str | None, str]:
    """Run `start` with the host spawn stubbed; return the auth switch it left and its output."""
    seen: list[str | None] = []
    monkeypatch.setattr(
        "zof_neutral.cli._run_background_host",
        lambda server, **kwargs: seen.append(os.environ.get(_ENABLED)),
    )
    result = CliRunner().invoke(cli, ["start", *args])
    assert result.exit_code == 0, result.output
    return seen[0], result.output


@pytest.mark.usefixtures("data_dir")
def test_fresh_data_folder_turns_accounts_on(monkeypatch: pytest.MonkeyPatch) -> None:
    enabled, output = _start(monkeypatch)
    assert enabled == "1"
    assert "--accounts" not in output


def test_data_folder_used_without_accounts_stays_single_user_with_hint(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _single_user_dir(data_dir)
    enabled, output = _start(monkeypatch)
    assert not enabled
    assert "zof-neutral start --accounts" in output
    assert "ZOF_NEUTRAL_AUTH_ENABLED=1" in output


def test_data_folder_with_accounts_keeps_them(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _accounts_dir(data_dir)
    enabled, output = _start(monkeypatch)
    assert enabled == "1"
    assert "--accounts" not in output


def test_accounts_without_a_cookie_secret_file_stay_on(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The secret may come from the env or be lost from a backup; the accounts decide."""
    _accounts_dir(data_dir)
    assert not (data_dir / "accounts-cookie-secret").exists()
    enabled, _ = _start(monkeypatch)
    assert enabled == "1"


def test_only_deleted_accounts_count_as_single_user(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _db(data_dir / "chat.db", ("gone", "hash", 1, 5))
    enabled, _ = _start(monkeypatch)
    assert not enabled


def test_cookie_secret_without_accounts_stays_on(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accounts were turned on but no admin was made yet."""
    _single_user_dir(data_dir)
    (data_dir / "artifacts").mkdir()
    (data_dir / "artifacts" / "accounts-cookie-secret").write_text("x\n")
    enabled, _ = _start(monkeypatch)
    assert enabled == "1"


def test_unreadable_database_keeps_accounts_on(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the accounts can't be counted, never drop sign-in on a guess."""
    data_dir.mkdir(parents=True)
    (data_dir / "chat.db").write_bytes(b"not a database" * 100)
    enabled, _ = _start(monkeypatch)
    assert enabled == "1"


def test_external_database_decides(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    external = data_dir.parent / "elsewhere"
    _accounts_dir(external)
    monkeypatch.setenv("ZOF_NEUTRAL_DATABASE_URI", f"sqlite:///{external / 'chat.db'}")
    enabled, _ = _start(monkeypatch)
    assert enabled == "1"
    monkeypatch.setenv(_ENABLED, "")  # the first start set it in this process
    _single_user_dir(data_dir.parent / "single")
    monkeypatch.setenv(
        "ZOF_NEUTRAL_DATABASE_URI", f"sqlite:///{data_dir.parent / 'single' / 'chat.db'}"
    )
    enabled, _ = _start(monkeypatch)
    assert not enabled


def test_no_accounts_on_a_folder_with_accounts_refuses_without_a_terminal(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _accounts_dir(data_dir, accounts=3)
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    started: list[object] = []
    monkeypatch.setattr("zof_neutral.cli._run_background_host", lambda *a, **k: started.append(a))
    result = CliRunner().invoke(cli, ["start", "--no-accounts"])
    assert result.exit_code != 0
    assert "3 accounts" in result.output
    assert "--yes" in result.output
    assert started == []


@pytest.mark.parametrize(("answer", "runs"), [("n\n", False), ("y\n", True)])
def test_no_accounts_on_a_folder_with_accounts_asks_at_a_terminal(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, answer: str, runs: bool
) -> None:
    _accounts_dir(data_dir, accounts=2)
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: True)
    seen: list[str | None] = []
    monkeypatch.setattr(
        "zof_neutral.cli._run_background_host",
        lambda *a, **k: seen.append(os.environ.get(_ENABLED)),
    )
    result = CliRunner().invoke(cli, ["start", "--no-accounts"], input=answer)
    assert "2 accounts" in result.output
    assert (result.exit_code == 0) is runs, result.output
    assert seen == (["0"] if runs else [])


def test_no_accounts_with_yes_skips_the_question(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _accounts_dir(data_dir)
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    enabled, output = _start(monkeypatch, "--no-accounts", "--yes")
    assert enabled == "0"
    assert "1 account" in output


@pytest.mark.parametrize(
    ("folder", "env", "args", "expected"),
    [
        pytest.param("fresh", "", ["--no-accounts"], "0", id="no-accounts-flag"),
        pytest.param(
            "accounts", "", ["--no-accounts", "--yes"], "0", id="no-accounts-flag-explicit-off"
        ),
        pytest.param("single", "", ["--accounts"], "1", id="accounts-flag"),
        pytest.param("fresh", "0", [], "0", id="env-off-beats-default"),
        pytest.param("single", "1", [], "1", id="env-on-beats-stored"),
        pytest.param("accounts", "0", ["--yes"], "0", id="env-off-beats-stored"),
        pytest.param("fresh", "1", ["--no-accounts"], "0", id="flag-beats-env-on"),
        pytest.param("single", "0", ["--accounts"], "1", id="flag-beats-env-off"),
    ],
)
def test_flag_beats_env_beats_stored_state(
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder: str,
    env: str,
    args: list[str],
    expected: str,
) -> None:
    if folder == "single":
        _single_user_dir(data_dir)
    elif folder == "accounts":
        _accounts_dir(data_dir)
    monkeypatch.setenv(_ENABLED, env)
    enabled, output = _start(monkeypatch, *args)
    assert enabled == expected
    assert "zof-neutral start --accounts" not in output


@pytest.mark.usefixtures("data_dir")
def test_pinned_provider_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_AUTH_PROVIDER", "header")
    enabled, _ = _start(monkeypatch)
    assert not enabled


@pytest.mark.usefixtures("data_dir")
def test_remote_server_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("zof_neutral.cli._resolve_host_server", lambda server: "https://x.example")
    enabled, _ = _start(monkeypatch, "--server", "https://x.example")
    assert not enabled


def test_other_commands_keep_an_accounts_folder_on(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A later `run` must not respawn an accounts server without sign-in."""
    _accounts_dir(data_dir)
    local_server.keep_stored_accounts_on()
    assert os.environ[_ENABLED] == "1"


@pytest.mark.parametrize("folder", ["fresh", "single"])
def test_other_commands_leave_other_folders_alone(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    if folder == "single":
        _single_user_dir(data_dir)
    local_server.keep_stored_accounts_on()
    assert not os.environ.get(_ENABLED)


def test_other_commands_respect_an_explicit_off(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _accounts_dir(data_dir)
    monkeypatch.setenv(_ENABLED, "0")
    local_server.keep_stored_accounts_on()
    assert os.environ[_ENABLED] == "0"


@pytest.mark.parametrize("entry", ["ensure_server", "ensure_daemon"])
def test_local_spawn_paths_apply_stored_accounts(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    class _Applied(Exception):
        pass

    def _raise() -> None:
        raise _Applied

    monkeypatch.setattr(local_server, "keep_stored_accounts_on", _raise)
    with pytest.raises(_Applied):
        if entry == "ensure_server":
            local_server.ensure_local_zof_neutral_server()
        else:
            from zof_neutral.cli import _ensure_host_daemon

            _ensure_host_daemon(None)


@pytest.mark.parametrize("folder", ["accounts", "single"])
def test_server_command_keeps_an_accounts_folder_on(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, folder: str
) -> None:
    """A bare `zof-neutral server` must not boot an accounts folder without sign-in."""
    (_accounts_dir if folder == "accounts" else _single_user_dir)(data_dir)

    class _Stop(Exception):
        pass

    seen: list[str | None] = []

    def _bind_defaults(host: str) -> None:
        seen.append(os.environ.get(_ENABLED))
        raise _Stop

    monkeypatch.setattr("zof_neutral.cli._apply_bind_auth_defaults", _bind_defaults)
    result = CliRunner().invoke(cli, ["server"])
    assert isinstance(result.exception, _Stop), result.output
    assert seen == (["1"] if folder == "accounts" else [""])


def test_server_command_reads_the_config_file_database(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `database_uri` in `-c` config decides too, not only `--database-uri` and the default."""
    elsewhere = tmp_path / "elsewhere"
    _accounts_dir(elsewhere)
    config = tmp_path / "server.yaml"
    config.write_text(f"database_uri: sqlite:///{elsewhere / 'chat.db'}\n")

    class _Stop(Exception):
        pass

    seen: list[str | None] = []

    def _bind_defaults(host: str) -> None:
        seen.append(os.environ.get(_ENABLED))
        raise _Stop

    monkeypatch.setattr("zof_neutral.cli._apply_bind_auth_defaults", _bind_defaults)
    result = CliRunner().invoke(cli, ["server", "-c", str(config)])
    assert isinstance(result.exception, _Stop), result.output
    assert seen == ["1"]


@pytest.mark.parametrize("value", ["0", "false", "no"])
def test_env_off_on_a_folder_with_accounts_refuses_without_a_terminal(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    _accounts_dir(data_dir, accounts=3)
    monkeypatch.setenv(_ENABLED, value)
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    started: list[object] = []
    monkeypatch.setattr("zof_neutral.cli._run_background_host", lambda *a, **k: started.append(a))
    result = CliRunner().invoke(cli, ["start"])
    assert result.exit_code != 0
    assert "3 accounts" in result.output
    assert "ZOF_NEUTRAL_AUTH_ENABLED" in result.output
    assert "--yes" in result.output
    assert started == []


@pytest.mark.parametrize(("answer", "runs"), [("n\n", False), ("y\n", True)])
def test_env_off_on_a_folder_with_accounts_asks_at_a_terminal(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, answer: str, runs: bool
) -> None:
    _accounts_dir(data_dir, accounts=2)
    monkeypatch.setenv(_ENABLED, "0")
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: True)
    seen: list[str | None] = []
    monkeypatch.setattr(
        "zof_neutral.cli._run_background_host",
        lambda *a, **k: seen.append(os.environ.get(_ENABLED)),
    )
    result = CliRunner().invoke(cli, ["start"], input=answer)
    assert "2 accounts" in result.output
    assert (result.exit_code == 0) is runs, result.output
    assert seen == (["0"] if runs else [])


def test_env_off_with_yes_skips_the_question(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _accounts_dir(data_dir)
    monkeypatch.setenv(_ENABLED, "0")
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    enabled, output = _start(monkeypatch, "--yes")
    assert enabled == "0"
    assert "1 account" in output


def test_accounts_flag_overrides_env_off_without_asking(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _accounts_dir(data_dir)
    monkeypatch.setenv(_ENABLED, "0")
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    enabled, output = _start(monkeypatch, "--accounts")
    assert enabled == "1"
    assert "WARNING" not in output


def _refused(monkeypatch: pytest.MonkeyPatch, args: list[str]) -> str:
    """Invoke *args* with no terminal; assert nothing started and return the output."""
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    started: list[object] = []
    for name in ("_run_background_host", "_dispatch_run"):
        monkeypatch.setattr(f"zof_neutral.cli.{name}", lambda *a, **k: started.append(a))
    monkeypatch.setattr(
        "zof_neutral.host.connect.run_host_process", lambda *a, **k: started.append(a)
    )
    result = CliRunner().invoke(cli, args)
    assert result.exit_code != 0, result.output
    assert "--yes" in result.output
    assert started == []
    return result.output


@pytest.mark.parametrize("provider", ["header", "something-else"])
def test_provider_without_sign_in_on_a_folder_with_accounts_is_guarded(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    """The local server always marks itself single-user, so header there means no sign-in."""
    _accounts_dir(data_dir, accounts=2)
    monkeypatch.setenv("ZOF_NEUTRAL_AUTH_PROVIDER", provider)
    output = _refused(monkeypatch, ["start"])
    assert "2 accounts" in output
    assert f"ZOF_NEUTRAL_AUTH_PROVIDER={provider}" in output


@pytest.mark.parametrize("provider", ["accounts", "oidc", "ACCOUNTS"])
def test_provider_with_sign_in_is_not_guarded(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    _accounts_dir(data_dir)
    monkeypatch.setenv("ZOF_NEUTRAL_AUTH_PROVIDER", provider)
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    _, output = _start(monkeypatch)
    assert "WARNING" not in output


def test_header_provider_with_yes_runs(data_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _accounts_dir(data_dir)
    monkeypatch.setenv("ZOF_NEUTRAL_AUTH_PROVIDER", "header")
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    _, output = _start(monkeypatch, "--yes")
    assert "1 account" in output


def test_accounts_flag_conflicts_with_a_provider_without_sign_in(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_AUTH_PROVIDER", "header")
    result = CliRunner().invoke(cli, ["start", "--accounts"])
    assert result.exit_code == 2
    assert "ZOF_NEUTRAL_AUTH_PROVIDER=header" in result.output


@pytest.mark.parametrize("command", [["run"], ["host"], ["host", "--background"]])
@pytest.mark.parametrize(
    ("env", "value"),
    [("ZOF_NEUTRAL_AUTH_ENABLED", "0"), ("ZOF_NEUTRAL_AUTH_PROVIDER", "header")],
)
def test_run_and_host_guard_turning_accounts_off(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, command: list[str], env: str, value: str
) -> None:
    _accounts_dir(data_dir, accounts=4)
    monkeypatch.setenv(env, value)
    output = _refused(monkeypatch, command)
    assert "4 accounts" in output
    assert f"{env}={value}" in output


@pytest.mark.parametrize("command", [["run"], ["host"]])
def test_run_and_host_leave_a_single_user_folder_alone(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, command: list[str]
) -> None:
    _single_user_dir(data_dir)
    monkeypatch.setenv(_ENABLED, "0")
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    monkeypatch.setattr("zof_neutral.cli._dispatch_run", lambda *a, **k: None)
    monkeypatch.setattr("zof_neutral.cli._resolve_first_run_plan", lambda: None)
    monkeypatch.setattr("zof_neutral.host.connect.run_host_process", lambda *a, **k: None)
    monkeypatch.setattr(
        "zof_neutral.cli.ensure_local_zof_neutral_server",
        lambda **k: (_ for _ in ()).throw(click.ClickException("stop here")),
        raising=False,
    )
    result = CliRunner().invoke(cli, command)
    assert "WARNING" not in result.output
    assert "Refusing" not in result.output


def test_host_background_yes_passes_the_guard(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _accounts_dir(data_dir)
    monkeypatch.setenv(_ENABLED, "0")
    monkeypatch.setattr("zof_neutral.cli._stdin_is_tty", lambda: False)
    started: list[object] = []
    monkeypatch.setattr("zof_neutral.cli._run_background_host", lambda *a, **k: started.append(a))
    result = CliRunner().invoke(cli, ["host", "--background", "--yes"])
    assert result.exit_code == 0, result.output
    assert "1 account" in result.output
    assert len(started) == 1
