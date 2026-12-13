"""Helpers for Zof Neutral-prefixed credential environment variables."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping

ZOF_NEUTRAL_ENV_PREFIX = "ZOF_NEUTRAL_"

#: The Control Plane bearers only the Neutral server process reads: the shared token and this
#: server's own instance credential. Never forwarded to a host, runner, harness or sandbox.
CONTROL_PLANE_TOKEN_ENV = "ZOF_CONTROL_PLANE_TOKEN"
INSTANCE_CREDENTIAL_ENV = "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL"
SERVER_ONLY_CREDENTIAL_ENV_VARS = frozenset({CONTROL_PLANE_TOKEN_ENV, INSTANCE_CREDENTIAL_ENV})
#: The Control Plane's instance credential shape: ``zni_`` and 43 base64url characters.
INSTANCE_CREDENTIAL = re.compile(r"zni_[A-Za-z0-9_-]{43}")
INSTANCE_CREDENTIAL_PREFIX = "zni_"


def is_server_only_credential(name: str, value: str) -> bool:
    """Whether *name*/*value* carries a Control Plane bearer that must stay in the server.

    A value that starts with ``zni_`` counts even when it is too short to be a credential: a
    mistyped credential is still a secret.
    """
    return (
        name in SERVER_ONLY_CREDENTIAL_ENV_VARS
        or value.lstrip().startswith(INSTANCE_CREDENTIAL_PREFIX)
        or INSTANCE_CREDENTIAL.search(value) is not None
    )


_ENV_REF_RE = re.compile(r"(?<!\$)\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")


def zof_neutral_prefixed_env_name(name: str) -> str:
    """Return the Zof Neutral-prefixed alias for *name*.

    :param name: Environment variable name, e.g. ``"ANTHROPIC_API_KEY"``.
    :returns: ``"ZOF_NEUTRAL_ANTHROPIC_API_KEY"`` unless *name* is already
        Zof Neutral-prefixed.
    """
    return name if name.startswith(ZOF_NEUTRAL_ENV_PREFIX) else f"{ZOF_NEUTRAL_ENV_PREFIX}{name}"


def env_names_with_zof_neutral_prefix(name: str) -> tuple[str, ...]:
    """Return the canonical env var name plus its Zof Neutral-prefixed alias.

    The canonical name stays first so existing deployments keep precedence
    when both names are set.

    :param name: Environment variable name, e.g. ``"OPENAI_API_KEY"``.
    :returns: Candidate names in resolution order.
    """
    prefixed = zof_neutral_prefixed_env_name(name)
    if prefixed == name:
        return (name,)
    return (name, prefixed)


def getenv_with_zof_neutral_prefix(
    name: str, environ: Mapping[str, str] | None = None
) -> tuple[str, str] | None:
    """Read *name*, falling back to ``ZOF_NEUTRAL_<name>`` when unset.

    :param name: Canonical environment variable name.
    :param environ: Optional environment mapping; defaults to ``os.environ``.
    :returns: ``(actual_name, value)`` for the first set candidate, or
        ``None`` when neither exists.
    """
    env = os.environ if environ is None else environ
    for candidate in env_names_with_zof_neutral_prefix(name):
        value = env.get(candidate)
        if value is not None:
            return candidate, value
    return None


def getenv_nonempty_with_zof_neutral_prefix(
    name: str, environ: Mapping[str, str] | None = None
) -> tuple[str, str] | None:
    """Read a non-empty env var with ``ZOF_NEUTRAL_`` fallback.

    :param name: Canonical environment variable name.
    :param environ: Optional environment mapping; defaults to ``os.environ``.
    :returns: ``(actual_name, value)`` for the first non-empty candidate, or
        ``None`` when neither candidate has a non-blank value.
    """
    env = os.environ if environ is None else environ
    for candidate in env_names_with_zof_neutral_prefix(name):
        value = env.get(candidate)
        if value is not None and value.strip():
            return candidate, value
    return None


def expand_envvars_with_zof_neutral_prefix(value: str) -> str:
    """Expand ``$VAR`` references with ``ZOF_NEUTRAL_VAR`` fallback.

    This mirrors ``os.path.expandvars`` for credential paths that already
    support ``$VAR`` references, with one extra rule: if ``VAR`` is unset but
    ``ZOF_NEUTRAL_VAR`` is set, the prefixed value is used. Unresolved references
    are left intact so the caller's existing unresolved-var check can produce
    its normal error.

    :param value: String that may contain shell-style env references.
    :returns: Expanded string.
    """

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1) or match.group(2)
        resolved = getenv_with_zof_neutral_prefix(name)
        return resolved[1] if resolved is not None else match.group(0)

    return _ENV_REF_RE.sub(_replace, value)


def static_printf_secret(command: str | None) -> str | None:
    """Return the literal key iff *command* is Zof Neutral's static-key helper form.

    Only an exact ``printf %s <shlex.quote(key)>`` round-trip is recognized,
    so a user-supplied command that merely *looks* similar (e.g.
    ``printf %s "$TOKEN"``, which a shell would expand, or anything with
    trailing shell syntax) is never treated as a static key.

    :param command: An auth command, e.g. ``"printf %s sk-dummy"``.
    :returns: The literal key, or ``None`` when *command* is not that form.
    """
    if not command or not command.startswith("printf %s "):
        return None
    try:
        parts = shlex.split(command, posix=True)
    except ValueError:
        return None
    if len(parts) != 3 or parts[0] != "printf" or parts[1] != "%s" or not parts[2]:
        return None
    secret = parts[2]
    if command != f"printf %s {shlex.quote(secret)}":
        return None
    return secret
