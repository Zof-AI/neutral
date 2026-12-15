"""The people and coding agents in a Neutral room: adding, removing and handing off an agent."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import MAX_PATHS
from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, AuthProvider
from zof_neutral.server.neutral_room_brief import BRIEF_CAP
from zof_neutral.server.neutral_room_changes import (
    RoomChanges,
    RoomChangesReader,
    RoomFileChange,
)
from zof_neutral.server.neutral_room_feed import RoomFeed, room_feed
from zof_neutral.server.neutral_room_handoff import (
    PERSON_ONLY,
    HandoffTarget,
    handoff_draft,
)
from zof_neutral.server.neutral_room_land import RoomLand
from zof_neutral.server.neutral_room_lanes import stop_agent, stop_all_agents
from zof_neutral.server.neutral_room_undo import RoomUndo, undo_agent_work
from zof_neutral.server.neutral_rooms import MEMBER_ROOM_LABEL, RoomService, room_settings
from zof_neutral.server.routes._agent_origin import is_agent_connection
from zof_neutral.server.routes._auth_helpers import get_user_id, require_access
from zof_neutral.stores import ConversationStore
from zof_neutral.stores.permission_store import PermissionStore
from zof_neutral.util.uuid import parse_uuid

STOP_REFUSALS = ("Only a person can stop an agent.", "Sign in to stop an agent.")


class AddRoomAgent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    harness: str
    # A model the agent's own login can use, e.g. when its default needs another plan.
    model: str | None = Field(default=None, min_length=1, max_length=64)
    # Its name in the room, e.g. "frontend"; tags and its branch use it.
    name: str | None = Field(default=None, min_length=1, max_length=64)


class LandStarted(BaseModel):
    """A Land run is checking the work; its ``room.land_ended`` event carries ``land_id``."""

    landing: bool = True
    land_id: str
    started_at: str


class HandoffDraft(BaseModel):
    """The brief the next agent gets, and its size as the dialog shows it."""

    brief: str
    chars: int
    tokens: int


class StartHandoff(BaseModel):
    """A person's Start: the next agent and the brief they reviewed."""

    model_config = ConfigDict(extra="forbid")
    harness: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=64)
    # Another of the person's computers; left out keeps the work on this one.
    host_id: str | None = Field(default=None, min_length=1, max_length=64)
    model: str | None = Field(default=None, min_length=1, max_length=64)
    # Left out, the server builds the draft; an edited one over the cap is refused with its size.
    brief: str | None = Field(default=None, max_length=BRIEF_CAP * 4)
    with_diff: bool = False


class AgentsStopped(BaseModel):
    """The agents told to stop, by key, and those that couldn't be reached."""

    stopped: list[str]
    failed: list[str] = []


class UndoAgentWork(BaseModel):
    """The files to put back, and the work (from ``/changes``) the person was shown."""

    model_config = ConfigDict(extra="forbid")
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    paths: list[Annotated[str, Field(min_length=1, max_length=4096)]] = Field(
        min_length=1, max_length=MAX_PATHS
    )


class RoomSettingsPatch(BaseModel):
    """A change to the room's settings; a field left out keeps its value."""

    model_config = ConfigDict(extra="forbid")
    # Share every agent's turn through the folder's remote.
    push: bool | None = None
    # The branch new agents start from; null starts them from the folder's branch.
    base: str | None = Field(default=None, min_length=1, max_length=200)


