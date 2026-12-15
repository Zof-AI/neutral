"""The declarative builtin ACP CLI harness catalog (packages/neutral/src/zof_neutral/acp_cli_harnesses.py).

Two halves:

- Mechanism tests drive a fake catalog row through the shared spawn-env builder
  and the runner dispatch, so the machinery stays covered even while the
  catalog is small.
- Per-row tests parametrize over the real catalog and assert every derived
  registration a row relies on, so adding a row is one dict entry and this
  module proves the wiring end to end.
"""  # noqa: E501

from __future__ import annotations

import dataclasses
import json
import shlex
from pathlib import Path

import pytest

from zof_neutral.acp_cli_harnesses import ACP_CLI_HARNESSES, AcpCliHarness
from zof_neutral.harness_aliases import canonicalize_harness
from zof_neutral.harness_install_spec import HarnessInstallSpec
from zof_neutral.harness_plugins import (
    harness_capabilities,
    harness_install_keys,
    harness_labels,
    harness_modules,
    install_specs,
    valid_harnesses,
)
from zof_neutral.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
from zof_neutral.onboarding.harness_install import ui_setup_steps
from zof_neutral.runtime.workflow import _build_acp_cli_spawn_env
from zof_neutral.spec.types import AgentSpec, ExecutorSpec

_FAKE_ROW = AcpCliHarness(
    install=HarnessInstallSpec(
        "Fake CLI",
        "fakecli",
        None,
        login_args=("login", "--device"),
        install_hint="curl -fsSL https://fake.example/install.sh | bash",
    ),
    args=("agent", "stdio"),
    aliases=("fake-cli",),
)


def _spec(
    harness: str,
    os_env: OSEnvSpec | None = None,
    *,
    permission_mode: str | None = None,
) -> AgentSpec:
    config: dict[str, object] = {"harness": harness}
    if permission_mode is not None:
        config["permission_mode"] = permission_mode
    return AgentSpec(
        spec_version=1,
        name=f"test-{harness}",
        instructions="Test agent.",
        executor=ExecutorSpec(type="zof-neutral", config=config),
        os_env=os_env,
    )


# ---------------------------------------------------------------------------
# Mechanism (fake row)
# ---------------------------------------------------------------------------


