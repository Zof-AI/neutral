"""Land's one push from a sandbox: the server opens the box's push window for that Land only."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Final

from zof_neutral.inner.git_token_sources import GitTokenUnavailable
from zof_neutral.inner.git_write_window import GitWriteGate, land_ref
from zof_neutral.onboarding.sandboxes.credential_proxy_sessions import (
    PROXIES,
    SandboxCredentialProxies,
)

_logger = logging.getLogger(__name__)

LAND_PUSH_FIX_APP: Final = (
    "Zof can't push the room's work because the Zof Fix app isn't installed on this "
    "repository. An admin can install it, then press Land again."
)
LAND_PUSH_NO_PERMISSION: Final = (
    "Zof can't push the room's work because the Zof Fix app has no write access to this "
    "repository. An admin can grant it, then press Land again."
)
LAND_PUSH_APP_SUSPENDED: Final = (
    "Zof can't push the room's work because Zof's GitHub app on this repository is "
    "suspended. An admin can turn it back on, then press Land again."
)
LAND_PUSH_RATE_LIMITED: Final = (
    "Zof pushed work for this workspace too often just now. Wait a few minutes, then press "
    "Land again."
)
LAND_PUSH_NOT_CONNECTED: Final = (
    "This repository isn't connected to Zof, so Zof can't push the room's work."
)
LAND_PUSH_NOT_AVAILABLE: Final = (
    "This server's Zof connection can't push from a sandbox yet. Ask your Neutral administrator."
)
LAND_PUSH_BUSY: Final = "Another Land is pushing this room's work. Press Land again in a moment."
LAND_PUSH_UNAVAILABLE: Final = (
    "Couldn't get permission to push the room's work for Zof's check, so nothing landed. "
    "Press Land again."
)
LAND_PUSH_NO_ROUTE: Final = (
    "The room's sandbox has no route to push to its repository, so Zof can't check the work. "
    "If Zof was connected after the sandbox started, stop it and start it again, then press Land."
)


_REFUSALS: Final = {
    "fix_app_not_installed": LAND_PUSH_FIX_APP,
    "git_permission_not_granted": LAND_PUSH_NO_PERMISSION,
    "installation_not_active": LAND_PUSH_APP_SUSPENDED,
    "not_configured": LAND_PUSH_NOT_AVAILABLE,
    "rate_limited": LAND_PUSH_RATE_LIMITED,
    "workspace_not_bound": LAND_PUSH_NOT_CONNECTED,
    "repository_not_connected": LAND_PUSH_NOT_CONNECTED,
    "push_window_busy": LAND_PUSH_BUSY,
}


@dataclass(frozen=True)
class LandPush:
    """An open window; close it once the push step returns, whatever it answered."""

    gate: GitWriteGate
    land_id: str

    def close(self) -> None:
        self.gate.close(self.land_id)


def land_push_gate(
    host_id: str | None,
    repository: str | None,
    *,
    proxies: SandboxCredentialProxies | None = None,
) -> GitWriteGate | str | None:
    """The push gate of the box that runs Land's push, or a sentence why it has none.

    ``None`` means the push doesn't go through a proxy here, so the host's own git pushes.
    """
    proxies = proxies or PROXIES
    if host_id is None or not proxies.proxied_host(host_id):
        return None
    gate = proxies.push_gate(host_id, repository) if repository else None
    return LAND_PUSH_NO_ROUTE if gate is None else gate


async def open_land_push(
    gate: GitWriteGate, room: str, land_id: str, lease: str | None, commit: str
) -> LandPush | str:
    """Open *gate* for one push of exactly *commit*, or a sentence why it can't open."""
    try:
        await gate.open(land_id, land_ref(room), lease, commit)
    except GitTokenUnavailable as exc:
        return _REFUSALS.get(exc.code, LAND_PUSH_UNAVAILABLE)
    except ValueError:
        _logger.warning("land push window refused room=%s land=%s", room, land_id)
        return LAND_PUSH_UNAVAILABLE
    return LandPush(gate, land_id)


__all__ = [
    "LAND_PUSH_APP_SUSPENDED",
    "LAND_PUSH_BUSY",
    "LAND_PUSH_FIX_APP",
    "LAND_PUSH_NOT_AVAILABLE",
    "LAND_PUSH_NOT_CONNECTED",
    "LAND_PUSH_NO_PERMISSION",
    "LAND_PUSH_NO_ROUTE",
    "LAND_PUSH_RATE_LIMITED",
    "LAND_PUSH_UNAVAILABLE",
    "LandPush",
    "land_push_gate",
    "open_land_push",
]
