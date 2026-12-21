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

LAND_PUSH_NOT_AVAILABLE: Final = (
    "This server can't push from a sandbox yet, so Zof can't check the room's work. "
    "To land it, run the room's agents on a computer instead of a sandbox."
)
LAND_PUSH_BUSY: Final = "Another Land is pushing this room's work. Press Land again in a moment."
LAND_PUSH_UNAVAILABLE: Final = (
    "Couldn't get permission to push the room's work for Zof's check, so nothing landed. "
    "Press Land again."
)
LAND_PUSH_NO_ROUTE: Final = (
    "The room's sandbox has no route to push to its repository, so Zof can't check the work."
)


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
        if exc.code == "push_not_available":
            return LAND_PUSH_NOT_AVAILABLE
        return LAND_PUSH_BUSY if exc.code == "push_window_busy" else LAND_PUSH_UNAVAILABLE
    except ValueError:
        _logger.warning("land push window refused room=%s land=%s", room, land_id)
        return LAND_PUSH_UNAVAILABLE
    return LandPush(gate, land_id)


__all__ = [
    "LAND_PUSH_BUSY",
    "LAND_PUSH_NOT_AVAILABLE",
    "LAND_PUSH_NO_ROUTE",
    "LAND_PUSH_UNAVAILABLE",
    "LandPush",
    "land_push_gate",
    "open_land_push",
]
