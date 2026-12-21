"""What each agent in a room is doing now, and stopping it."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from starlette.datastructures import Headers

from zof_neutral.stores.entities import ConversationItem
from zof_neutral.stores.entities.conversation import FunctionCallData
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF
from zof_neutral.runtime import session_stream
from zof_neutral.server.neutral_room_activity import activity_line, without_path

if TYPE_CHECKING:
    from zof_neutral.stores.entities import Conversation
    from zof_neutral.server.neutral_rooms import RoomAgent, RoomService, Turn

_logger = logging.getLogger(__name__)

ACTIVITY_EVENT = "room.agent_activity"
# A busy agent calls several tools a second; open rooms hear about one every so often.
_PUBLISH_EVERY_S = 2.0


@dataclass
class Lane:
    """One agent's running turn."""

    room: str
    agent: RoomAgent
    workspace: str | None
    started_at: int
    activity: str | None = None
    published_at: float = 0.0
    stopped_by: str | None = None


class RoomLanes:
    """Running and waiting turns, in memory like the rest of a room's turn state."""

    def __init__(self) -> None:
        # By the session each turn runs in.
        self._running: dict[str, Lane] = {}
        self._waiting: dict[str, dict[int, list[str]]] = {}

    def start(self, room: str, agent: RoomAgent, workspace: str | None) -> None:
        if agent.session_id is not None:
            self._running[agent.session_id] = Lane(room, agent, workspace, int(time.time()))

    def end(self, session: str) -> None:
        self._running.pop(session, None)

    def running(self, session: str | None) -> Lane | None:
        return self._running.get(session) if session else None

    def wait(self, room: str, turns: list[Turn]) -> None:
        """Count *turns* as waiting for their agents until each starts."""
        keys = [turn.target for turn in turns if turn.kind == "agent"]
        self._waiting.setdefault(room, {})[id(turns)] = keys
        self._publish_waiting(room, set(keys))

    def next(self, room: str, turns: list[Turn], turn: Turn) -> None:
        keys = self._waiting.get(room, {}).get(id(turns))
        if keys is not None and turn.kind == "agent" and turn.target in keys:
            keys.remove(turn.target)
            self._publish_waiting(room, {turn.target})

    def done(self, room: str, turns: list[Turn]) -> None:
        messages = self._waiting.get(room, {})
        left = messages.pop(id(turns), [])
        if not messages:
            self._waiting.pop(room, None)
        if left:
            self._publish_waiting(room, set(left))

    def waiting(self, room: str, key: str) -> int:
        return sum(keys.count(key) for keys in self._waiting.get(room, {}).values())

    def _publish_waiting(self, room: str, keys: set[str]) -> None:
        lanes = {lane.agent.key: lane for lane in self._running.values() if lane.room == room}
        for key in sorted(keys):
            self._publish(room, key, lanes.get(key))

    def _publish(self, room: str, key: str, lane: Lane | None) -> None:
        session_stream.publish(
            room,
            {
                "type": ACTIVITY_EVENT,
                "conversation_id": room,
                "agent_key": key,
                # Everyone in the room gets this, so it never names a file.
                "activity": without_path(lane.activity) if lane else None,
                "started_at": lane.started_at if lane else None,
                "waiting": self.waiting(room, key),
            },
        )

    def note(self, session: str, items: list[ConversationItem]) -> None:
        """Take the newest tool call in *items* as what the agent is doing."""
        lane = self._running.get(session)
        if lane is None:
            return
        call = next(
            (item.data for item in reversed(items) if isinstance(item.data, FunctionCallData)),
            None,
        )
        if call is None:
            return
        try:
            arguments = json.loads(call.arguments)
        except ValueError:
            arguments = None
        line = activity_line(
            call.name, arguments, lane.agent.harness, workspace_root=lane.workspace
        )
        if line == lane.activity or time.monotonic() - lane.published_at < _PUBLISH_EVERY_S:
            return
        lane.activity = line
        lane.published_at = time.monotonic()
        self._publish(lane.room, lane.agent.key, lane)


