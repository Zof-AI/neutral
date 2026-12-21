"""``/v1/zof/connect``: an admin connects this workspace to Zof through the Zof Console."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import time
from typing import Final

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict

from zof_neutral.db.db_models import current_workspace_id
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server import zof_connect
from zof_neutral.server.auth import RESERVED_USER_LOCAL, AuthProvider, single_user_server
from zof_neutral.server.routes._auth_helpers import require_user
from zof_neutral.server.routes.connections_zof import browser_write
from zof_neutral.server.zof_connect import ConnectRefused
from zof_neutral.stores import PermissionStore

_logger = logging.getLogger(__name__)

PREFIX: Final = "/v1/zof/connect"
COOKIE: Final = "zof_connect_attempt"
RESULT_PATH: Final = "/tests"


class EmptyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConnectStarted(BaseModel):
    console_url: str
    expires_in: int


class ConnectPending(BaseModel):
    pending: bool
    console_url: str | None = None
    expires_in: int | None = None


def _refused(error: ConnectRefused) -> JSONResponse:
    headers = {"Cache-Control": "no-store"}
    if error.retry_after:
        headers["Retry-After"] = str(error.retry_after)
    return JSONResponse(
        {"code": error.code, "detail": "Couldn't connect to Zof."},
        status_code=error.status,
        headers=headers,
    )


def create_zof_connect_router(
    auth_provider: AuthProvider | None,
    permission_store: PermissionStore | None = None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> APIRouter:
    router = APIRouter(prefix=PREFIX)

    async def admin(request: Request, response: Response) -> str:
        response.headers["Cache-Control"] = "no-store"
        user = require_user(request, auth_provider) or RESERVED_USER_LOCAL
        if permission_store is None or single_user_server():
            return user
        if not await asyncio.to_thread(permission_store.is_admin, user):
            raise ZofNeutralError(
                "Only an admin can connect Zof. Ask an admin to connect Zof.",
                code=ErrorCode.FORBIDDEN,
            )
        return user

    def cookie_path(request: Request) -> str:
        return getattr(request.app.state, "base_path", "") + PREFIX

    def public_url() -> str | None:
        return getattr(auth_provider, "public_url", None) or os.environ.get(
            "ZOF_NEUTRAL_ACCOUNTS_BASE_URL"
        )

    @router.get("", response_model=ConnectPending)
    async def pending(request: Request, user: str = Depends(admin)) -> ConnectPending:
        now = time.time()
        found = zof_connect.pending_for(
            user, current_workspace_id(), request.cookies.get(COOKIE), now
        )
        if found is None:
            return ConnectPending(pending=False)
        return ConnectPending(
            pending=True,
            console_url=found.console_url,
            expires_in=max(1, int(found.deadline - now)),
        )

    @router.post("", response_model=ConnectStarted, dependencies=[Depends(browser_write)])
    async def connect(
        request: Request, response: Response, _body: EmptyBody, user: str = Depends(admin)
    ) -> ConnectStarted | JSONResponse:
        base_path = getattr(request.app.state, "base_path", "")
        callback = zof_connect.return_url(public_url(), base_path)
        if callback is None:
            return _refused(ConnectRefused("return_url_not_configured"))
        cookie = secrets.token_urlsafe(32)
        try:
            started = await zof_connect.start(
                user=user,
                workspace_id=current_workspace_id(),
                cookie=cookie,
                callback=callback,
                initiator=user,
                transport=transport,
            )
        except ConnectRefused as error:
            _logger.warning("Couldn't start a Zof connect (%s)", error.code)
            return _refused(error)
        expires_in = max(1, int(started.deadline - time.time()))
        response.set_cookie(
            COOKIE,
            cookie,
            max_age=expires_in,
            httponly=True,
            # Lax: the Console's redirect back is a cross-site top-level navigation.
            samesite="lax",
            path=cookie_path(request),
            secure=callback.startswith("https://"),
        )
        return ConnectStarted(console_url=started.console_url, expires_in=expires_in)

    @router.post("/cancel", response_model=ConnectPending, dependencies=[Depends(browser_write)])
    async def cancel(
        request: Request, response: Response, _body: EmptyBody, user: str = Depends(admin)
    ) -> ConnectPending:
        workspace_id = current_workspace_id()
        if zof_connect.pending_for(user, workspace_id, request.cookies.get(COOKIE), time.time()):
            zof_connect.forget(user, workspace_id)
        response.delete_cookie(COOKIE, path=cookie_path(request))
        return ConnectPending(pending=False)

    @router.get("/callback")
    async def callback(request: Request, code: str = "", state_hint: str = "") -> RedirectResponse:
        base_path = getattr(request.app.state, "base_path", "")

        def finish(result: str) -> RedirectResponse:
            answer = RedirectResponse(f"{base_path}{RESULT_PATH}?zof_connect={result}", 303)
            answer.headers["Cache-Control"] = "no-store"
            answer.headers["Referrer-Policy"] = "no-referrer"
            answer.delete_cookie(COOKIE, path=cookie_path(request))
            return answer

        try:
            user = await admin(request, Response())
        except ZofNeutralError:
            return finish("couldnt_connect")
        workspace_id = current_workspace_id()
        found = zof_connect.pending_for(
            user, workspace_id, request.cookies.get(COOKIE), time.time()
        )
        # A redirect that isn't this browser's own open connect never reaches the Control Plane.
        if found is None or not secrets.compare_digest(found.nonce.encode(), state_hint.encode()):
            return finish("couldnt_connect")
        zof_connect.forget(user, workspace_id)
        if not code:
            return finish("couldnt_connect")
        try:
            await zof_connect.complete(found, code, transport=transport)
        except ConnectRefused as error:
            _logger.warning("Couldn't finish a Zof connect (%s)", error.code)
            return finish("couldnt_connect")
        return finish("connected")

    return router
