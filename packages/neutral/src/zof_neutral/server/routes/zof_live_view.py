"""``/v1/zof/runs/{run_id}/live``: the live view of a Zof test run, for people only.

An agent's call is refused. Without a room (the Tests page) the console checks the person's
own Zof access. In a room the run must have been started there and the person needs edit
access: view-only members get ``view_only`` and no frames.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.identity import ORCHESTRATION_SOURCE_HEADER
from zof_neutral.server.auth import LEVEL_EDIT, RESERVED_USER_LOCAL, AuthProvider
from zof_neutral.server.routes._auth_helpers import require_access, require_user
from zof_neutral.server.zof_live_view import LiveAnswer, _error, relay, valid_run_id
from zof_neutral.server.zof_room_runs import RoomRuns
from zof_neutral.stores import ConversationStore
from zof_neutral.stores.permission_store import PermissionStore

_NO_STORE = {"Cache-Control": "no-store, private, max-age=0", "X-Content-Type-Options": "nosniff"}


class LeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    width: int | None = None


def _respond(answer: LiveAnswer) -> Response:
    return Response(
        content=answer.body,
        status_code=answer.status,
        media_type=answer.media_type,
        headers={**answer.headers, **_NO_STORE},
    )


def create_zof_live_view_router(
    auth_provider: AuthProvider | None,
    *,
    permission_store: PermissionStore | None = None,
    conversation_store: ConversationStore | None = None,
    room_runs: RoomRuns | None = None,
) -> APIRouter:
    router = APIRouter()

    async def _viewer(request: Request, run_id: str, session_id: str | None) -> str | Response:
        if ORCHESTRATION_SOURCE_HEADER in request.headers:
            return _respond(_error(403, "agents_cannot_watch", "Only people can watch a run."))
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if not valid_run_id(run_id):
            return _respond(_error(404, "not_found", "We can't find that run."))
        if session_id is not None:
            if conversation_store is not None:
                try:
                    await require_access(
                        user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
                    )
                except ZofNeutralError as refused:
                    if refused.code != ErrorCode.FORBIDDEN:
                        raise
                    return _respond(_error(403, "view_only", "You can only view this room."))
            # A room shows only runs started in it; another room's run is not this room's to show.
            if room_runs is None or not await room_runs.started_in(session_id, run_id):
                return _respond(_error(404, "not_found", "This run wasn't started in this room."))
        return user_id

    @router.put("/v1/zof/runs/{run_id}/live", response_class=Response)
    async def lease(
        request: Request,
        run_id: str,
        body: LeaseRequest | None = None,
        session_id: str | None = Query(default=None, max_length=200),
    ) -> Response:
        viewer = await _viewer(request, run_id, session_id)
        if isinstance(viewer, Response):
            return viewer
        width = body.width if body is not None else None
        return _respond(await relay("PUT", run_id, viewer, width=width))

    @router.delete("/v1/zof/runs/{run_id}/live", response_class=Response)
    async def end(
        request: Request,
        run_id: str,
        session_id: str | None = Query(default=None, max_length=200),
    ) -> Response:
        viewer = await _viewer(request, run_id, session_id)
        if isinstance(viewer, Response):
            return viewer
        return _respond(await relay("DELETE", run_id, viewer))

    @router.get("/v1/zof/runs/{run_id}/live/frame", response_class=Response)
    async def frame(
        request: Request,
        run_id: str,
        session_id: str | None = Query(default=None, max_length=200),
    ) -> Response:
        viewer = await _viewer(request, run_id, session_id)
        if isinstance(viewer, Response):
            return viewer
        return _respond(
            await relay("GET", run_id, viewer, if_none_match=request.headers.get("if-none-match"))
        )

    return router
