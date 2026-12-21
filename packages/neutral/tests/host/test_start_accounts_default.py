"""Plain `zof-neutral start` turns accounts on, except in a folder used without them."""

from __future__ import annotations

import os
from pathlib import Path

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


def _single_user_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    (path / "chat.db").write_bytes(b"")


def _accounts_dir(path: Path) -> None:
    _single_user_dir(path)
    (path / "accounts-cookie-secret").write_text("x\n")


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


def test_external_database_without_accounts_counts_as_used(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_DATABASE_URI", "sqlite:////nowhere/chat.db")
    enabled, _ = _start(monkeypatch)
    assert not enabled


@pytest.mark.parametrize(
    ("folder", "env", "args", "expected"),
    [
        pytest.param("fresh", "", ["--no-accounts"], "0", id="no-accounts-flag"),
        pytest.param("accounts", "", ["--no-accounts"], "0", id="no-accounts-flag-explicit-off"),
        pytest.param("single", "", ["--accounts"], "1", id="accounts-flag"),
        pytest.param("fresh", "0", [], "0", id="env-off-beats-default"),
        pytest.param("single", "1", [], "1", id="env-on-beats-stored"),
        pytest.param("accounts", "0", [], "0", id="env-off-beats-stored"),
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
