"""Land: fast-forward a room's folder to the agents' combined work.

Zof's check must pass first. Only a room Zof won't check may land on a conflict check
alone, after a person confirms exactly that work, and it is recorded as not checked by Zof.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import time
from collections.abc import Coroutine, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import (
    COLLABORATION_OFF,
    UNLANDED_CHANGES,
    UNLANDED_HOW,
)
from zof_neutral.runner.neutral_room_secrets import looks_secret
from zof_neutral.runtime import session_stream
from zof_neutral.server.auth import RESERVED_USER_LOCAL
from zof_neutral.server.neutral_room_folder import RetryLater
from zof_neutral.server.neutral_rooms import (
    COMBINED_LABEL,
    LANDABLE_LABEL,
    LANDED_LABEL,
    CheckOutcome,
    _display_names,
    _publish_item,
    _readable,
    _span,
    _unchecked_reason,
    conflict_notice,
    encode_landed,
)
from zof_neutral.stores.entities.conversation import NewConversationItem, ResourceEventData
from zof_neutral.zof import DIRECT_RESPONSE_PREFIX

if TYPE_CHECKING:
    from zof_neutral.server.neutral_rooms import RoomAgent, RoomService
    from zof_neutral.stores.entities.conversation import Conversation

_logger = logging.getLogger(__name__)

LANDED_EVENT = "neutral.room.landed"
LAND_ENDED_EVENT = "neutral.room.land_ended"
LAND_ENDED_RESOURCE = "room_land_ended"
LAND_ENDED_STREAM = "room.land_ended"
LANDED_RESOURCE = "room_land"
LAND_CONFIRM = "Zof won't check this work, so Land needs your OK. Press Land again."
LAND_ZOF_JOINED = "Zof can check this room now, so nothing landed. Press Land again."
LAND_ZOF_BROKEN = (
    "Zof's check isn't set up correctly on this server, so nothing can land. Ask your Neutral "
    "administrator to check ZOF_VERIFICATION_URL and ZOF_VERIFICATION_TOKEN, or to remove both."
)
LAND_ZOF_NO_LOOKUP = (
    "Zof's check can't tell which repository this room is, because ZOF_CONTROL_PLANE_URL isn't "
    "set on this server, so nothing can land. Ask your Neutral administrator to set it and to "
    "give this server a Zof credential (docs/zof-setup.md)."
)
LAND_CHANGED = "The work changed since you looked, so nothing landed. Press Land again."
# Verification is set up, so a room it can't check is refused, never landed unchecked.
LAND_UNCHECKABLE = (
    "Land needs Zof's check, and Zof can only check a room whose folder has a GitHub "
    "remote it's connected to."
)
LAND_OFFLINE = "The room's computer isn't connected. Start it, then press Land again."
LAND_SERVICE_DOWN = "Couldn't reach Zof's check service. Try Land again in a moment."
LAND_NOTHING = "There's no agents' work to land yet."
# Files a default Land message lists before saying how many more there are.
MESSAGE_FILES = 10
# The longest Land commit message the room's computer accepts.
MAX_LAND_MESSAGE = 5000
LAND_MESSAGE_TOO_LONG = "The commit message is too long. Keep it under 5,000 characters."
_LISTED_CHARS = 200
_EMAIL = re.compile(r"[^\s<>@]{1,64}@[^\s<>@]{1,190}")
LANDED_NOT_RECORDED = (
    "Agents won't move onto the landed work automatically. Press Land again or restart the room."
)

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
# How long a press waits for the room's computer to wake before asking to try again.
_WAKE_WAIT_S = 45.0
_WAKE_POLL_S = 1.0
_STOPPED = "Land stopped before it finished. Press Land again."
_NOT_STARTED = "Land didn't run because something went wrong. Press Land again."
_NOT_RUN = "Land didn't run because Zof couldn't check the work. See Zof's message above."


@dataclass
class LandRequest:
    """Where to land, the room folder's commit when Land was pressed, and the run's identity."""

    folder: str
    head: str
    started_at: str = field(default_factory=lambda: _now_iso())
    land_id: str = field(default_factory=lambda: uuid4().hex)
    # The Land commit's message a person wrote; ``None`` lands with the default one.
    message: str | None = None
    # Set once this run's end event is written, so no path can end it twice.
    ended: bool = field(default=False, compare=False)
    # Set once the folder moved, so a stop right after never says the work didn't land.
    landed: tuple[str, str, bool] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class LandRun:
    """One Land run: every press that joins it gets the same id, time and result."""

    land_id: str
    started_at: str
    done: asyncio.Future[bool]


@dataclass(frozen=True)
class LocalWork:
    """Agents' work that merges cleanly on the room's computer, not checked by Zof."""

    folder: str
    head: str
    commit: str
    branch: str
    agents: tuple[dict[str, Any], ...]
    total: dict[str, int]
    # Names exactly this work on exactly this folder, so a person confirms what they saw.
    confirm: str
    # Secret-looking files the agents changed, which Land leaves out.
    withheld: tuple[str, ...] = ()

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(agent["name"] for agent in self.agents)


class RoomLand:
    """The one path from a finished combined check to Land: retests, Free Flow and the button."""

    def __init__(self, rooms: RoomService) -> None:
        self.rooms = rooms
        # Kept on the service so one Land runs per room across requests.
        self._running = rooms._landing

    async def preview(
        self, app: Any, conv: Conversation
    ) -> LocalWork | Literal["running", "checked"]:
        """What a person must confirm before an unchecked Land.

        No OK is needed when a Land is ``"running"``, which a press joins, or when the work
        is ``"checked"`` by Zof.
        """
        if not self.rooms.collaboration:
            raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)
        running = self._running.get(conv.id)
        if running is not None and not running.done.done():
            return "running"
        if await self._zof_checks(conv.id):
            return "checked"
        return await self._local_work(app, conv)

    async def default_message(self, conv: Conversation, names: tuple[str, ...] = ()) -> str:
        """The Land commit message a person starts from: who did the work and which files."""
        fresh = await asyncio.to_thread(self.rooms.store.get_conversation, conv.id) or conv
        agents = [
            agent
            for agent in self.rooms.room_agents(fresh)
            if (agent.name in names if names else agent.session_id and not agent.default)
        ]
        changed = self.rooms.changed_paths(conv.id)
        paths = sorted(
            {
                path
                for agent in agents
                for path in changed.get(agent.key, [])
                if not looks_secret(path)
            }
        )
        return land_message(names or tuple(agent.name for agent in agents), paths)

    async def start(
        self,
        app: Any,
        conv: Conversation,
        actor: str,
        confirmed: str | None = None,
        message: str | None = None,
    ) -> LandRun:
        """Refuse with a sentence, or run the check and Land in the background.

        A press while this room's Land runs joins it, so one check runs and Land happens once.
        *confirmed* is the :meth:`preview` a person OKed; it counts only without Zof.
        """
        rooms = self.rooms
        room = conv.id
        if not rooms.collaboration:
            raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)
        running = self._running.get(room)
        if running is not None and not running.done.done():
            self.rooms._land_joined.add(room)
            return running
        # Marked before the first await, so a second quick press joins this one.
        ident = LandRequest("", "")
        landing = LandRun(
            ident.land_id, ident.started_at, asyncio.get_running_loop().create_future()
        )
        self._running[room] = landing
        self.rooms._land_joined.discard(room)
        try:
            checked = await self._zof_checks(room)
            if checked and confirmed is not None:
                # The person OKed an unchecked Land, not a check they may pay for.
                raise ZofNeutralError(LAND_ZOF_JOINED, code=ErrorCode.CONFLICT)
            if not checked and confirmed is None:
                raise ZofNeutralError(LAND_CONFIRM, code=ErrorCode.CONFLICT)
            agents, folder, head = await self._ready(app, conv) if checked else ([], "", "")
        except BaseException as exc:
            landing.done.set_result(False)
            self._forget(room, landing)
            if isinstance(exc, Exception) and room in self.rooms._land_joined:
                # A press that joined got 202, so the room says why Land didn't start.
                why = str(exc) if isinstance(exc, ZofNeutralError) else _NOT_STARTED
                try:
                    await self._refuse(room, why, ident)
                except Exception:
                    # Never let the notice replace the refusal this caller gets.
                    _logger.exception("land notice failed room=%s", room)
            raise
        finally:
            self.rooms._land_joined.discard(room)
        request = LandRequest(folder, head, ident.started_at, ident.land_id, message)
        work = (
            self._land_confirmed(app, room, confirmed, request, actor)
            if confirmed is not None
            else self._check_then_land(app, room, agents, request, actor)
        )
        task = asyncio.create_task(
            self._to_the_end(room, work, request),
            name=f"neutral-room-land-{room}",
        )
        rooms._tasks.add(task)
        task.add_done_callback(rooms._tasks.discard)
        task.add_done_callback(lambda done: _settle(landing.done, done))
        task.add_done_callback(lambda _: self._forget(room, landing))
        return landing

    def _forget(self, room: str, landing: LandRun) -> None:
        if self._running.get(room) is landing:
            del self._running[room]

    async def _zof_checks(self, room: str) -> bool:
        """Whether Zof must check this room's work; ``False`` when verification isn't set up
        here or the repository isn't connected to Zof.

        Raises when verification is set up but can't answer: an outage never allows an
        unchecked Land.
        """
        from zof_neutral.server import zof_repository_binding as binding
        from zof_neutral.server import zof_verification

        rooms = self.rooms
        if rooms.start_posted_check is None or not zof_verification.verification_configured():
            if zof_verification.verification_started():
                raise ZofNeutralError(LAND_ZOF_BROKEN, code=ErrorCode.CONFLICT)
            return False
        answer = await rooms.room_binding(room)
        if isinstance(answer, binding.CouldntCheck) and answer.reason in _CONTROL_PLANE_WAITS:
            waiting = RetryLater(LAND_SERVICE_DOWN)
            if answer.retry_after is not None:
                waiting.retry_after = max(1, math.ceil(answer.retry_after))
            raise waiting
        if isinstance(answer, binding.CouldntCheck):
            raise ZofNeutralError(answer.message, code=ErrorCode.CONFLICT)
        if isinstance(answer, binding.Allowed):
            return True
        if answer is None or isinstance(answer, binding.NotBound | binding.NotConnected):
            if not binding.lookup_configured():
                raise ZofNeutralError(LAND_ZOF_NO_LOOKUP, code=ErrorCode.CONFLICT)
            return False
        raise ZofNeutralError(LAND_UNCHECKABLE, code=ErrorCode.CONFLICT)

    async def _awake_folder(self, app: Any, conv: Conversation) -> str:
        """The room's folder, once the room's own runner answers; only it may write there."""
        deadline = time.monotonic() + _WAKE_WAIT_S
        while True:
            try:
                answer = await self.rooms._folder_answer(app, conv.id)
                break
            except RetryLater:
                if time.monotonic() > deadline:
                    raise
                await asyncio.sleep(_WAKE_POLL_S)
        if answer is None:
            raise RetryLater(LAND_OFFLINE)
        return await self.rooms.room_folder(app, conv)

    async def _local_work(self, app: Any, conv: Conversation) -> LocalWork:
        """The agents' work now, combined on the room's computer, or why it can't land."""
        from zof_neutral.server import zof_verification

        rooms = self.rooms
        room = conv.id
        fresh = await asyncio.to_thread(rooms.store.get_conversation, room) or conv
        # An agent that handed its work on shares its successor's branch.
        agents = [a for a in rooms.room_agents(fresh) if a.session_id is not None and not a.idle]
        if not any(not agent.default for agent in agents):
            raise ZofNeutralError(LAND_NOTHING, code=ErrorCode.CONFLICT)
        folder = await self._awake_folder(app, fresh)
        commits: dict[str, str] = {}
        for agent in agents:
            if agent.session_id == room:
                # Without its own copy, the room's agent has no work outside the folder.
                continue
            snap = await rooms._awake_snapshot(app, room, agent)
            commit = snap.get("commit") if snap else None
            if not isinstance(commit, str):
                why = (snap or {}).get("error") or f"{agent.name}'s computer isn't connected."
                raise ZofNeutralError(
                    f"Couldn't read {agent.name}'s change: {why}", code=ErrorCode.CONFLICT
                )
            commits[agent.key] = commit
        answer = await rooms._runner_call(
            room, "combine_local", {"folder": folder, "commits": commits}
        )
        if answer is None:
            raise RetryLater(LAND_OFFLINE)
        error = answer.get("error")
        if isinstance(error, str) and error.startswith(UNLANDED_CHANGES):
            # Already says what blocks Land and what to do; a prefix would only bury it.
            raise ZofNeutralError(error, code=ErrorCode.CONFLICT)
        if answer.get("checked") is not True:
            raise ZofNeutralError(
                "Couldn't check the agents' work for conflicts: "
                + _unchecked_reason(answer, local=True),
                code=ErrorCode.CONFLICT,
            )
        if (
            answer.get("github") is not False
            and zof_verification.verification_configured()
            and await rooms.room_binding(room) is None
        ):
            # Zof runs here, but nothing says whether it's connected to this GitHub repository.
            raise ZofNeutralError(LAND_UNCHECKABLE, code=ErrorCode.CONFLICT)
        names = {agent.key: agent.name for agent in agents}
        refusal = _local_conflicts(answer, names)
        if refusal is not None:
            raise ZofNeutralError(refusal, code=ErrorCode.CONFLICT)
        if not answer.get("branch"):
            raise ZofNeutralError(
                "The room folder isn't on a branch. Check out its branch first.",
                code=ErrorCode.CONFLICT,
            )
        if answer.get("agents") == {}:
            raise ZofNeutralError(LAND_NOTHING, code=ErrorCode.CONFLICT)
        status = {
            agent.key: await asyncio.to_thread(rooms.agent_status, room, agent) for agent in agents
        }
        work = _parse_local_work(room, folder, answer, names, status)
        if work is None:
            raise ZofNeutralError(LAND_OFFLINE, code=ErrorCode.CONFLICT)
        return work

    async def _land_confirmed(
        self, app: Any, room: str, confirmed: str, land: LandRequest, actor: str
    ) -> bool:
        """Land work Zof hasn't checked, only if it is still exactly what the person OKed."""
        conv = await asyncio.to_thread(self.rooms.store.get_conversation, room)
        try:
            if conv is None:
                raise ZofNeutralError(LAND_OFFLINE, code=ErrorCode.CONFLICT)
            work = await self._local_work(app, conv)
            if work.confirm != confirmed:
                raise ZofNeutralError(LAND_CHANGED, code=ErrorCode.CONFLICT)
            # Waking and combining take a while: Zof may have been connected since.
            if await self._zof_checks(room):
                raise ZofNeutralError(LAND_ZOF_JOINED, code=ErrorCode.CONFLICT)
        except ZofNeutralError as exc:
            await self._refuse(room, str(exc), land)
            return False
        land.folder, land.head = work.folder, work.head
        return await self._write(room, work.commit, work.names, actor, land, checked=False)

    async def _ready(self, app: Any, conv: Conversation) -> tuple[list[Any], str, str]:
        """The agents and the folder's current commit, or a sentence why Land can't start."""
        rooms = self.rooms
        room = conv.id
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
                f"{UNLANDED_CHANGES}. {UNLANDED_HOW}",
                code=ErrorCode.CONFLICT,
            )
        return agents, folder, head

    async def _to_the_end(
        self, room: str, work: Coroutine[Any, Any, bool], land: LandRequest
    ) -> bool:
        """Run one Land to an end everyone sees, even when it is stopped or breaks."""
        try:
            return await work
        except asyncio.CancelledError:
            try:
                if land.landed is not None:
                    sentence, commit, checked = land.landed
                    await self._end(room, land, "landed", sentence, commit, checked=checked)
                else:
                    await self._refuse(room, _STOPPED, land)
            except BaseException:
                _logger.warning("land stop notice failed room=%s", room, exc_info=True)
            raise
        except Exception:
            _logger.exception("room land failed room=%s", room)
            if not land.ended:
                await self._refuse(room, "Land didn't run because something went wrong.", land)
            return False

    async def _check_then_land(
        self, app: Any, room: str, agents: list[Any], land: LandRequest, actor: str
    ) -> bool:
        outcome: CheckOutcome | None = None
        # A check already running (a retest) is joined, never paid for twice.
        running = self.rooms.running_check(room)
        if running is not None:
            await asyncio.wait({running})
            joined = None if running.cancelled() else running.result()
            if joined is not None and await self._still_current(room, agents, joined):
                outcome = joined
        if outcome is None:
            outcome = await self.rooms.combined_check(app, room, agents, land_id=land.land_id)
        return await self.after_check(room, outcome, actor, land=land)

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
            await self._refuse(room, self._not_passed(status), land)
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
                land,
            )
            return False
        return await self._write(room, commit, status.names, actor, land, checked=True)

    async def _write(
        self,
        room: str,
        commit: str,
        names: tuple[str, ...],
        actor: str | None,
        land: LandRequest,
        *,
        checked: bool,
    ) -> bool:
        """Land *commit*'s files in the room folder as one commit and say so; its only writer.

        A runner without one-commit Land fast-forwards instead; both land exactly *commit*'s files.
        """
        conv = await asyncio.to_thread(self.rooms.store.get_conversation, room)
        if conv is not None:
            names = credited(self.rooms.room_agents(conv), names)
        message = land.message
        if message is None:
            message = await self.default_message(conv, names) if conv else land_message(names, [])
        answer = await self.rooms._runner_call(
            room,
            "land",
            {
                "folder": land.folder,
                "commit": commit,
                "expected_head": land.head,
                "message": message,
                "author": await self._author(actor),
            },
        )
        refusal = _refusal(answer, commit)
        if refusal is not None:
            await self._refuse(room, refusal, land)
            return False
        assert answer is not None
        # What the folder is on now: the one Land commit, or *commit* from an older runner.
        commit = str(answer["landed"])
        # The folder moved: from here the end is "landed", whatever the bookkeeping does.
        land.landed = (_said(names, "Someone", checked=checked), commit, checked)
        sentence = await self._landed_sentence(names, actor, checked=checked)
        sentence += _left_out(answer.get("withheld"))
        land.landed = (sentence, commit, checked)
        try:
            await self.rooms.post_zof(room, sentence)
        except Exception:
            _logger.exception("land notice failed room=%s", room)
        try:
            branch = str(answer.get("branch") or "")
            await self._record_landing(room, commit, actor, branch, checked=checked)
        except Exception:
            _logger.exception("land record failed room=%s", room)
        await self._end(room, land, "landed", sentence, commit, checked=checked)
        return True

    async def _refuse(self, room: str, sentence: str, land: LandRequest) -> None:
        if land.ended:
            return
        await self.rooms.post_zof(room, sentence)
        await self._end(room, land, "refused", sentence, None)

    async def _end(
        self,
        room: str,
        land: LandRequest,
        outcome: str,
        sentence: str,
        commit: str | None,
        *,
        checked: bool | None = None,
    ) -> None:
        """One structured end per Land run, so clients never match Zof's sentences."""
        if land.ended:
            return
        land.ended = True
        resource = {
            "land_id": land.land_id,
            "outcome": outcome,
            "sentence": sentence,
            "commit": commit,
            "started_at": land.started_at,
            # True only for work Zof's check passed; null when nothing landed.
            "checked": checked,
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
        try:
            session_stream.publish(
                room, {"type": LAND_ENDED_STREAM, "conversation_id": room, **resource}
            )
        except Exception:
            # Stored already; reconnecting clients read it from the room's items.
            _logger.warning("land end publish failed room=%s", room, exc_info=True)

    async def _author(self, actor: str | None) -> dict[str, str] | None:
        """The person the Land commit names; ``None`` lets the folder's own git identity sign."""
        if not actor or actor == RESERVED_USER_LOCAL:
            return None
        try:
            people = await asyncio.to_thread(_display_names, self.rooms.permissions, [actor])
            name = _readable(people.get(actor) or actor)
        except Exception:
            _logger.warning("land author lookup failed", exc_info=True)
            name = _readable(actor)
        name = "".join(char for char in name if char.isprintable() and char not in "<>").strip()
        if _EMAIL.fullmatch(actor):
            email = actor
        else:
            # A username sign-in has no email; a reserved address still names who it was.
            email = re.sub(r"[^A-Za-z0-9._-]", "-", actor)[:64] + "@neutral.invalid"
        return {"name": (name or "Neutral user")[:120], "email": email}

    @staticmethod
    def _not_passed(status: CheckOutcome | None) -> str:
        if status is not None and status.status == "unpublished":
            return LAND_UNCHECKABLE
        return _NOT_PASSED.get(status.status if status else "", _NOT_RUN)

    async def _landed_sentence(
        self, names: tuple[str, ...], actor: str | None, *, checked: bool
    ) -> str:
        name = "Someone"
        if actor == RESERVED_USER_LOCAL:
            # Without accounts there is one person, who has no display name.
            name = "You"
        elif actor:
            try:
                people = await asyncio.to_thread(_display_names, self.rooms.permissions, [actor])
                name = _readable(people.get(actor, actor))
            except Exception:
                _logger.warning("land name lookup failed", exc_info=True)
                name = _readable(actor)
        return _said(names, name, checked=checked)

    async def _record_landing(
        self, room: str, commit: str, actor: str | None, branch: str, *, checked: bool
    ) -> None:
        rooms = self.rooms
        # The label first: agents read it before each turn to catch up with this Land.
        if not await self._write_landed_label(room, branch, commit):
            await rooms.post_zof(room, LANDED_NOT_RECORDED)
        conv = await asyncio.to_thread(rooms.store.get_conversation, room)
        keys = [agent.key for agent in rooms.room_agents(conv)] if conv is not None else []
        item = NewConversationItem(
            response_id=DIRECT_RESPONSE_PREFIX + uuid4().hex,
            type="resource_event",
            data=ResourceEventData(
                event_type=LANDED_EVENT,
                resource_type=LANDED_RESOURCE,
                resource_id=room,
                resource={
                    "commit": commit,
                    "branch": branch,
                    "by": actor,
                    "agents": keys,
                    "checked": checked,
                },
            ),
        )
        (stored,) = await asyncio.to_thread(rooms.store.append, room, [item])
        _publish_item(room, stored)

    async def _write_landed_label(self, room: str, branch: str, commit: str) -> bool:
        try:
            label = encode_landed(branch, commit)
        except ValueError:
            _logger.warning("land label refused room=%s", room)
            return False
        for _ in range(2):
            try:
                await asyncio.to_thread(self.rooms.store.set_labels, room, {LANDED_LABEL: label})
                return True
            except Exception:
                _logger.warning("land label not written room=%s", room, exc_info=True)
        return False


def credited(agents: Sequence[RoomAgent], names: tuple[str, ...]) -> tuple[str, ...]:
    """*names*, each after the agents that handed it their work, whose edits its branch holds."""
    listed: list[str] = []
    for name in names:
        agent = next((a for a in agents if a.name == name), None)
        before: list[str] = []
        seen = {agent.key} if agent else set()
        while agent is not None:
            agent = next(
                (a for a in agents if a.idle and a.handed_to == agent.key and a.key not in seen),
                None,
            )
            if agent is not None:
                seen.add(agent.key)
                before.append(agent.name)
        listed += [*reversed(before), name]
    return tuple(dict.fromkeys(listed))


def _listed(names: tuple[str, ...]) -> str:
    """``"A"``, ``"A and B"``, or ``"A, B and C"``."""
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else "".join(names)


def _said(names: tuple[str, ...], name: str, *, checked: bool) -> str:
    """What the room hears once *names*' work landed; unchecked work always says so first."""
    agents = _listed(names) or "the agents"
    owned = f"{agents}'" if agents.endswith("s") else f"{agents}'s"
    if checked:
        return f"{name} landed {owned} work after Zof's check."
    return f"Landed, not checked by Zof. {name} landed {owned} work. Only conflicts were checked."


def land_message(names: tuple[str, ...], paths: list[str]) -> str:
    """A Land commit message: whose work it is, then the files it changes."""
    agents = _listed(tuple(dict.fromkeys(names)))
    lines = [_shorter(f"Land work from {agents}" if agents else "Land the room's work")]
    if paths:
        lines += ["", "Files:", *(_shorter(f"- {path}") for path in paths[:MESSAGE_FILES])]
        if len(paths) > MESSAGE_FILES:
            lines.append(f"- and {len(paths) - MESSAGE_FILES} more")
    return "\n".join(lines)[:MAX_LAND_MESSAGE]


def _left_out(withheld: object) -> str:
    """The landed notice's last sentence: the secret-looking files Land didn't commit."""
    if not isinstance(withheld, list):
        return ""
    paths = [path for path in withheld if isinstance(path, str)]
    if not paths:
        return ""
    more = f" and {len(paths) - MESSAGE_FILES} more" if len(paths) > MESSAGE_FILES else ""
    return f" Left out because they look like secrets: {', '.join(paths[:MESSAGE_FILES])}{more}."


def _shorter(line: str) -> str:
    return line if len(line) <= _LISTED_CHARS else line[: _LISTED_CHARS - 1] + "…"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _local_conflicts(answer: dict[str, Any], names: dict[str, str]) -> str | None:
    """Which agents' work conflicts and where, or ``None`` when all of it merges cleanly."""
    said = []
    if answer.get("pairs"):
        said.append(conflict_notice(answer["pairs"], names))
    for conflict in (answer.get("behind") or [])[:3]:
        name = names.get(conflict["key"], conflict["key"])
        places = ", ".join(
            f"{file['path']}{_span(file.get('lines'))}" for file in conflict["paths"][:3]
        )
        said.append(f"{name}'s work conflicts with the rest of the room's work in {places}.")
    if not said:
        return None
    return "Nothing landed. " + " ".join(said)


def _parse_local_work(
    room: str,
    folder: str,
    answer: dict[str, Any],
    names: dict[str, str],
    status: dict[str, str],
) -> LocalWork | None:
    """The runner's clean combination, or ``None`` when its answer is incomplete."""
    head, commit, tree = (answer.get(key) for key in ("head", "commit", "tree"))
    changed, total = answer.get("agents"), answer.get("total")
    if not (
        isinstance(head, str)
        and isinstance(commit, str)
        and isinstance(tree, str)
        and isinstance(changed, dict)
        and isinstance(total, dict)
        and head
        and commit
        and tree
        and set(changed) <= set(names)
    ):
        return None
    branch = str(answer.get("branch") or "")
    agents = tuple(
        {"key": key, "name": names[key], "working": status[key] == "working", **counts}
        for key, counts in changed.items()
    )
    # Trees, not commits: snapshotting the same files again makes a new commit.
    identity = json.dumps([room, folder, branch, head, tree, sorted(changed)])
    confirm = hashlib.sha256(identity.encode()).hexdigest()
    raw = answer.get("withheld")
    withheld = (
        tuple(path for path in raw if isinstance(path, str)) if isinstance(raw, list) else ()
    )
    return LocalWork(folder, head, commit, branch, agents, total, confirm, withheld)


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
    landed = answer.get("landed")
    # One-commit Land answers with its own commit and the combined one it took the files from.
    squashed = answer.get("combined") == commit and isinstance(landed, str) and len(landed) == 40
    if landed != commit and not squashed:
        return "Land didn't finish: the room folder isn't on the combined work. Check it."
    return None


def _settle(landing: asyncio.Future[bool], task: asyncio.Task[bool]) -> None:
    if landing.done():
        return
    if task.cancelled() or task.exception() is not None:
        landing.set_result(False)
    else:
        landing.set_result(task.result())
