"""Tells the server when an agent's commands aren't checked where this runner runs it."""

from __future__ import annotations

import logging
import os
import urllib.parse

import httpx

from zof_neutral.util.command_check import (
    HOOK_LABEL_KEY,
    HOOK_REASON_LABEL_KEY,
    HookState,
    hook_label,
)

_logger = logging.getLogger(__name__)

# Below the longest label value a session may have.
_MAX_REASON_LENGTH = 250


def sdk_hook_state(harness: str) -> HookState | None:
    """
    How the hook that checks *harness*'s commands first works on this machine.

    :returns: ``None`` for a harness whose hook doesn't depend on where it runs.
    """
    has_server_url = bool(os.environ.get("RUNNER_SERVER_URL"))
    if harness == "hermes":
        return HookState.ON if has_server_url else HookState.OFF
    if harness == "codex":
        from zof_neutral.inner.codex_policy_gate import gate_supported

        return HookState.ON if gate_supported() else HookState.OFF
    if harness != "cursor":
        return None
    from zof_neutral.inner.cursor_executor import _policy_gate_supported

    if _policy_gate_supported():
        return HookState.ON
    # Elsewhere its hook asks the server, and isn't set to block when it can't run.
    return HookState.CAN_FAIL if has_server_url else HookState.OFF


def codex_hook_state(disabled_reason: str | None) -> HookState:
    """Read the hook state off a Codex app server's ``policy_hook_disabled_reason``."""
    return HookState.ON if disabled_reason is None else HookState.OFF


async def report_hook_state(
    client: httpx.AsyncClient | None,
    session_id: str,
    harness: str,
    state: HookState,
    *,
    reason: str | None = None,
    recorded: str | None = None,
) -> bool:
    """
    Record on the session how *harness*'s hook works, for the notice people see.

    :param reason: Why it is off and what to do, e.g. ``"Upgrade Codex."``.
    :param recorded: The session's hook label now, ``""`` when it has none, so that a working
        hook isn't reported each time. ``None`` when that isn't known.
    :returns: Whether the server has it. A failure never stops the session.
    """
    if state is HookState.ON and recorded == "":
        return True
    if client is None:
        return False
    labels = {
        HOOK_LABEL_KEY: hook_label(harness, state),
        HOOK_REASON_LABEL_KEY: (reason or "")[:_MAX_REASON_LENGTH],
    }
    try:
        response = await client.patch(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
            json={"labels": labels},
            timeout=10.0,
        )
        response.raise_for_status()
    except (httpx.HTTPError, ConnectionError) as exc:
        _logger.warning("Could not record the policy hook state of %s: %s", session_id, exc)
        return False
    return True