def register_room_routes(
    router: APIRouter,
    store: ConversationStore,
    auth: AuthProvider | None,
    permissions: PermissionStore | None,
    rooms: RoomService,
) -> None:
    router.add_event_handler("shutdown", rooms.shutdown)
    land = RoomLand(rooms)
    changes = RoomChangesReader(rooms)

    async def room_for(request: Request, session_id: str, level: int) -> tuple[Any, str | None]:
        room = parse_uuid(session_id)
        if room is None:
            raise ZofNeutralError("Session not found", code=ErrorCode.NOT_FOUND)
        user_id = get_user_id(request, auth)
        await require_access(user_id, room, level, permissions, store)
        conv = await asyncio.to_thread(store.get_conversation, room)
        if conv is None or conv.labels.get(MEMBER_ROOM_LABEL):
            # A member agent's own session is not a room.
            raise ZofNeutralError("Session not found", code=ErrorCode.NOT_FOUND)
        return conv, user_id

    async def person_in_room(
        request: Request,
        session_id: str,
        person_only: str = PERSON_ONLY,
        signed_out: str = "Sign in to hand off an agent's work.",
    ) -> tuple[Any, str]:
        # An agent's request never does this, even with its person's sign-in.
        if is_agent_connection(request):
            raise ZofNeutralError(person_only, code=ErrorCode.FORBIDDEN)
        conv, user_id = await room_for(request, session_id, LEVEL_EDIT)
        if user_id is None:
            raise ZofNeutralError(signed_out, code=ErrorCode.FORBIDDEN)
        return conv, user_id

    @router.get("/sessions/{session_id}/members")
    async def room_members(request: Request, session_id: str) -> dict[str, Any]:
        conv, user_id = await room_for(request, session_id, LEVEL_READ)
        return await asyncio.to_thread(
            rooms.members,
            conv,
            user_id,
            agent_store=getattr(request.app.state, "agent_store", None),
        )

    @router.post("/sessions/{session_id}/agents", status_code=201)
    async def add_room_agent(
        request: Request, session_id: str, body: AddRoomAgent
    ) -> dict[str, Any]:
        conv, user_id = await room_for(request, session_id, LEVEL_EDIT)
        if user_id is None:
            raise ZofNeutralError("Sign in to add an agent.", code=ErrorCode.FORBIDDEN)
        agent = await rooms.add(
            conv,
            user_id,
            body.harness,
            body.model,
            name=body.name,
            agent_store=getattr(request.app.state, "agent_store", None),
            app=request.app,
        )
        owner = await asyncio.to_thread(rooms.owner, conv.id)
        return await asyncio.to_thread(rooms.describe, conv.id, agent, user_id, owner)

    @router.delete("/sessions/{session_id}/agents/{key}", status_code=204)
    async def remove_room_agent(request: Request, session_id: str, key: str) -> Response:
        conv, user_id = await room_for(request, session_id, LEVEL_EDIT)
        if user_id is None:
            raise ZofNeutralError("Sign in to remove an agent.", code=ErrorCode.FORBIDDEN)
        await rooms.remove(request.app, conv, user_id, key)
        return Response(status_code=204)

    @router.get("/sessions/{session_id}/room-settings")
    async def get_room_settings(request: Request, session_id: str) -> dict[str, Any]:
        conv, _ = await room_for(request, session_id, LEVEL_READ)
        settings = room_settings(conv.labels)
        return {"push": settings.push, "base": settings.base}

    @router.patch("/sessions/{session_id}/room-settings")
    async def patch_room_settings(
        request: Request, session_id: str, body: RoomSettingsPatch
    ) -> dict[str, Any]:
        conv, _ = await room_for(request, session_id, LEVEL_MANAGE)
        settings = await rooms.update_settings(
            conv,
            push=body.push,
            base=body.base,
            clear_base="base" in body.model_fields_set and body.base is None,
        )
        return {"push": settings.push, "base": settings.base}

    @router.get("/sessions/{session_id}/agents/work")
    async def room_agents_work(request: Request, session_id: str) -> dict[str, Any]:
        """What each agent is changing, and the last conflicts found between them."""
        conv, _ = await room_for(request, session_id, LEVEL_READ)
        conflicts = await asyncio.to_thread(rooms.conflicts, conv.id)
        return {"paths": rooms.changed_paths(conv.id), "conflicts": conflicts}

    @router.get("/sessions/{session_id}/changes")
    async def room_changes(request: Request, session_id: str) -> RoomChanges:
        """The room's work that hasn't landed, by file, with the agents that changed each."""
        conv, user_id = await room_for(request, session_id, LEVEL_READ)
        return await changes.changes(conv, user_id)

    @router.get("/sessions/{session_id}/changes/file")
    async def room_changed_file(
        request: Request,
        session_id: str,
        path: Annotated[str, Query(min_length=1, max_length=4096)],
        author: Annotated[str, Query(min_length=1, max_length=80)],
    ) -> RoomFileChange:
        """One agent's version of a file beside the version its work started from."""
        conv, _ = await room_for(request, session_id, LEVEL_READ)
        return await changes.file(conv, path, author)

    @router.get("/sessions/{session_id}/activity")
    async def room_activity(
        request: Request,
        session_id: str,
        after: Annotated[str | None, Query(min_length=1, max_length=80)] = None,
    ) -> RoomFeed:
        """Who changed, landed or handed off what, newest first; *after* reads older entries."""
        conv, _ = await room_for(request, session_id, LEVEL_READ)
        return await asyncio.to_thread(room_feed, rooms, conv, after)

    @router.post("/sessions/{session_id}/land", status_code=202)
    async def land_room(request: Request, session_id: str) -> LandStarted:
        """Check the agents' combined work with Zof, then land it in the room's folder."""
        conv, user_id = await room_for(request, session_id, LEVEL_MANAGE)
        if user_id is None:
            raise ZofNeutralError("Sign in to land work.", code=ErrorCode.FORBIDDEN)
        run = await land.start(request.app, conv, user_id)
        return LandStarted(land_id=run.land_id, started_at=run.started_at)

    @router.get("/sessions/{session_id}/agents/{key}/handoff")
    async def room_agent_handoff_draft(
        request: Request, session_id: str, key: str, with_diff: bool = False
    ) -> HandoffDraft:
        """The brief for handing this agent's work on, for the person who added it only."""
        conv, user_id = await person_in_room(request, session_id)
        draft = await handoff_draft(rooms, request.app, conv, key, user_id, with_diff=with_diff)
        return HandoffDraft(**draft)

    @router.post("/sessions/{session_id}/agents/stop")
    async def stop_room_agents(request: Request, session_id: str) -> AgentsStopped:
        """Stop every working agent; the room's owner only."""
        conv, user_id = await person_in_room(request, session_id, *STOP_REFUSALS)
        stopped, failed = await stop_all_agents(rooms, request.app, conv, user_id)
        return AgentsStopped(stopped=stopped, failed=failed)

    @router.post("/sessions/{session_id}/agents/{key}/stop")
    async def stop_room_agent(request: Request, session_id: str, key: str) -> AgentsStopped:
        """Stop this agent's turn; it stays in the room with its work so far."""
        conv, user_id = await person_in_room(request, session_id, *STOP_REFUSALS)
        await stop_agent(rooms, request.app, conv, key, user_id)
        return AgentsStopped(stopped=[key])

    @router.post("/sessions/{session_id}/agents/{key}/undo")
    async def undo_room_agent_work(
        request: Request, session_id: str, key: str, body: UndoAgentWork
    ) -> RoomUndo:
        """Put files in this agent's copy back; its adder or the room's owner only."""
        conv, user_id = await person_in_room(
            request,
            session_id,
            "Only a person can undo an agent's work.",
            "Sign in to undo an agent's work.",
        )
        paths = list(dict.fromkeys(body.paths))
        result = await undo_agent_work(rooms, request.app, conv, key, user_id, body.commit, paths)
        changes.forget(conv.id)
        return result

    @router.post("/sessions/{session_id}/agents/{key}/handoff", status_code=201)
    async def start_room_agent_handoff(
        request: Request, session_id: str, key: str, body: StartHandoff
    ) -> dict[str, Any]:
        """The adder's Start: checkpoint the agent's work and start the next agent on it.

        Only the person who added the agent may, so the next agent runs and spends as them.
        """
        conv, user_id = await person_in_room(request, session_id)
        brief = body.brief
        if brief is None:
            draft = await handoff_draft(
                rooms, request.app, conv, key, user_id, with_diff=body.with_diff
            )
            brief = str(draft["brief"])
        target = HandoffTarget(body.harness, body.name, body.model, body.host_id)
        agent = await rooms.start_handoff(request, conv, key, target, brief, user_id)
        owner = await asyncio.to_thread(rooms.owner, conv.id)
        return await asyncio.to_thread(rooms.describe, conv.id, agent, user_id, owner)
