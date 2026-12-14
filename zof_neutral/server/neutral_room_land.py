"""Land: fast-forward a room's folder to the agents' combined work once Zof's check passes."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from zof_neutral.entities.conversation import NewConversationItem, ResourceEventData
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF
from zof_neutral.server.neutral_room_folder import RetryLater
from zof_neutral.server.neutral_rooms import (
    COMBINED_LABEL,
    LANDABLE_LABEL,
    CheckOutcome,
    _display_names,
    _readable,
)
from zof_neutral.zof import DIRECT_RESPONSE_PREFIX

if TYPE_CHECKING:
    from zof_neutral.entities.conversation import Conversation
    from zof_neutral.server.neutral_rooms import RoomService

_logger = logging.getLogger(__name__)

LANDED_EVENT = "neutral.room.landed"
LANDED_RESOURCE = "room_land"
LAND_NEEDS_ZOF = "Land needs Zof's check. Invite Zof to this room first."
# Owner rule: Land always needs Zof's check, so a room Zof can't check can't land.
LAND_UNCHECKABLE = (
    "Land needs Zof's check, and Zof can only check a room whose folder has a GitHub "
    "remote it's connected to."
)
LAND_OFFLINE = "The room's computer isn't connected. Start it, then press Land again."
LAND_RUNNING = "Land is already running in this room."
LAND_NOTHING = "There's no agents' work to land yet."

_NOT_PASSED = {
    "failed": "Land didn't run because the combined change failed Zof's check.",
    "inconclusive": "Land didn't run because Zof's check was inconclusive.",
    "running": "Land didn't run because Zof's check is still running. Press Land when it passes.",
    "withheld": "Land didn't run because Zof isn't sharing this check's result.",
}
_NOT_RUN = "Land didn't run because Zof couldn't check the work. See Zof's message above."


@dataclass(frozen=True)
class LandRequest:
    """Where to land, and the room folder's commit when Land was pressed."""

    folder: str
    head: str