def test_spawn_env_forwards_cwd_sandbox_and_quotes_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shared builder forwards session cwd + os_env and shell-quotes argv0.

    These are exactly the fields a hand-rolled thin wrap historically dropped
    (a spec sandbox silently ignored, the session folder falling back to the
    runner workspace), so the catalog path must prove them.
    """
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    monkeypatch.delenv("ZOF_NEUTRAL_FAKECLI_PATH", raising=False)
    # A resolved binary path containing a space must survive the round-trip
    # through the shlex-split command string.
    monkeypatch.setattr(
        "zof_neutral.util.platform.resolve_cli_binary",
        lambda name, **k: "/opt/fake cli/fakecli" if name == "fakecli" else None,
    )
    os_env = OSEnvSpec(
        type="caller_process",
        cwd=None,
        sandbox=OSEnvSandboxSpec(type="omnibox"),
        fork=False,
    )
    env = _build_acp_cli_spawn_env(
        _spec("fakecli", os_env=os_env), harness="fakecli", cwd=Path("/work/space")
    )

    assert shlex.split(env["HARNESS_ACP_COMMAND"]) == [
        "/opt/fake cli/fakecli",
        "agent",
        "stdio",
    ]
    assert env["HARNESS_ACP_NAME"] == "Fake CLI"
    assert env["HARNESS_ACP_CWD"] == "/work/space"
    assert json.loads(env["HARNESS_ACP_OS_ENV"]) == dataclasses.asdict(os_env)
    # Rows own their model selection: no model var may ride along.
    assert "HARNESS_ACP_MODEL" not in env


@pytest.mark.parametrize("row_passthrough", [(), ("TEST_ROW_AUTH",)])
def test_jcode_connect_injects_gateway_env_and_passthrough(
    monkeypatch: pytest.MonkeyPatch,
    row_passthrough: tuple[str, ...],
) -> None:
    """On a managed-connect host (and no explicit spec key), the jcode row's spawn env
    carries the broker bearer + JCODE_HOME + runtime dir and names ALL THREE in
    HARNESS_ACP_ENV_PASSTHROUGH — mandatory, since the ACP wrap forwards only
    passthrough-named vars to the jcode subprocess."""
    monkeypatch.setattr(
        "zof_neutral.host.databricks_credential.api_key_auth_precludes_broker", lambda spec: False
    )
    monkeypatch.setattr(
        "zof_neutral.host.jcode_databricks.connect_jcode_gateway_env",
        lambda **_kw: {
            "JCODE_DBX_TOKEN": "fresh-bearer",
            "JCODE_HOME": "/tmp/jc-home",
            "JCODE_RUNTIME_DIR": "/tmp/jc-home/run",
        },
    )
    monkeypatch.setitem(
        ACP_CLI_HARNESSES,
        "jcode",
        dataclasses.replace(ACP_CLI_HARNESSES["jcode"], env_passthrough=row_passthrough),
    )
    env = _build_acp_cli_spawn_env(_spec("jcode"), harness="jcode", session_id="sess-1")
    assert env["JCODE_DBX_TOKEN"] == "fresh-bearer"
    assert env["JCODE_HOME"] == "/tmp/jc-home"
    assert env["JCODE_RUNTIME_DIR"] == "/tmp/jc-home/run"
    names = set(env["HARNESS_ACP_ENV_PASSTHROUGH"].split(","))
    assert {"JCODE_DBX_TOKEN", "JCODE_HOME", "JCODE_RUNTIME_DIR", *row_passthrough} <= names
    assert ("TEST_ROW_AUTH" in names) == bool(row_passthrough)


def test_jcode_no_connect_is_a_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Off a managed-connect host (connect_jcode_gateway_env returns None), the jcode row's
    spawn env carries no JCODE_* vars and no passthrough — laptop/non-connect untouched."""
    monkeypatch.setattr(
        "zof_neutral.host.databricks_credential.api_key_auth_precludes_broker", lambda spec: False
    )
    monkeypatch.setattr(
        "zof_neutral.host.jcode_databricks.connect_jcode_gateway_env",
        lambda **_kw: None,
    )
    env = _build_acp_cli_spawn_env(_spec("jcode"), harness="jcode", session_id="sess-1")
    assert "JCODE_DBX_TOKEN" not in env
    assert "JCODE_HOME" not in env
    assert "HARNESS_ACP_ENV_PASSTHROUGH" not in env


def test_jcode_explicit_api_key_skips_broker(monkeypatch: pytest.MonkeyPatch) -> None:
    """A jcode agent with its own API key must NOT be rerouted through the owner's
    gateway: when api_key_auth_precludes_broker(spec) is True, the connect helper is
    never consulted and no JCODE_* vars are injected."""
    called = False

    def _should_not_run(**_kw):
        nonlocal called
        called = True
        return {"JCODE_DBX_TOKEN": "x", "JCODE_HOME": "/y", "JCODE_RUNTIME_DIR": "/y/run"}

    monkeypatch.setattr(
        "zof_neutral.host.databricks_credential.api_key_auth_precludes_broker", lambda spec: True
    )
    monkeypatch.setattr(
        "zof_neutral.host.jcode_databricks.connect_jcode_gateway_env", _should_not_run
    )
    env = _build_acp_cli_spawn_env(_spec("jcode"), harness="jcode", session_id="sess-1")
    assert called is False
    assert "JCODE_DBX_TOKEN" not in env
    assert "HARNESS_ACP_ENV_PASSTHROUGH" not in env


def test_spawn_env_honors_path_override_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    monkeypatch.setenv("ZOF_NEUTRAL_FAKECLI_PATH", "/custom/fakecli")
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert shlex.split(env["HARNESS_ACP_COMMAND"])[0] == "/custom/fakecli"
    # No session cwd and no os_env on the spec: neither var may be emitted, so
    # the wrap falls back to ZOF_NEUTRAL_RUNNER_WORKSPACE / its own default.
    assert "HARNESS_ACP_CWD" not in env
    assert "HARNESS_ACP_OS_ENV" not in env


def test_runner_dispatch_routes_catalog_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """_build_spawn_env_from_spec picks up any catalog row without new wiring."""
    from zof_neutral.runner.app import _build_spawn_env_from_spec

    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    monkeypatch.delenv("ZOF_NEUTRAL_FAKECLI_PATH", raising=False)
    env = _build_spawn_env_from_spec(_spec("fakecli"), "fakecli")
    assert env is not None
    assert env["HARNESS_ACP_NAME"] == "Fake CLI"
    assert shlex.split(env["HARNESS_ACP_COMMAND"])[-2:] == ["agent", "stdio"]


