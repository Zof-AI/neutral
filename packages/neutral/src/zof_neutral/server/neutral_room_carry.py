"""Before the room agent's first turn in its own copy, move its room folder edits there."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from zof_neutral.server.neutral_rooms import RoomAgent, RoomService

_logger = logging.getLogger(__name__)

# On the room: the main lane that should take the room folder's edits, until it has tried once.
CARRY_LABEL = "neutral.room.carry"
_LAUNCH_TIMEOUT_S = 180


async def _ask(rooms: RoomService, app: Any, session: str, payload: dict[str, Any]) -> Any:
    """The lane runner's answer, waking it first if it isn't up yet; ``None`` if none answers."""
    answer = await rooms._runner_call(session, "carry_edits", payload)
    if answer is not None:
        return answer
    woke = await rooms._wake(app, session)
    if isinstance(woke, str):
        return {"error": woke, "refused": True}
    deadline = time.monotonic() + _LAUNCH_TIMEOUT_S
    while woke and answer is None and time.monotonic() <= deadline:
        await asyncio.sleep(1)
        answer = await rooms._runner_call(session, "carry_edits", payload)
    return answer


def _sentence(name: str, answer: dict[str, Any]) -> str | None:
    if answer.get("carried") is True:
        kept = answer.get("withheld")
        paths = [path for path in kept if isinstance(path, str)] if isinstance(kept, list) else []
        stayed = (
            f" Files that look like secrets stayed in the room folder: {', '.join(paths[:10])}."
            if paths
            else ""
        )
        if answer.get("cleared") is True:
            return (
                f"{name}'s edits in the room folder from before agents joined moved into its "
                f"own copy, so they land with its work.{stayed}"
            )
        return (
            f"{name}'s edits in the room folder were copied into its own copy, but the room "
            f"folder changed meanwhile, so Zof left it as it is. Clear it before Land.{stayed}"
        )
    if answer.get("carried") is False:
        return None
    why = answer.get("error") if isinstance(answer.get("error"), str) else ""
    if answer.get("missing_step"):
        why = "its computer needs an update of Neutral to move them."
    return (
        f"{name}'s edits in the room folder from before agents joined are still there: "
        f"{why} Commit or clear them before Land."
    )


async def carry_into_lane(rooms: RoomService, app: Any, room: str, agent: RoomAgent) -> None:
    """Move the room folder's edits into *agent*'s new copy, once; a failure leaves them there."""
    session = agent.session_id
    if session is None:
        return
    try:
        labels = await asyncio.to_thread(rooms.store.get_labels, room, (CARRY_LABEL,))
        if labels.get(CARRY_LABEL) != session:
            return
        conv = await asyncio.to_thread(rooms.store.get_conversation, room)
        if conv is None:
            return
        folder = await rooms.room_folder(app, conv)
        payload = {"folder": folder, "ref": f"refs/neutral/carried/{room}"}
        answer = await _ask(rooms, app, session, payload)
        if answer is None:
            # Asked again before its next turn; its turn says the computer is offline.
            return
        await asyncio.to_thread(rooms.store.delete_label, room, CARRY_LABEL)
        sentence = _sentence(agent.name, answer)
        if sentence is not None:
            await rooms.post_zof(room, sentence)
    except Exception:
        # The edits are still in the room folder, and Land says so; the turn goes on.
        _logger.exception("carrying room folder edits failed room=%s", room)
