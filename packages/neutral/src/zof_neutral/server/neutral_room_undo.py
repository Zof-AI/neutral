"""Put an agent's files back to before its work, in its own copy only."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF
from zof_neutral.server.neutral_room_folder import RetryLater, stored_folder
from zof_neutral.server.neutral_rooms import (
    SNAPSHOT_LABEL,
    UNDONE_EVENT,
    UNDONE_RESOURCE,
    RoomAgent,
    _display_names,
    room_settings,
)

if TYPE_CHECKING:
    from zof_neutral.stores.entities import Conversation
    from zof_neutral.server.neutral_rooms import RoomService

_logger = logging.getLogger(__name__)

_NAMED_FILES = 3


class RoomUndo(BaseModel):
    """The files that went back."""

    undone: list[str]


ONLY_ADDER = "Only the person who added this agent can undo its work."


def undo_blocked(agents: list[RoomAgent], agent: RoomAgent, viewer: str | None) -> str | None:
    """Why *viewer* may not undo *agent*'s work, or ``None``; undo never loses another's work."""
    if viewer is None or viewer != agent.added_by:
        # The work is its adder's; even the room's owner would be losing someone else's work.
        return ONLY_ADDER
    if agent.idle:
        return f"{agent.name} handed its work on. Undo it from the agent that has it now."
    handed = [a for a in agents if a.handed_to == agent.key and a.added_by != viewer]
    if handed:
        return (
            f"{agent.name} carries work handed on from {handed[0].name}, added by someone else, "
            "so undo could lose it."
        )
    return None


async def undo_agent_work(
    rooms: RoomService,
    app: Any,
    conv: Conversation,
    key: str,
    viewer: str,
    commit: str,
    paths: list[str],
) -> RoomUndo:
    """Undo *paths* of *key*'s work as shown at *commit*; refuses if anything moved since."""
    if not rooms.collaboration:
        raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)
    room = conv.id
    # The same lock as a hand-off or a removal, which change whose copy this is.
    async with rooms._member_locks.setdefault(room, asyncio.Lock()):
        fresh = await asyncio.to_thread(rooms.store.get_conversation, room) or conv
        agent = await _allowed(rooms, fresh, key, viewer)
        assert agent.session_id is not None
        async with rooms.copy_lock(room, key):
            await _at_rest(rooms, room, agent)
            payload = {
                "room": room,
                "key": key,
                "commit": commit,
                "paths": paths,
                "folder": stored_folder(fresh.labels) or fresh.workspace or "",
                "base": room_settings(fresh.labels).base or "",
            }
            # Told apart from an unanswered undo, whose result nobody knows.
            if await rooms._runner(agent.session_id) is None:
                if app is not None and await rooms._start_wake(app, agent.session_id):
                    raise RetryLater(
                        f"{agent.name}'s computer is waking up. Try again in a moment."
                    )
                raise ZofNeutralError(
                    f"{agent.name}'s computer isn't connected, so nothing was undone.",
                    code=ErrorCode.CONFLICT,
                )
            answer = await rooms._runner_call(agent.session_id, "undo_work", payload)
            undone = _undone(agent, answer)
            await _resnapshot(rooms, room, agent, landed=(answer or {}).get("landed") is True)
    await _tell(rooms, room, agent, viewer, undone)
    return RoomUndo(undone=undone)


async def _allowed(rooms: RoomService, conv: Conversation, key: str, viewer: str) -> RoomAgent:
    agents = await asyncio.to_thread(rooms.room_agents, conv)
    agent = next((a for a in agents if a.key == key), None)
    if agent is None:
        raise ZofNeutralError("That agent isn't in this room.", code=ErrorCode.NOT_FOUND)
    blocked = undo_blocked(agents, agent, viewer)
    if blocked == ONLY_ADDER:
        raise ZofNeutralError(blocked, code=ErrorCode.FORBIDDEN)
    if blocked is not None:
        raise ZofNeutralError(blocked, code=ErrorCode.CONFLICT)
    if agent.session_id is None or agent.session_id == conv.id:
        raise ZofNeutralError(f"{agent.name} has no work to undo yet.", code=ErrorCode.CONFLICT)
    if not await rooms._genuine(conv.id, agent):
        raise ZofNeutralError(
            f"{agent.name}'s copy isn't available, so nothing was undone.",
            code=ErrorCode.CONFLICT,
        )
    return agent


