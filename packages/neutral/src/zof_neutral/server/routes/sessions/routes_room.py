"""The people and coding agents in a Neutral room: adding, removing and handing off an agent."""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF, MAX_PATHS
from zof_neutral.server.auth import (
    LEVEL_EDIT,
    LEVEL_MANAGE,
    LEVEL_READ,
    AuthProvider,
    UnifiedAuthProvider,
)
from zof_neutral.server.neutral_room_brief import BRIEF_CAP
from zof_neutral.server.neutral_room_bring import bring_in_preview, start_bring_in
from zof_neutral.server.neutral_room_changes import (
    RoomChanges,
    RoomChangesReader,
    RoomFileChange,
)
from zof_neutral.server.neutral_room_feed import RoomFeed, room_feed
from zof_neutral.server.neutral_room_handoff import (
    HandoffTarget,
    handoff_draft,
    handoff_models,
)
from zof_neutral.server.neutral_room_land import (
    LAND_MESSAGE_TOO_LONG,
    MAX_LAND_MESSAGE,
    RoomLand,
)
from zof_neutral.server.neutral_room_lanes import stop_agent, stop_all_agents
from zof_neutral.server.neutral_room_requests import APPROVE_IN_BROWSER, RoomRequests, waiting_for
from zof_neutral.server.neutral_room_switch import as_ordinary_chat, requests_expired_before
from zof_neutral.server.neutral_room_take import TakenWork, take_work
from zof_neutral.server.neutral_room_undo import RoomUndo, undo_agent_work
from zof_neutral.server.neutral_rooms import MEMBER_ROOM_LABEL, RoomService, room_settings
from zof_neutral.server.routes._agent_origin import is_agent_connection
from zof_neutral.server.routes._auth_helpers import (
    get_user_id,
    require_access,
    require_workspace_files,
)
from zof_neutral.server.routes._browser_session import needs_person, require_person, session_page
from zof_neutral.session_import.models import ImportSource
from zof_neutral.stores import ConversationStore
from zof_neutral.stores.permission_store import PermissionStore
from zof_neutral.util.uuid import parse_uuid


class AgentsStopped(BaseModel):
    """The agents told to stop, by key, and those that couldn't be reached."""

    stopped: list[str]
    failed: list[str] = []
    # Why each failed agent wasn't stopped, by key, so the person sees the real reason.
    reasons: dict[str, str] = {}


class UndoAgentWork(BaseModel):
    """The files to put back, and the work (from ``/changes``) the person was shown."""

    model_config = ConfigDict(extra="forbid")
    commit: str = Field(pattern=r"^[0-9a-f]{40}$")
    paths: list[Annotated[str, Field(min_length=1, max_length=4096)]] = Field(
        min_length=1, max_length=MAX_PATHS
    )


class AddRoomAgent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    harness: str
    # A model the agent's own login can use, e.g. when its default needs another plan.
    model: str | None = Field(default=None, min_length=1, max_length=64)
    # Its name in the room, e.g. "Menu finisher"; tags use it and its branch uses its slug.
    name: str | None = Field(default=None, min_length=1, max_length=64)


class LandStarted(BaseModel):
    """A Land run is checking the work; its ``room.land_ended`` event carries ``land_id``."""

    landing: bool = True
    land_id: str
    started_at: str


class LandPress(BaseModel):
    """A press of Land; ``confirm`` is the preview a person OKed for an unchecked Land."""

    model_config = ConfigDict(extra="forbid")
    confirm: str | None = Field(default=None, min_length=1, max_length=64)
    # The Land commit's message as the person edited it; the default when left out.
    message: str | None = Field(default=None, min_length=1, max_length=100_000)


class LandingAgent(BaseModel):
    """What one agent's work adds to the room folder."""

    key: str
    name: str
    working: bool
    files: int
    added: int
    removed: int


class LandPreview(BaseModel):
    """What an unchecked Land would land; ``confirm`` is null when no one needs to OK it."""

    confirm: str | None = None
    # A Land runs already, so a press joins it.
    running: bool = False
    agents: list[LandingAgent] = Field(default_factory=list)
    files: int = 0
    added: int = 0
    removed: int = 0
    # The Land commit message the dialog starts from; empty while a Land runs.
    message: str = ""
    # Secret-looking files the agents changed, which Land leaves out.
    withheld: list[str] = Field(default_factory=list)


