"""Land: fast-forward a room's folder to the agents' combined work once Zof's check passes."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from zof_neutral.entities.conversation import NewConversationItem, ResourceEventData
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF
from zof_neutral.runtime import session_stream
from zof_neutral.server.neutral_room_folder import RetryLater
from zof_neutral.server.neutral_rooms import (
    COMBINED_LABEL,
    LANDABLE_LABEL,
    CheckOutcome,
    _display_names,
    _publish_item,
    _readable,
)
from zof_neutral.zof import DIRECT_RESPONSE_PREFIX

if TYPE_CHECKING:
    from zof_neutral.entities.conversation import Conversation
    from zof_neutral.server.neutral_rooms import RoomService

_logger = logging.getLogger(__name__)

LANDED_EVENT = "neutral.room.landed"
LAND_ENDED_EVENT = "neutral.room.land_ended"
LAND_ENDED_RESOURCE = "room_land_ended"
LAND_ENDED_STREAM = "room.land_ended"
LANDED_RESOURCE = "room_land"
LAND_NEEDS_ZOF = "Land needs Zof's check. Invite Zof to this room first."
# Owner rule: Land always needs Zof's check, so a room Zof can't check can't land.
LAND_UNCHECKABLE = (
    "Land needs Zof's check, and Zof can only check a room whose folder has a GitHub "
    "remote it's connected to."
)
LAND_OFFLINE = "The room's computer isn't connected. Start it, then press Land again."
LAND_SERVICE_DOWN = "Couldn't reach Zof's check service. Try Land again in a moment."
LAND_NOTHING = "There's no agents' work to land yet."

_NOT_PASSED = {
    "failed": "Land didn't run because the combined change failed Zof's check.",
    "inconclusive": "Land didn't run because Zof's check was inconclusive.",
    "running": "Land didn't run because Zof's check is still running. Press Land when it passes.",
    "withheld": "Land didn't run because Zof isn't sharing this check's result.",
}
# Control Plane answers worth waiting out (429, 503, timeouts); the others are refusals.
_CONTROL_PLANE_WAITS = frozenset(
    {"unavailable", "rate_limited", "timeout", "unreachable", "unexpected_status"}
)
_NOT_STARTED = "Land didn't run because something went wrong. Press Land again."
_NOT_RUN = "Land didn't run because Zof couldn't check the work. See Zof's message above."


@dataclass(frozen=True)
class LandRequest:
    """Where to land, and the room folder's commit when Land was pressed."""

    folder: str
    head: str
    started_at: str = field(default_factory=lambda: _now_iso())