class RoomLand:
    """The one path from a finished combined check to Land: retests, Free Flow and the button."""

    def __init__(self, rooms: RoomService) -> None:
        self.rooms = rooms
        # Kept on the service so one Land runs per room across requests.
        self._running = rooms._landing

    async def start(self, app: Any, conv: Conversation, actor: str) -> asyncio.Task[bool]:
        """Refuse with a sentence, or run the check and Land in the background."""
        rooms = self.rooms
        room = conv.id
        if not rooms.collaboration:
            raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)
        from zof_neutral.server import zof_verification

        if rooms.start_posted_check is None or not zof_verification.verification_configured():
            raise ZofNeutralError(LAND_NEEDS_ZOF, code=ErrorCode.CONFLICT)
        running = self._running.get(room)
        if running is not None and not running.done():
            raise ZofNeutralError(LAND_RUNNING, code=ErrorCode.CONFLICT)
        repo, _ = await rooms._room_repository(room)
        if repo is None:
            raise ZofNeutralError(LAND_UNCHECKABLE, code=ErrorCode.CONFLICT)
        fresh = await asyncio.to_thread(rooms.store.get_conversation, room) or conv
        agents = rooms.room_agents(fresh)
        if not any(agent.session_id for agent in agents if not agent.default):
            raise ZofNeutralError(LAND_NOTHING, code=ErrorCode.CONFLICT)
        folder = await rooms.room_folder(app, fresh)
        # Records the folder's commit now; Land refuses if it moves before the write.
        seen = await rooms._runner_call(room, "snapshot", {"ref": f"refs/neutral/land/{room}"})
        if seen is None:
            raise RetryLater(LAND_OFFLINE)
        if seen.get("error"):
            raise ZofNeutralError(str(seen["error"]), code=ErrorCode.CONFLICT)
        head = seen.get("head")
        if not isinstance(head, str) or not head:
            raise ZofNeutralError(LAND_OFFLINE, code=ErrorCode.CONFLICT)
        if seen.get("commit") != head:
            raise ZofNeutralError(
                "The room folder has changes that aren't landed work. Commit or clear them first.",
                code=ErrorCode.CONFLICT,
            )
        task = asyncio.create_task(
            self._check_then_land(app, room, agents, actor, LandRequest(folder, head)),
            name=f"neutral-room-land-{room}",
        )
        self._running[room] = task
        rooms._tasks.add(task)
        task.add_done_callback(rooms._tasks.discard)
        return task

    async def _check_then_land(
        self, app: Any, room: str, agents: list[Any], actor: str, land: LandRequest
    ) -> bool:
        try:
            outcome = await self.rooms.combined_check(app, room, agents)
            return await self.after_check(room, outcome, actor, land=land)
        except Exception:
            _logger.exception("room land failed room=%s", room)
            await self.rooms.post_zof(room, "Land didn't run because something went wrong.")
            return False

    async def after_check(
        self,
        room: str,
        status: CheckOutcome | None,
        actor: str | None,
        *,
        land: LandRequest | None = None,
    ) -> bool:
        """After a combined check: whether Land is offered, or with *land*, whether it landed.

        A pass is recorded by the check as ``LANDABLE_LABEL``; owners and managers see Land.
        """
        passed = status is not None and status.status == "passed" and bool(status.commit)
        if land is None:
            return passed
        if not passed or status is None or status.commit is None:
            await self.rooms.post_zof(room, self._not_passed(status))
            return False
        commit = status.commit
        labels = await asyncio.to_thread(
            self.rooms.store.get_labels, room, (COMBINED_LABEL, LANDABLE_LABEL)
        )
        if labels.get(LANDABLE_LABEL) != commit or labels.get(COMBINED_LABEL) != commit:
            await self.rooms.post_zof(
                room,
                "Land didn't run because newer work replaced the checked change. "
                "Press Land again.",
            )
            return False
        answer = await self.rooms._runner_call(
            room, "land", {"folder": land.folder, "commit": commit, "expected_head": land.head}
        )
        sentence = _refusal(answer, commit)
        if sentence is not None:
            await self.rooms.post_zof(room, sentence)
            return False
        assert answer is not None
        await self._landed(room, status, actor, str(answer.get("branch") or ""))
        return True

    @staticmethod
    def _not_passed(status: CheckOutcome | None) -> str:
        if status is not None and status.status == "unpublished":
            return LAND_UNCHECKABLE
        return _NOT_PASSED.get(status.status if status else "", _NOT_RUN)

    async def _landed(
        self, room: str, status: CheckOutcome, actor: str | None, branch: str
    ) -> None:
        rooms = self.rooms
        name = "Someone"
        if actor:
            names = await asyncio.to_thread(_display_names, rooms.permissions, [actor])
            name = _readable(names.get(actor, actor))
        agents = " and ".join(status.names) or "the agents"
        owned = f"{agents}'" if agents.endswith("s") else f"{agents}'s"
        await rooms.post_zof(room, f"{name} landed {owned} work after Zof's check.")
        conv = await asyncio.to_thread(rooms.store.get_conversation, room)
        keys = [agent.key for agent in rooms.room_agents(conv)] if conv is not None else []
        item = NewConversationItem(
            response_id=DIRECT_RESPONSE_PREFIX + uuid4().hex,
            type="resource_event",
            data=ResourceEventData(
                event_type=LANDED_EVENT,
                resource_type=LANDED_RESOURCE,
                resource_id=room,
                resource={"commit": status.commit, "branch": branch, "by": actor, "agents": keys},
            ),
        )
        await asyncio.to_thread(rooms.store.append, room, [item])


def _refusal(answer: dict[str, Any] | None, commit: str) -> str | None:
    """Why the runner's Land answer isn't a landing of *commit*, or ``None`` when it is."""
    if answer is None:
        return (
            "Land didn't run because the room's computer isn't connected. "
            "Start it, then press Land again."
        )
    if answer.get("missing_step"):
        return "Land didn't run because the room's computer needs an update to Land."
    if answer.get("error"):
        return f"Land didn't run: {answer['error']}"
    if answer.get("landed") != commit:
        return (
            "Land didn't finish: the room folder isn't on the checked work. Check the room folder."
        )
    return None