class HandoffDraft(BaseModel):
    """The brief the next agent gets, and its size as the dialog shows it."""

    brief: str
    chars: int
    tokens: int


class HandoffModel(BaseModel):
    id: str
    name: str


class HandoffModels(BaseModel):
    """Models the room's computer confirms for the next agent; the default needs none."""

    models: list[HandoffModel]


class DecideRequest(BaseModel):
    """The answer of the person who added the agent; the server runs the text it stored."""

    model_config = ConfigDict(extra="forbid")
    decision: Literal["approve", "decline"]
    # The digest on the card the person answered.
    request_digest: str | None = Field(default=None, max_length=64)


class RequestDecided(BaseModel):
    id: str
    status: Literal["approved", "declined"]


class WaitingRequest(BaseModel):
    id: str
    agent: str
    agent_name: str
    from_name: str
    created_at: str
    expires_at: str


class WaitingRequests(BaseModel):
    """Requests waiting for the caller's OK; only a signed-in browser shows their text or decides."""

    requests: list[WaitingRequest]
    decide_in_browser: bool = True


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
    # The person's choice to end a background command; without it such a hand-off is refused.
    stop_background: bool = False
    # The person's choice to end the agent's running turn; without it such a hand-off is refused.
    stop_turn: bool = False


class BringInSource(BaseModel):
    """A session on one of the caller's own computers, as its local import lists it."""

    model_config = ConfigDict(extra="forbid")
    host_id: str = Field(min_length=1, max_length=64)
    source: ImportSource
    session_id: str = Field(min_length=1, max_length=128)
    # The person's choice to send the brief without the folder's files.
    brief_only: bool = False


class BringInFile(BaseModel):
    """One file the folder's work changes; counts are null for a binary file."""

    path: str
    added: int | None = None
    removed: int | None = None


class BringInDraft(BaseModel):
    """The brief, its size, and whether the session's folder can come in with it."""

    brief: str
    chars: int
    tokens: int
    workspace: str | None
    same_repo: bool
    # Why only the brief can come in; null when the folder comes too.
    brief_only_reason: str | None
    # New or changed files that stay behind because they look like secrets.
    withheld: list[str] = []
    # What the folder held when reviewed; Start copies exactly this or refuses.
    tree: str | None = None
    # The files that come in, with their line counts, as the room's computer listed them.
    files: list[BringInFile] = []


class StartBringIn(BringInSource):
    """A person's Start: the agent that takes the work on, and the brief they reviewed."""

    harness: str = Field(min_length=1, max_length=64)
    name: str | None = Field(default=None, min_length=1, max_length=64)
    model: str | None = Field(default=None, min_length=1, max_length=64)
    # The brief the person reviewed; an edited one over the cap is refused with its size.
    brief: str = Field(min_length=1, max_length=BRIEF_CAP * 4)
    # The preview's tree; required unless only the brief comes in.
    tree: str | None = Field(default=None, pattern=r"^[0-9a-f]{40}$")