def test_fake_row_login_command() -> None:
    assert _FAKE_ROW.login_command == "fakecli login --device"
    assert _FAKE_ROW.label == "Fake CLI"
    assert _FAKE_ROW.binary == "fakecli"


def test_spawn_env_mirrors_row_zof_neutral_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows that opt out of MCP injection must propagate that to the wrap.

    A vendor CLI that rejects ``session/new`` mcpServers (jcode) fails every
    session if the Zof Neutral MCP server is advertised, so the row flag has to
    reach ``HARNESS_ACP_ZOF_NEUTRAL_MCP`` rather than relying on the wrap's
    default-on.
    """
    no_mcp_row = dataclasses.replace(_FAKE_ROW, zof_neutral_mcp=False)
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", no_mcp_row)
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert env["HARNESS_ACP_ZOF_NEUTRAL_MCP"] == "0"

    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert env["HARNESS_ACP_ZOF_NEUTRAL_MCP"] == "1"


def test_spawn_env_names_a_row_auth_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row's own auth variable must be named for the deny-by-default spawn env.

    The wrap forwards only passthrough-named vars, so a vendor CLI that
    authenticates from its own key starts unauthenticated when the row's
    variable is left out, even though the setup hint told the user to set it.
    """
    keyed_row = dataclasses.replace(_FAKE_ROW, env_passthrough=("FAKE_API_KEY",))
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", keyed_row)
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert env["HARNESS_ACP_ENV_PASSTHROUGH"] == "FAKE_API_KEY"

    # A row declaring none leaves the var unset rather than naming an empty
    # list, so the wrap keeps its own default.
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    env = _build_acp_cli_spawn_env(_spec("fakecli"), harness="fakecli")
    assert "HARNESS_ACP_ENV_PASSTHROUGH" not in env


