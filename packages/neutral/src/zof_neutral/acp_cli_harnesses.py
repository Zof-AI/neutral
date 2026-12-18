"""Declarative catalog of builtin ACP CLI harnesses.

One row here is one first-class harness backed by a vendor CLI that speaks the
Agent Client Protocol on stdio (the ``goose acp`` / ``qwen --acp`` family).
Rows are pure data; every registration a row needs derives from this table:

- registry entries (validity, module routing, aliases, picker label,
  capabilities, install spec, install keys): ``zof_neutral/harness_plugins.py``
- readiness: the generic install-key gate in
  ``zof_neutral/onboarding/harness_readiness.py`` (binary on PATH)
- setup steps and one-click installability:
  ``zof_neutral/onboarding/harness_install.py``
- spawn env: :func:`zof_neutral.runtime.workflow._build_acp_cli_spawn_env`
- dispatch: ``_build_spawn_env_from_spec`` in ``zof_neutral/runner/app.py``
- live e2e matrix exclusion:
  ``tests/e2e/zof_neutral/test_run_harness_without_agent_e2e.py``

Every row runs through the shared generic wrap
(``zof_neutral/inner/acp_harness.py``) and :class:`~zof_neutral.inner.acp_executor.
AcpExecutor` — the same code path a user-configured ``acp:<slug>`` agent uses.
To promote a new ACP-speaking vendor CLI to a builtin harness, add one row and
its docs; do not add a new inner module, registry entries, or a per-harness
spawn-env builder. Rows own their auth and model selection (``OWN_AUTH``): no
Zof Neutral credential or model override is wired, so a ``/model`` pick is
rejected up front rather than silently dropped.

The generic ACP spawn env is deny-by-default. Each row declares the variable
names its CLI needs in ``env_passthrough``. Spec declarations and the host owner's
``ZOF_NEUTRAL_RUNNER_ENV_PASSTHROUGH`` can also grant specific names; unrelated
provider variables stay filtered. Vendors that read stored credentials from
disk (Devin, Grok's OAuth login) need no environment grant.

This module stays import-light (stdlib + :mod:`zof_neutral.harness_install_spec`)
so the registry, onboarding, and runner layers can all read it without cycles.
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass

from zof_neutral.harness_install_spec import HarnessInstallSpec


@dataclass(frozen=True)
class AcpCliHarness:
    """One builtin ACP CLI harness, declared as pure data.

    :param install: Install + auth metadata (display label, binary, optional
        npm package or install hint, vendor login command). The ``binary`` is
        also the readiness gate and the spawn command's argv[0].
    :param args: Argv appended after the binary to start the CLI's ACP stdio
        server, e.g. ``("--acp",)`` or ``("agent", "stdio")``.
    :param aliases: Accepted alternate spellings, canonicalized to the row key.
    :param zof_neutral_mcp: Whether to offer Zof Neutral's MCP server in
        ``session/new``. Some vendor CLIs don't yet support session-scoped
        MCP and ignore ``mcpServers``, configuring MCP out of band instead
        (e.g. jcode reads ``~/.jcode/mcp.json``); set ``False`` for those so
        the server isn't advertised.
    :param env_passthrough: Environment variable *names* the vendor CLI reads
        for its own auth, e.g. ``("XAI_API_KEY",)``. The ACP spawn env is
        deny-by-default, so a key the row's ``auth_hint`` advertises is
        dropped before the CLI starts unless it is named here.
    """

    install: HarnessInstallSpec
    args: tuple[str, ...]
    aliases: tuple[str, ...] = ()
    zof_neutral_mcp: bool = True
    env_passthrough: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        """Picker/display label, e.g. ``"Grok Build"``."""
        return self.install.display

    @property
    def binary(self) -> str:
        """The vendor CLI binary name, e.g. ``"grok"``."""
        return self.install.binary

    @property
    def login_command(self) -> str | None:
        """The vendor login command to show in setup steps, or ``None``."""
        if self.install.login_args is None:
            return None
        return shlex.join([self.binary, *self.install.login_args])


# Keyed by canonical harness id. Keep keys sorted; each row's registrations
# derive from here (see the module docstring for the full list).
ACP_CLI_HARNESSES: dict[str, AcpCliHarness] = {
    "cursor-acp": AcpCliHarness(
        install=HarnessInstallSpec(
            "Cursor (ACP)",
            "cursor-agent",
            None,
            login_args=("login",),
            install_hint="https://cursor.com/docs/cli/installation",
        ),
        args=("acp",),
    ),
    # The legacy devin-acp alias belongs to the native terminal wrapper.
    "devin-stdio": AcpCliHarness(
        install=HarnessInstallSpec(
            "Devin (ACP)",
            "devin",
            None,
            login_args=("auth", "login"),
            install_hint="https://cli.devin.ai/",
        ),
        args=("acp",),
    ),
    # Grok Build (xAI's ``grok`` CLI) drives ``grok agent stdio``. Ships via a
    # curl installer (not npm) and authenticates through its own ``grok login``
    # (xAI OAuth, device-code capable) or ``XAI_API_KEY``; Zof Neutral stores no
    # credential.
    "grok": AcpCliHarness(
        install=HarnessInstallSpec(
            "Grok Build",
            "grok",
            None,
            login_args=("login", "--device-auth"),
            install_hint="curl -fsSL https://x.ai/cli/install.sh | bash",
            auth_hint=(
                "run `grok login --device-auth` (xAI OAuth) or forward XAI_API_KEY "
                "with `ZOF_NEUTRAL_RUNNER_ENV_PASSTHROUGH=XAI_API_KEY`"
            ),
        ),
        args=("agent", "stdio"),
        aliases=("grok-build",),
        env_passthrough=("XAI_API_KEY",),
    ),
    # jcode (https://jcode.sh) drives ``jcode acp``. Ships via a curl
    # installer (not npm) and owns its provider/model config in
    # ``~/.jcode/config.toml``; Zof Neutral stores no credential. Its ACP server
    # ignores ``mcpServers`` in ``session/new`` (session-scoped MCP isn't
    # supported; MCP is configured in ``~/.jcode/mcp.json``), so the Zof Neutral
    # MCP server is not offered.
    "jcode": AcpCliHarness(
        install=HarnessInstallSpec(
            "Jcode",
            "jcode",
            None,
            install_hint="curl -fsSL https://jcode.sh/install | bash",
            auth_hint="configure a provider in ~/.jcode/config.toml",
        ),
        args=("acp",),
        zof_neutral_mcp=False,
    ),
    "kiro-acp": AcpCliHarness(
        install=HarnessInstallSpec(
            "Kiro (ACP)",
            "kiro-cli",
            None,
            login_args=("login",),
            install_hint="https://kiro.dev/docs/cli/installation/",
        ),
        args=("acp",),
    ),
    "opencode-acp": AcpCliHarness(
        install=HarnessInstallSpec(
            "OpenCode (ACP)",
            "opencode",
            None,
            login_args=("auth", "login"),
            install_hint="https://opencode.ai/docs/",
        ),
        args=("acp",),
    ),
}
