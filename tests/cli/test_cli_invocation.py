"""Tests for :mod:`zof_neutral.cli_invocation`.

Followup hints must name the configured wrapper (``acme neutral stop``) when
``ZOF_NEUTRAL_WRAPPER_COMMAND`` is set, and fall back to the naked binary token
otherwise so default output is unchanged.
"""

from __future__ import annotations

import pytest

from zof_neutral.cli_invocation import (
    DEFAULT_CLI_NAME,
    WRAPPER_COMMAND_ENV,
    cli_invocation,
    typed_cli_command,
)


def test_defaults_to_zof_neutral_when_wrapper_unset() -> None:
    assert cli_invocation(env={}) == "zof-neutral"
    assert DEFAULT_CLI_NAME == "zof-neutral"


def test_preserves_zof_neutral_alias_when_wrapper_unset() -> None:
    # A hint that spells the short ``zof-neutral`` alias keeps it verbatim.
    assert cli_invocation(name="zof-neutral", env={}) == "zof-neutral"


def test_wrapper_command_overrides_both_names() -> None:
    env = {WRAPPER_COMMAND_ENV: "acme neutral"}
    assert cli_invocation(env=env) == "acme neutral"
    assert cli_invocation(name="zof-neutral", env=env) == "acme neutral"


def test_blank_wrapper_command_is_ignored() -> None:
    assert cli_invocation(env={WRAPPER_COMMAND_ENV: "   "}) == "zof-neutral"
    assert cli_invocation(env={WRAPPER_COMMAND_ENV: ""}) == "zof-neutral"


def test_wrapper_command_is_stripped() -> None:
    assert cli_invocation(env={WRAPPER_COMMAND_ENV: "  acme neutral  "}) == "acme neutral"


def test_reads_process_environment_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(WRAPPER_COMMAND_ENV, "acme neutral")
    assert cli_invocation() == "acme neutral"
    monkeypatch.delenv(WRAPPER_COMMAND_ENV, raising=False)
    assert cli_invocation() == "zof-neutral"


def test_rendered_hint_names_the_wrapper() -> None:
    env = {WRAPPER_COMMAND_ENV: "acme neutral"}
    assert f"Run `{cli_invocation(env=env)} stop`" == "Run `acme neutral stop`"
    assert f"Run `{cli_invocation(env={})} stop`" == "Run `zof-neutral stop`"


def test_a_copied_command_names_uv_run_only_under_uv_run() -> None:
    under_uv = {"UV_RUN_RECURSION_DEPTH": "1"}
    assert typed_cli_command(env={}) == "zof-neutral"
    assert typed_cli_command(env=under_uv) == "uv run zof-neutral"
    assert typed_cli_command(env={**under_uv, WRAPPER_COMMAND_ENV: "acme cli"}) == "acme cli"


def test_zof_neutral_entry_point_resolves_to_cli_main() -> None:
    # `zof-neutral` is the only console script.
    import tomllib
    from pathlib import Path

    pyproject = Path(__file__).resolve().parents[2] / "pyproject.toml"
    scripts = tomllib.loads(pyproject.read_text())["project"]["scripts"]
    assert scripts == {"zof-neutral": "zof_neutral.cli:main"}


def test_version_and_help_name_zof_neutral() -> None:
    from click.testing import CliRunner

    from zof_neutral.cli import _format_version, cli

    assert _format_version().startswith("zof-neutral ")
    assert "Zof Neutral CLI." in CliRunner().invoke(cli, ["--help"]).output


def test_install_ledger_knows_the_zof_neutral_script() -> None:
    from zof_neutral.install_ledger import CONSOLE_SCRIPTS

    assert CONSOLE_SCRIPTS == ["zof-neutral"]
