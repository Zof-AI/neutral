"""``/v1/zof/runs``: a signed-in person starts a Zof test from the Tests page or a room.

``/v1/zof/routines`` lists the saved routines they can pick from.

An agent's call is refused: agents start runs through their own Zof tools. In a room the person
needs edit access; view-only members can't start one.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from zof_neutral.runner.identity import ORCHESTRATION_SOURCE_HEADER
from zof_neutral.server import zof_runs
from zof_neutral.server.auth import RESERVED_USER_LOCAL, AuthProvider
from zof_neutral.server.routes._auth_helpers import require_user
from zof_neutral.server.zof_room_runs import VIEW_ONLY, RoomRuns

_NO_STORE = {"Cache-Control": "no-store, private, max-age=0"}


class StartBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: zof_runs.RunRequest
    session_id: str | None = Field(default=None, max_length=200)


def _json(status: int, body: dict[str, object]) -> JSONResponse:
    return JSONResponse(body, status_code=status, headers=_NO_STORE)


def _agents_refused() -> JSONResponse:
    message = "Agents start Zof runs with their own Zof tools."
    return _json(403, {"outcome": "refused", "error": "agents_use_tools", "message": message})


def create_zof_runs_router(
    auth_provider: AuthProvider | None, *, room_runs: RoomRuns | None = None
) -> APIRouter:
    router = APIRouter()

    @router.post("/v1/zof/runs")
    async def start_run(request: Request, body: StartBody) -> JSONResponse:
        if ORCHESTRATION_SOURCE_HEADER in request.headers:
            return _agents_refused()
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if body.session_id is None:
            answer = await zof_runs.start(body.request, user_id)
        elif room_runs is None:
            return _json(404, {"outcome": "refused", "message": "Rooms can't start runs here."})
        else:
            answer = await room_runs.start(body.session_id, user_id, body.request, source="card")
            if answer is VIEW_ONLY:
                return _json(403, {**answer.model_dump(mode="json"), "error": "view_only"})
        return _json(200, answer.model_dump(mode="json", exclude_none=True))

    @router.get("/v1/zof/routines")
    async def list_routines(request: Request) -> JSONResponse:
        if ORCHESTRATION_SOURCE_HEADER in request.headers:
            return _agents_refused()
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        answer = await zof_runs.list_routines(user_id)
        return _json(200, answer.model_dump(mode="json", exclude_none=True))

    @router.get("/v1/zof/runs/{run_id}")
    async def read_run(
        request: Request,
        run_id: str,
        kind: Literal["routine", "mobile"] = Query(default="routine"),
        session_id: str | None = Query(default=None, max_length=200),
    ) -> JSONResponse:
        if ORCHESTRATION_SOURCE_HEADER in request.headers:
            return _agents_refused()
        user_id = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if not zof_runs.valid_run_id(run_id):
            return _json(404, {"outcome": "refused", "message": "We can't find that run."})
        if session_id is not None:
            # Someone who can't read the room learns nothing about its runs: the same 404.
            access = await room_runs.access(user_id, session_id) if room_runs else "none"
            if (
                room_runs is None
                or access == "none"
                or not await room_runs.started_in(session_id, run_id)
            ):
                return _json(
                    404, {"outcome": "refused", "message": "This run wasn't started here."}
                )
            # Only someone who could have started it here may make Zof post its Result receipt.
            if access == "edit":
                room_runs.collect(session_id, run_id, kind, user_id)
        answer = await zof_runs.read(run_id, kind, user_id)
        return _json(200, answer.model_dump(mode="json", exclude_none=True))

    return router
