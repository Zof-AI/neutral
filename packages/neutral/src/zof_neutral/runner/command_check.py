"""Tells the server when an agent's commands aren't checked where this runner runs it."""

from __future__ import annotations

import logging
import os
import urllib.parse

import httpx

from zof_neutral.util.command_check import HOOK_OFF_LABEL_KEY

_logger = logging.getLogger(__name__)


def sdk_hook_off(harness: str) -> bool | None:
    """
    Whether *harness* runs without the hook that checks its commands first.

    :returns: ``None`` for a harness whose hook doesn't depend on where it runs.
    """
    if harness not in ("cursor", "hermes"):
        return None
    if not os.environ.get("RUNNER_SERVER_URL"):
        return True
    if harness == "hermes":
        return False
    from zof_neutral.inner.cursor_executor import _policy_gate_supported

    return not _policy_gate_supported()


async def report_hook_state(
    client: httpx.AsyncClient | None,
    session_id: str,
    harness: str,
    *,
    off: bool,
    recorded: str | None = None,
) -> bool:
    """
    Record on the session whether *harness*'s hook is off, for the notice people see.

    :param recorded: What the session's label says now, ``""`` when it has none, so an
        unchanged state isn't sent again. ``None`` when that isn't known.
    :returns: Whether the server has it. A failure never stops the session.
    """
    label = harness if off else ""
    if label == recorded:
        return True
    if client is None:
        return False
    try:
        response = await client.patch(
            f"/v1/sessions/{urllib.parse.quote(session_id, safe='')}",
            json={"labels": {HOOK_OFF_LABEL_KEY: label}},
            timeout=10.0,
        )
        response.raise_for_status()
    except (httpx.HTTPError, ConnectionError) as exc:
        _logger.warning("Could not record the policy hook state of %s: %s", session_id, exc)
        return False
    return True