def test_grok_row_passes_through_its_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real Grok row must forward the key its auth hint advertises.

    ``XAI_API_KEY`` is the documented API-key path for Grok Build, and an
    API-key-only user has no OAuth login to fall back on.
    """
    row = ACP_CLI_HARNESSES["grok"]
    assert "XAI_API_KEY" in row.install.auth_hint
    env = _build_acp_cli_spawn_env(_spec("grok"), harness="grok")
    assert "XAI_API_KEY" in env["HARNESS_ACP_ENV_PASSTHROUGH"].split(",")

    from zof_neutral.inner.acp_executor import AcpExecutor
    from zof_neutral.inner.acp_harness import _build_acp_executor

    for name in (
        "ZOF_NEUTRAL_RUNNER_ENV_PASSTHROUGH",
        "HARNESS_ACP_OS_ENV",
        "HARNESS_ACP_ENV_UNSET",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("XAI_API_KEY", "example-xai-value")
    monkeypatch.setenv("UNRELATED_API_KEY", "example-unrelated-value")
    executor = _build_acp_executor()
    assert isinstance(executor, AcpExecutor)
    child_env = executor._build_spawn_env()
    assert child_env.get("XAI_API_KEY") == "example-xai-value"
    assert "UNRELATED_API_KEY" not in child_env


# ---------------------------------------------------------------------------
# Per-row registration (parametrized over the real catalog)
# ---------------------------------------------------------------------------


# Rows whose vendor behavior earns their own thin wrap, which injects an
# AcpExtension into the same shared ACP executor. Listing one here is deliberate:
# it declares that the row no longer runs the shared wrap and may declare
# capabilities the generic profile does not. Empty since Devin's ACP row was
# replaced by the native wrap; the check stays for the next vendor row.
_VENDOR_WRAPS: dict[str, str] = {}


@pytest.mark.parametrize("name", sorted(ACP_CLI_HARNESSES))
def test_catalog_row_is_fully_registered(name: str) -> None:
    """One catalog row must yield every registration a harness needs."""
    row = ACP_CLI_HARNESSES[name]

    assert name in valid_harnesses()
    assert harness_labels()[name] == row.label
    assert harness_modules()[name] == _VENDOR_WRAPS.get(name, "zof_neutral.inner.acp_harness")

    caps = harness_capabilities()
    if name in _VENDOR_WRAPS:
        # A vendor wrap injects an AcpExtension, so the row may declare more than
        # the generic profile — but only on the axes that extension implements.
        # Normalizing those back must reproduce "acp" exactly, so a vendor cannot
        # quietly diverge on resume, auth, effort, or anything else.
        assert caps[name].subagents is True, name
        assert dataclasses.replace(caps[name], subagents=caps["acp"].subagents) == caps["acp"]
    else:
        # Same declared profile as the generic "acp" harness they run through.
        assert caps[name] == caps["acp"]
    assert install_specs()[name] == row.install
    for spelling in (name, *row.aliases):
        assert harness_install_keys()[spelling] == name
    for alias in row.aliases:
        assert canonicalize_harness(alias) == name
    # The setup checklist must exist, and rows with a vendor login must show it.
    steps = ui_setup_steps(name)
    assert steps
    if row.login_command is not None and row.install.package is not None:
        assert any(step.command == row.login_command for step in steps)
    # `zof-neutral setup` renders a row per catalog entry and needs somewhere to point a
    # user who hasn't installed the CLI. Without one the row would say "Not
    # installed" with no way to fix it.
    assert row.install.install_hint or row.install.package


@pytest.mark.parametrize("name", sorted(ACP_CLI_HARNESSES))
def test_catalog_row_spawn_env_builds(name: str) -> None:
    """The shared builder produces a launchable command for every real row."""
    row = ACP_CLI_HARNESSES[name]
    env = _build_acp_cli_spawn_env(_spec(name), harness=name)
    argv = shlex.split(env["HARNESS_ACP_COMMAND"])
    assert argv[0], "argv[0] must resolve to a non-empty binary"
    if row.args:
        assert argv[-len(row.args) :] == list(row.args)
    assert env["HARNESS_ACP_NAME"] == row.label
    assert env["HARNESS_ACP_ZOF_NEUTRAL_MCP"] == ("1" if row.zof_neutral_mcp else "0")


# ---------------------------------------------------------------------------
# `zof-neutral setup` drill-in
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(ACP_CLI_HARNESSES))
def test_setup_drill_in_names_install_and_login(
    name: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Selecting a builtin ACP row in ``zof-neutral setup`` names how to install and sign in.

    These rows own their auth and install out-of-band, so the drill-in is the only
    place a user learns the two commands. Without it the row is a dead end — which
    is what shipped before: ``grok`` was addressable via ``--harness grok`` but
    absent from setup entirely, making a builtin *less* discoverable than a
    user-configured ``acp:`` entry.

    **What breaks if this fails**: a user picks the harness in setup and is told
    nothing about how to make it work.
    """
    from zof_neutral import cli_config

    row = ACP_CLI_HARNESSES[name]
    # Force the "not installed" branch so the install hint has to be shown.
    monkeypatch.setattr("zof_neutral.util.platform.resolve_cli_binary", lambda _binary: None)
    cli_config._show_acp_cli_harness(name)

    out = capsys.readouterr().out
    assert row.label in out
    assert (row.install.install_hint or row.binary) in out
    if row.login_command:
        assert row.login_command in out
    # Tells the user how to actually launch it.
    assert f"--harness {name}" in out


def test_setup_drill_in_ignores_unknown_row() -> None:
    """A stale key (concurrent config change) must not raise."""
    from zof_neutral import cli_config

    cli_config._show_acp_cli_harness("definitely-not-a-row")


def test_spawn_env_forwards_permission_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """A builtin row honors ``permission_mode`` too, not just configured agents.

    Devin and Grok Build are builtin rows, so they take this builder rather than
    ``_build_acp_spawn_env``. Missing it here would leave the option working for
    a self-registered ``acp:devin`` but silently inert for the builtin ``devin-acp``
    the picker offers.
    """
    monkeypatch.setitem(ACP_CLI_HARNESSES, "fakecli", _FAKE_ROW)
    monkeypatch.setattr(
        "zof_neutral.util.platform.resolve_cli_binary", lambda _b, **k: "/usr/bin/fakecli"
    )

    env = _build_acp_cli_spawn_env(
        _spec("fakecli", permission_mode="bypassPermissions"), harness="fakecli"
    )
    assert env["HARNESS_ACP_PERMISSION_MODE"] == "bypassPermissions"
    # Absent -> unset, so the wrap keeps its prompting default.
    assert "HARNESS_ACP_PERMISSION_MODE" not in _build_acp_cli_spawn_env(
        _spec("fakecli"), harness="fakecli"
    )


# ---------------------------------------------------------------------------
# jcode managed-connect support
# ---------------------------------------------------------------------------