async def _at_rest(rooms: RoomService, room: str, agent: RoomAgent) -> None:
    """Refuse while *agent* works or has a message waiting, or its state can't be read."""
    assert agent.session_id is not None
    busy = await asyncio.to_thread(rooms._agent_busy, agent.session_id)
    if busy == "unknown":
        raise ZofNeutralError(
            f"Couldn't read {agent.name}'s status, so nothing was undone. Try again.",
            code=ErrorCode.CONFLICT,
        )
    if busy is not None or rooms._working.get((room, agent.key)):
        raise ZofNeutralError(
            f"{agent.name} is working. Undo when its turn ends.", code=ErrorCode.CONFLICT
        )


def _undone(agent: RoomAgent, answer: dict[str, Any] | None) -> list[str]:
    if answer is None:
        raise ZofNeutralError(
            f"{agent.name}'s computer didn't answer, so some files may have gone back. "
            "Check the list.",
            code=ErrorCode.CONFLICT,
        )
    if answer.get("missing_step"):
        raise ZofNeutralError(
            f"Update Neutral on {agent.name}'s computer to undo its work.",
            code=ErrorCode.CONFLICT,
        )
    undone = answer.get("undone")
    if answer.get("error") or not isinstance(undone, list):
        raise ZofNeutralError(
            str(answer.get("error") or "Couldn't undo this agent's work. Check the list."),
            code=ErrorCode.CONFLICT,
        )
    return [path for path in undone if isinstance(path, str)]


async def _resnapshot(rooms: RoomService, room: str, agent: RoomAgent, *, landed: bool) -> None:
    """Record the copy as the undo left it, so conflict checks and the next turn start there.

    After a Land the agent's last turn still marks what landed, so only a view is taken then.
    """
    assert agent.session_id is not None
    snap = (
        await rooms._runner_call(
            agent.session_id, "snapshot", {"ref": f"refs/neutral/view/{room}/{agent.key}"}
        )
        if landed
        else await rooms.snapshot(room, agent)
    )
    commit = snap.get("commit") if snap else None
    if snap is None or not isinstance(commit, str):
        _logger.warning("no snapshot after undo room=%s agent=%s", room, agent.key)
        return
    await asyncio.to_thread(rooms.store.set_labels, agent.session_id, {SNAPSHOT_LABEL: commit})
    if not landed:
        rooms.after_turn(room, agent, snap)


async def _tell(
    rooms: RoomService, room: str, agent: RoomAgent, viewer: str, undone: list[str]
) -> None:
    """Say it in the room, which the agent also reads before its next turn."""
    try:
        names = await asyncio.to_thread(_display_names, rooms.permissions, [viewer])
        await rooms.record(
            room,
            UNDONE_EVENT,
            UNDONE_RESOURCE,
            {
                "agent_key": agent.key,
                "agent_name": agent.name,
                "by": viewer,
                "files": [{"path": path} for path in undone],
            },
        )
        shown = ", ".join(undone[:_NAMED_FILES])
        more = len(undone) - _NAMED_FILES
        listed = f"{shown} and {more} more" if more > 0 else shown
        who = names.get(viewer, "Someone")
        count = f"{len(undone)} file" if len(undone) == 1 else f"{len(undone)} files"
        await rooms.post_zof(
            room,
            f"{who} undid {agent.name}'s changes to {listed}.",
            without_files=f"{who} undid {agent.name}'s changes to {count}.",
        )
    except Exception:
        # The files already went back; a missing notice must not read as a failed undo.
        _logger.exception("room undo notice failed room=%s", room)
