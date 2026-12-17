"""How to spell a ``zof-neutral`` command back to the user.

When a deployment wraps the CLI (e.g. ``acme zof-neutral``) it sets
``ZOF_NEUTRAL_WRAPPER_COMMAND`` and refuses naked ``zof-neutral`` calls (see the
wrapper guard in :mod:`zof_neutral.cli`). Followup hints that tell the user to run
a command must then name the wrapper (``acme zof-neutral stop``) rather than the
naked binary (``zof-neutral stop``), or they suggest exactly the command the guard
rejects. :func:`cli_invocation` centralizes that spelling: hints interpolate it
in place of the leading ``zof-neutral``/``zof-neutral`` token so every one honors the
configured wrapper.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

# Zof Neutral's CLI name.
DEFAULT_CLI_NAME = "zof-neutral"
WRAPPER_COMMAND_ENV = "ZOF_NEUTRAL_WRAPPER_COMMAND"


def cli_invocation(*, name: str = DEFAULT_CLI_NAME, env: Mapping[str, str] | None = None) -> str:
    """Return the token that invokes the CLI: the configured wrapper, else ``name``.

    ``name`` is the naked binary the hint would otherwise use (``zof-neutral`` or
    its ``zof-neutral`` alias); it is kept verbatim when no wrapper is configured, so a
    hint reads ``zof-neutral stop`` normally and ``acme zof-neutral stop`` when
    ``ZOF_NEUTRAL_WRAPPER_COMMAND=acme zof-neutral``.
    """
    if env is None:
        env = os.environ
    return (env.get(WRAPPER_COMMAND_ENV) or "").strip() or name


def typed_cli_command(*, env: Mapping[str, str] | None = None) -> str:
    """Return the command for someone to copy, as ``uv run zof-neutral`` under ``uv run``.

    From a source checkout the bare name isn't on PATH, so a copied command would fail.
    """
    if env is None:
        env = os.environ
    command = cli_invocation(env=env)
    if command == DEFAULT_CLI_NAME and env.get("UV_RUN_RECURSION_DEPTH"):
        return f"uv run {command}"
    return command
