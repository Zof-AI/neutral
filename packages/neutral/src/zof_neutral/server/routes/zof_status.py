"""``GET /v1/zof/status`` and ``/v1/zof/test-availability``: this workspace's Zof connection."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response

from zof_neutral.server.auth import RESERVED_USER_LOCAL, AuthProvider
from zof_neutral.server.routes._auth_helpers import require_user
from zof_neutral.server.zof_status import ZofStatus, workspace_status
from zof_neutral.server.zof_test_availability import ZofTestAvailability, read_test_availability


def create_zof_status_router(auth_provider: AuthProvider | None) -> APIRouter:
    router = APIRouter()

    @router.get("/v1/zof/status", response_model=ZofStatus)
    async def zof_status(request: Request, response: Response) -> ZofStatus:
        require_user(request, auth_provider)
        response.headers["Cache-Control"] = "no-store"
        return await workspace_status()

    @router.get("/v1/zof/test-availability", response_model=ZofTestAvailability)
    async def zof_test_availability(request: Request, response: Response) -> ZofTestAvailability:
        user = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        response.headers["Cache-Control"] = "no-store"
        return await read_test_availability(user)

    return router