class RoomLand:
    """The one path from a finished combined check to Land: retests, Free Flow and the button."""

    def __init__(self, rooms: RoomService) -> None:
        self.rooms = rooms
        # Kept on the service so one Land runs per room across requests.
        self._running = rooms._landing

    async def start(self, app: Any, conv: Conversation, actor: str) -> asyncio.Future[bool]:
        """Refuse with a sentence, or run the check and Land in the background.

        A press while this room's Land runs joins it, so one check runs and Land happens once.
        """
        rooms = self.rooms
        room = conv.id
        started_at = _now_iso()
        if not rooms.collaboration:
            raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)
        from zof_neutral.server import zof_verification

        if rooms.start_posted_check is None or not zof_verification.verification_configured():
            raise ZofNeutralError(LAND_NEEDS_ZOF, code=ErrorCode.CONFLICT)
        running = self._running.get(room)
        if running is not None and not running.done():
            self.rooms._land_joined.add(room)
            return running
        # Marked before the first await, so a second quick press joins this one.
        landing: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._running[room] = landing
        self.rooms._land_joined.discard(room)
        try:
            request = await self._ready(app, conv, started_at)
        except BaseException as exc:
            landing.set_result(False)
            self._forget(room, landing)
            if isinstance(exc, Exception) and room in self.rooms._land_joined:
                # A press that joined got 202, so the room says why Land didn't start.
                why = str(exc) if isinstance(exc, ZofNeutralError) else _NOT_STARTED
                try:
                    await self._refuse(room, why, started_at)
                except Exception:
                    # Never let the notice replace the refusal this caller gets.
                    _logger.exception("land notice failed room=%s", room)
            raise
        finally:
            self.rooms._land_joined.discard(room)
        task = asyncio.create_task(
            self._check_then_land(app, room, request, actor), name=f"neutral-room-land-{room}"
        )
        rooms._tasks.add(task)
        task.add_done_callback(rooms._tasks.discard)
        task.add_done_callback(lambda done: _settle(landing, done))
        task.add_done_callback(lambda _: self._forget(room, landing))
        return landing

    def _forget(self, room: str, landing: asyncio.Future[bool]) -> None:
        if self._running.get(room) is landing:
            del self._running[room]

    async def _ready(
        self, app: Any, conv: Conversation, started_at: str
    ) -> tuple[list[Any], LandRequest]:
        """The agents and the folder's current commit, or a sentence why Land can't start."""
        from zof_neutral.server import zof_repository_binding as binding

        rooms = self.rooms
        room = conv.id
        answer = await rooms.room_binding(room)
        if isinstance(answer, binding.CouldntCheck) and answer.reason in _CONTROL_PLANE_WAITS:
            waiting = RetryLater(LAND_SERVICE_DOWN)
            if answer.retry_after is not None:
                waiting.retry_after = max(1, math.ceil(answer.retry_after))
            raise waiting
        if isinstance(answer, binding.CouldntCheck):
            raise ZofNeutralError(answer.message, code=ErrorCode.CONFLICT)
        if not isinstance(answer, binding.Allowed):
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
        return agents, LandRequest(folder, head, started_at)

    async def _check_then_land(
        self, app: Any, room: str, request: tuple[list[Any], LandRequest], actor: str
    ) -> bool:
        agents, land = request
        try:
            outcome: CheckOutcome | None = None
            # A check already running (a retest) is joined, never paid for twice.
            running = self.rooms.running_check(room)
            if running is not None:
                await asyncio.wait({running})
                joined = None if running.cancelled() else running.result()
                if joined is not None and await self._still_current(room, agents, joined):
                    outcome = joined
            if outcome is None:
                outcome = await self.rooms.combined_check(app, room, agents)
            return await self.after_check(room, outcome, actor, land=land)
        except Exception:
            _logger.exception("room land failed room=%s", room)
            await self._refuse(
                room, "Land didn't run because something went wrong.", land.started_at
            )
            return False

    async def _still_current(self, room: str, agents: list[Any], outcome: CheckOutcome) -> bool:
        """Whether every agent's work is still what *outcome* combined, so Land loses nothing."""
        current: dict[str, str] = {}
        for agent in agents:
            if agent.session_id is None:
                continue
            snap = await self.rooms.snapshot(room, agent)
            commit = snap.get("commit") if snap else None
            if not isinstance(commit, str):
                return False
            current[agent.session_id] = commit
        return bool(outcome.sources) and dict(outcome.sources) == current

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
            await self._refuse(room, self._not_passed(status), land.started_at)
            return False
        commit = status.commit
        labels = await asyncio.to_thread(
            self.rooms.store.get_labels, room, (COMBINED_LABEL, LANDABLE_LABEL)
        )
        if labels.get(LANDABLE_LABEL) != commit or labels.get(COMBINED_LABEL) != commit:
            await self._refuse(
                room,
                "Land didn't run because newer work replaced the checked change. "
                "Press Land again.",
                land.started_at,
            )
            return False
        answer = await self.rooms._runner_call(
            room, "land", {"folder": land.folder, "commit": commit, "expected_head": land.head}
        )
        sentence = _refusal(answer, commit)
        if sentence is not None:
            await self._refuse(room, sentence, land.started_at)
            return False
        assert answer is not None
        await self._landed(room, status, actor, str(answer.get("branch") or ""), land.started_at)
        return True

    async def _refuse(self, room: str, sentence: str, started_at: str) -> None:
        await self.rooms.post_zof(room, sentence)
        await self._end(room, "refused", sentence, None, started_at)

    async def _end(
        self, room: str, outcome: str, sentence: str, commit: str | None, started_at: str
    ) -> None:
        """One structured end per Land press, so clients never match Zof's sentences."""
        resource = {
            "outcome": outcome,
            "sentence": sentence,
            "commit": commit,
            "started_at": started_at,
        }
        item = NewConversationItem(
            response_id=DIRECT_RESPONSE_PREFIX + uuid4().hex,
            type="resource_event",
            data=ResourceEventData(
                event_type=LAND_ENDED_EVENT,
                resource_type=LAND_ENDED_RESOURCE,
                resource_id=room,
                resource=resource,
            ),
        )
        await asyncio.to_thread(self.rooms.store.append, room, [item])
        session_stream.publish(
            room, {"type": LAND_ENDED_STREAM, "conversation_id": room, **resource}
        )

    @staticmethod
    def _not_passed(status: CheckOutcome | None) -> str:
        if status is not None and status.status == "unpublished":
            return LAND_UNCHECKABLE
        return _NOT_PASSED.get(status.status if status else "", _NOT_RUN)

    async def _landed(
        self, room: str, status: CheckOutcome, actor: str | None, branch: str, started_at: str
    ) -> None:
        rooms = self.rooms
        name = "Someone"
        if actor:
            names = await asyncio.to_thread(_display_names, rooms.permissions, [actor])
            name = _readable(names.get(actor, actor))
        agents = " and ".join(status.names) or "the agents"
        owned = f"{agents}'" if agents.endswith("s") else f"{agents}'s"
        sentence = f"{name} landed {owned} work after Zof's check."
        await rooms.post_zof(room, sentence)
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
        (stored,) = await asyncio.to_thread(rooms.store.append, room, [item])
        _publish_item(room, stored)
        await self._end(room, "landed", sentence, status.commit, started_at)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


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


def _settle(landing: asyncio.Future[bool], task: asyncio.Task[bool]) -> None:
    if landing.done():
        return
    if task.cancelled() or task.exception() is not None:
        landing.set_result(False)
    else:
        landing.set_result(task.result())