class TakeWork(BaseModel):
    """What to take home, and the commits the caller's checkout already has."""

    model_config = ConfigDict(extra="forbid")
    # An agent's key or name; left out, the room's landed work.
    agent: str | None = Field(default=None, min_length=1, max_length=120)
    have: list[Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]] = Field(
        min_length=1, max_length=64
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

    def require_rooms() -> None:
        if not rooms.collaboration:
            raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)

    def person_decides(request: Request, session_id: str, action: str) -> None:
        require_person(request, auth, action, session_page(session_id))

    async def person_in_room(request: Request, session_id: str) -> tuple[Any, str]:
        conv, user_id = await room_for(request, session_id, LEVEL_EDIT)
        person_decides(request, session_id, "hand off an agent's work")
        if user_id is None:
            raise ZofNeutralError("Sign in to hand off an agent's work.", code=ErrorCode.FORBIDDEN)
        return conv, user_id

    async def person_acting(request: Request, session_id: str, action: str) -> tuple[Any, str]:
        """A signed-in person with edit access, never an agent's or a program's token."""
        conv, user_id = await room_for(request, session_id, LEVEL_EDIT)
        person_decides(request, session_id, action)
        if user_id is None:
            raise ZofNeutralError(f"Sign in to {action}.", code=ErrorCode.FORBIDDEN)
        require_rooms()
        return conv, user_id

    async def files_allowed(user_id: str | None, conv: Any) -> bool:
        try:
            await asyncio.to_thread(require_workspace_files, user_id, conv, permissions, store)
        except ZofNeutralError:
            return False
        return True

    async def person_in_browser(request: Request, session_id: str) -> tuple[Any, str]:
        """The signed-in person, proven by their browser's own sign-in.

        Agents, runners and command-line tools can hold a token for the same person, so a
        token is never enough to approve work that runs on that person's account.
        """
        conv, user_id = await room_for(request, session_id, LEVEL_EDIT)
        if (
            is_agent_connection(request)
            or not isinstance(auth, UnifiedAuthProvider)
            or user_id is None
            or not auth.has_browser_session(request, user_id)
        ):
            raise ZofNeutralError(APPROVE_IN_BROWSER, code=ErrorCode.FORBIDDEN)
        return conv, user_id

    @router.get("/sessions/{session_id}/members")
    async def room_members(request: Request, session_id: str) -> dict[str, Any]:
        conv, user_id = await room_for(request, session_id, LEVEL_READ)
        on = rooms.collaboration
        # Opening the room finishes any turn a restart cut off, in the background.
        await rooms.recover_turns(conv)
        members = await asyncio.to_thread(
            rooms.members,
            conv if on else as_ordinary_chat(conv),
            user_id,
            agent_store=getattr(request.app.state, "agent_store", None),
            host_store=getattr(request.app.state, "host_store", None),
            files=await files_allowed(user_id, conv),
        )
        # No agent can join while rooms are off, and there is no agents' work to share.
        return members if on else {**members, "addable": [], "can_manage": False}

    @router.post("/sessions/{session_id}/agents", status_code=201)
    async def add_room_agent(
        request: Request, session_id: str, body: AddRoomAgent
    ) -> dict[str, Any]:
        conv, user_id = await room_for(request, session_id, LEVEL_EDIT)
        if user_id is None:
            raise ZofNeutralError("Sign in to add an agent.", code=ErrorCode.FORBIDDEN)
        person_decides(request, session_id, "add an agent to this room")
        require_rooms()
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
        person_decides(request, session_id, "remove an agent from this room")
        require_rooms()
        await rooms.remove(request.app, conv, user_id, key, announce=True)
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
        person_decides(request, session_id, "change this room's settings")
        require_rooms()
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
        conv, user_id = await room_for(request, session_id, LEVEL_READ)
        try:
            await asyncio.to_thread(require_workspace_files, user_id, conv, permissions, store)
        except ZofNeutralError:
            # The room itself is theirs to read, so they get no files rather than an error.
            return {"paths": {}, "conflicts": None}
        conflicts = await asyncio.to_thread(rooms.conflicts, conv.id)
        return {"paths": rooms.changed_paths(conv.id), "conflicts": conflicts}

    @router.get("/sessions/{session_id}/changes")
    async def room_changes(request: Request, session_id: str) -> RoomChanges:
        """The room's work that hasn't landed, by file, with the agents that changed each."""
        conv, user_id = await room_for(request, session_id, LEVEL_READ)
        require_rooms()
        # Someone who may view the room but not open its files sees no file names either.
        if not await files_allowed(user_id, conv):
            raise ZofNeutralError(
                "You need edit access, or the owner's file sharing, to see this room's files.",
                code=ErrorCode.FORBIDDEN,
            )
        # Undo needs a signed-in person in the browser, as Land does; a token only reads.
        refusal = "Undo in the browser, signed in." if needs_person(request, auth) else None
        return await changes.changes(conv, user_id, refusal=refusal)

    @router.post("/sessions/{session_id}/take")
    async def take_room_work(request: Request, session_id: str, body: TakeWork) -> TakenWork:
        """One commit of the room's landed work, or an agent's, for the caller's own checkout."""
        conv, user_id = await room_for(request, session_id, LEVEL_READ)
        if is_agent_connection(request):
            # The work goes to a person's own checkout, never to an agent holding their token.
            raise ZofNeutralError(
                "An agent can't take a room's work. Run --take yourself.",
                code=ErrorCode.FORBIDDEN,
            )
        require_rooms()
        # The same rule as seeing the room's file names: taking changes nothing in the room.
        if not await files_allowed(user_id, conv):
            raise ZofNeutralError(
                "You need edit access, or the owner's file sharing, to take this room's work.",
                code=ErrorCode.FORBIDDEN,
            )
        return await take_work(changes, conv, body.agent, body.have)

    @router.get("/sessions/{session_id}/changes/file")
    async def room_changed_file(
        request: Request,
        session_id: str,
        path: Annotated[str, Query(min_length=1, max_length=4096)],
        author: Annotated[str, Query(min_length=1, max_length=80)],
    ) -> RoomFileChange:
        """One agent's version of a file beside the version its work started from."""
        conv, user_id = await room_for(request, session_id, LEVEL_READ)
        require_rooms()
        await asyncio.to_thread(require_workspace_files, user_id, conv, permissions, store)
        return await changes.file(conv, path, author)

    @router.get("/sessions/{session_id}/activity")
    async def room_activity(
        request: Request,
        session_id: str,
        after: Annotated[str | None, Query(min_length=1, max_length=80)] = None,
    ) -> RoomFeed:
        """Who changed, landed or handed off what, newest first; *after* reads older entries."""
        conv, user_id = await room_for(request, session_id, LEVEL_READ)
        require_rooms()
        files = await files_allowed(user_id, conv)
        return await asyncio.to_thread(room_feed, rooms, conv, after, files=files)

    @router.post("/sessions/{session_id}/agents/stop")
    async def stop_room_agents(request: Request, session_id: str) -> AgentsStopped:
        """Stop every working agent; the room's owner only."""
        conv, user_id = await person_acting(request, session_id, "stop agents")
        stopped, failed = await stop_all_agents(rooms, request.app, conv, user_id)
        return AgentsStopped(stopped=stopped, failed=list(failed), reasons=failed)

    @router.post("/sessions/{session_id}/agents/{key}/stop")
    async def stop_room_agent(request: Request, session_id: str, key: str) -> AgentsStopped:
        """Stop this agent's turn; it stays in the room with its work so far."""
        conv, user_id = await person_acting(request, session_id, "stop an agent")
        await stop_agent(rooms, request.app, conv, key, user_id)
        return AgentsStopped(stopped=[key])

    @router.post("/sessions/{session_id}/agents/{key}/undo")
    async def undo_room_agent_work(
        request: Request, session_id: str, key: str, body: UndoAgentWork
    ) -> RoomUndo:
        """Put files in this agent's copy back; the person who added it only."""
        conv, user_id = await person_acting(request, session_id, "undo an agent's work")
        paths = list(dict.fromkeys(body.paths))
        result = await undo_agent_work(rooms, request.app, conv, key, user_id, body.commit, paths)
        changes.forget(conv.id)
        return result

    @router.post("/sessions/{session_id}/land/preview")
    async def preview_land(request: Request, session_id: str) -> LandPreview:
        """What would land without Zof's check, for a person to confirm; writes nothing."""
        conv, user_id = await room_for(request, session_id, LEVEL_MANAGE)
        if user_id is None:
            raise ZofNeutralError("Sign in to land work.", code=ErrorCode.FORBIDDEN)
        work = await land.preview(request.app, conv)
        if work == "running":
            return LandPreview(running=True)
        if work == "checked":
            return LandPreview(message=await land.default_message(conv))
        return LandPreview(
            confirm=work.confirm,
            agents=[LandingAgent(**agent) for agent in work.agents],
            message=await land.default_message(conv, work.names),
            withheld=list(work.withheld),
            **work.total,
        )

    @router.post("/sessions/{session_id}/land", status_code=202)
    async def land_room(
        request: Request, session_id: str, body: LandPress | None = None
    ) -> LandStarted:
        """Check the agents' combined work with Zof, then land it in the room's folder.

        Without Zof, only the conflict check runs, and a person must confirm the preview.
        """
        conv, user_id = await room_for(request, session_id, LEVEL_MANAGE)
        if user_id is None:
            raise ZofNeutralError("Sign in to land work.", code=ErrorCode.FORBIDDEN)
        person_decides(request, session_id, "land this room's work")
        confirm = body.confirm if body is not None else None
        message = body.message.strip() or None if body is not None and body.message else None
        if message is not None and len(message) > MAX_LAND_MESSAGE:
            raise ZofNeutralError(LAND_MESSAGE_TOO_LONG, code=ErrorCode.INVALID_INPUT)
        run = await land.start(request.app, conv, user_id, confirm, message)
        return LandStarted(land_id=run.land_id, started_at=run.started_at)

    @router.get("/sessions/{session_id}/requests")
    async def room_waiting_requests(request: Request, session_id: str) -> WaitingRequests:
        """Requests waiting for the caller, who added the agent asked; never an agent's read."""
        conv, user_id = await room_for(request, session_id, LEVEL_READ)
        if is_agent_connection(request):
            raise ZofNeutralError(
                "An agent can't read a room's waiting requests.", code=ErrorCode.FORBIDDEN
            )
        if user_id is None or not rooms.collaboration:
            return WaitingRequests(requests=[])
        expired_before = await asyncio.to_thread(requests_expired_before, store)
        waiting = await asyncio.to_thread(waiting_for, store, conv.id, user_id, expired_before)
        return WaitingRequests(requests=[WaitingRequest(**asked) for asked in waiting])

    @router.post("/sessions/{session_id}/requests/{request_id}")
    async def decide_room_request(
        request: Request, session_id: str, request_id: str, body: DecideRequest
    ) -> RequestDecided:
        """Approve or decline a teammate's message to an agent, for the person who added it only.

        An approval runs the stored message once, on that person's computer and account.
        """
        conv, user_id = await person_in_browser(request, session_id)
        decided = await RoomRequests(rooms).decide(
            request, conv, request_id, body.decision, user_id, body.request_digest
        )
        return RequestDecided(**decided)

    @router.get("/sessions/{session_id}/agents/{key}/handoff")
    async def room_agent_handoff_draft(
        request: Request, session_id: str, key: str, with_diff: bool = False
    ) -> HandoffDraft:
        """The brief for handing this agent's work on, for the person who added it only."""
        conv, user_id = await person_in_room(request, session_id)
        draft = await handoff_draft(rooms, request.app, conv, key, user_id, with_diff=with_diff)
        return HandoffDraft(**draft)

    @router.get("/sessions/{session_id}/agents/{key}/handoff/models")
    async def room_agent_handoff_models(
        request: Request,
        session_id: str,
        key: str,
        harness: str = Query(min_length=1, max_length=64),
    ) -> HandoffModels:
        """The models the next agent may use, as the room's computer confirms them."""
        conv, user_id = await person_in_room(request, session_id)
        models = await handoff_models(rooms, request.app, conv, key, user_id, harness)
        return HandoffModels(models=[HandoffModel(**model) for model in models])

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
        agent = await rooms.start_handoff(
            request,
            conv,
            key,
            target,
            brief,
            user_id,
            stop_background=body.stop_background,
            stop_turn=body.stop_turn,
        )
        owner = await asyncio.to_thread(rooms.owner, conv.id)
        return await asyncio.to_thread(rooms.describe, conv.id, agent, user_id, owner)

    @router.post("/sessions/{session_id}/bring-in/preview")
    async def preview_bring_in(
        request: Request, session_id: str, body: BringInSource
    ) -> BringInDraft:
        """The brief from a session on the caller's own computer; nothing is stored."""
        conv, user_id = await person_acting(request, session_id, "bring work into this room")
        draft = await bring_in_preview(
            rooms,
            request.app,
            conv,
            user_id,
            body.host_id,
            body.source,
            body.session_id,
            brief_only=body.brief_only,
        )
        return BringInDraft(**draft)

    @router.post("/sessions/{session_id}/bring-in", status_code=201)
    async def start_room_bring_in(
        request: Request, session_id: str, body: StartBringIn
    ) -> dict[str, Any]:
        """The person's Start: a new room agent begins on a copy of the session's work."""
        conv, user_id = await person_acting(request, session_id, "bring work into this room")
        target = HandoffTarget(body.harness, body.name, body.model)
        agent = await start_bring_in(
            rooms,
            request,
            conv,
            user_id,
            (body.host_id, body.source, body.session_id),
            target,
            body.brief,
            tree=body.tree,
            brief_only=body.brief_only,
        )
        owner = await asyncio.to_thread(rooms.owner, conv.id)
        return await asyncio.to_thread(rooms.describe, conv.id, agent, user_id, owner)