async def stop_agent(
    rooms: RoomService, app: Any, conv: Conversation, key: str, viewer: str
) -> None:
    """Stop *key*'s turn; it stays in the room. Its adder or the room's owner only."""
    agents, owner = await asyncio.to_thread(_agents, rooms, conv)
    agent = next((a for a in agents if a.key == key), None)
    if agent is None:
        raise ZofNeutralError("That agent isn't in this room.", code=ErrorCode.NOT_FOUND)
    if viewer not in {agent.added_by, owner}:
        raise ZofNeutralError(
            "Only the person who added this agent or the room's owner can stop it.",
            code=ErrorCode.FORBIDDEN,
        )
    if rooms.agent_status(conv.id, agent) != "working":
        raise ZofNeutralError(f"{agent.name} isn't working.", code=ErrorCode.CONFLICT)
    refusal = await _interrupt(rooms, app, conv.id, agent, viewer)
    if refusal is not None:
        raise refusal


async def stop_all_agents(
    rooms: RoomService, app: Any, conv: Conversation, viewer: str
) -> tuple[list[str], dict[str, str]]:
    """Stop every working agent, for the room's owner; the keys stopped, and why others weren't."""
    agents, owner = await asyncio.to_thread(_agents, rooms, conv)
    if viewer != owner:
        raise ZofNeutralError(
            "Only the room's owner can stop every agent.", code=ErrorCode.FORBIDDEN
        )
    stopped: list[str] = []
    failed: dict[str, str] = {}
    for agent in agents:
        if rooms.agent_status(conv.id, agent) == "working":
            refusal = await _interrupt(rooms, app, conv.id, agent, viewer)
            if refusal is None:
                stopped.append(agent.key)
            else:
                failed[agent.key] = refusal.message
    return stopped, failed


def _agents(rooms: RoomService, conv: Conversation) -> tuple[list[RoomAgent], str | None]:
    if not rooms.collaboration:
        raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)
    return rooms.room_agents(conv), rooms.owner(conv.id)


async def _interrupt(
    rooms: RoomService, app: Any, room: str, agent: RoomAgent, viewer: str
) -> ZofNeutralError | None:
    """Send Stop to the agent's session as its adder; why it wasn't sent, or ``None``."""
    from zof_neutral.server.schemas import SessionEventInput
    from zof_neutral.server.startup_inputs import StartupInputContext

    # The app's own handler: a server without managed sandboxes has no startup queue.
    dispatch = getattr(app.state, "post_session_event", None)
    if dispatch is None:
        return ZofNeutralError("This server can't stop agents.", code=ErrorCode.CONFLICT)
    if agent.session_id is None or agent.added_by is None:
        return ZofNeutralError(f"{agent.name} has no session to stop.", code=ErrorCode.CONFLICT)
    if agent.session_id != room and not await rooms._genuine(room, agent):
        return ZofNeutralError(
            f"{agent.name} isn't in this room anymore.", code=ErrorCode.CONFLICT
        )
    lane = rooms.lanes.running(agent.session_id)
    if lane is None and await rooms._runner(agent.session_id) is None:
        if rooms._working.get((room, agent.key)):
            # Its turn is still being set up (a runner restarting for the room's mode, say).
            return ZofNeutralError(
                f"{agent.name} is still starting, so it couldn't be stopped yet. "
                "Try again in a moment.",
                code=ErrorCode.RUNNER_UNAVAILABLE,
            )
        return ZofNeutralError(
            f"{agent.name}'s computer isn't connected, so it couldn't be stopped. "
            "Check that it's online, then try again.",
            code=ErrorCode.RUNNER_UNAVAILABLE,
        )
    if lane is not None:
        # Set first: the turn may end before the interrupt returns.
        lane.stopped_by = viewer
    context = StartupInputContext(app, Headers({}), agent.added_by, uuid4().hex)
    try:
        await dispatch(context, agent.session_id, SessionEventInput(type="interrupt"))
    except Exception as exc:
        _logger.warning("could not stop room agent %s", agent.session_id, exc_info=True)
        if lane is not None:
            lane.stopped_by = None
        why = f": {exc}" if isinstance(exc, ZofNeutralError) else ". Try again."
        return ZofNeutralError(f"Couldn't stop {agent.name}{why}", code=ErrorCode.CONFLICT)
    return None
