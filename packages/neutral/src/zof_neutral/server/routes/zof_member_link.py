"""``/v1/zof/link``: a signed-in person links their own Zof account through the Zof Console."""

from __future__ import annotations

import logging
import os
import secrets
import time
from typing import Final

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from zof_neutral.db.db_models import current_workspace_id
from zof_neutral.errors import ZofNeutralError
from zof_neutral.server import zof_connect, zof_member_link
from zof_neutral.server.auth import RESERVED_USER_LOCAL, AuthProvider
from zof_neutral.server.routes._auth_helpers import require_user
from zof_neutral.server.routes.connections_zof import browser_write
from zof_neutral.server.routes.zof_connect import (
    RESULT_PATH,
    ConnectPending,
    ConnectStarted,
    EmptyBody,
    _refused,
)
from zof_neutral.server.zof_connect import ConnectRefused

_logger = logging.getLogger(__name__)

PREFIX: Final = "/v1/zof/link"
COOKIE: Final = "zof_link_attempt"


def create_zof_member_link_router(
    auth_provider: AuthProvider | None,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> APIRouter:
    router = APIRouter(prefix=PREFIX)

    def person(request: Request, response: Response) -> str:
        # Only ever the session's own id: a body or query can't name someone else.
        response.headers["Cache-Control"] = "no-store"
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    def cookie_path(request: Request) -> str:
        return getattr(request.app.state, "base_path", "") + PREFIX

    @router.get("", response_model=ConnectPending)
    async def pending(request: Request, user: str = Depends(person)) -> ConnectPending:
        now = time.time()
        found = zof_member_link.pending_for(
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
    async def link(
        request: Request, response: Response, _body: EmptyBody, user: str = Depends(person)
    ) -> ConnectStarted | JSONResponse:
        public_url = getattr(auth_provider, "public_url", None) or os.environ.get(
            "ZOF_NEUTRAL_ACCOUNTS_BASE_URL"
        )
        callback = zof_connect.return_url(
            public_url,
            getattr(request.app.state, "base_path", ""),
            zof_member_link.CALLBACK_PATH,
        )
        if callback is None:
            return _refused(ConnectRefused("return_url_not_configured"))
        cookie = secrets.token_urlsafe(32)
        try:
            started = await zof_member_link.start(
                user=user,
                workspace_id=current_workspace_id(),
                cookie=cookie,
                callback=callback,
                transport=transport,
            )
        except ConnectRefused as error:
            _logger.warning("Couldn't start a Zof account link (%s)", error.code)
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
        request: Request, response: Response, _body: EmptyBody, user: str = Depends(person)
    ) -> ConnectPending:
        workspace_id = current_workspace_id()
        if zof_member_link.pending_for(
            user, workspace_id, request.cookies.get(COOKIE), time.time()
        ):
            zof_member_link.forget(user, workspace_id)
        response.delete_cookie(COOKIE, path=cookie_path(request))
        return ConnectPending(pending=False)

    @router.get("/callback")
    async def callback(request: Request, code: str = "", state_hint: str = "") -> RedirectResponse:
        base_path = getattr(request.app.state, "base_path", "")

        def finish(result: str) -> RedirectResponse:
            answer = RedirectResponse(f"{base_path}{RESULT_PATH}?zof_link={result}", 303)
            answer.headers["Cache-Control"] = "no-store"
            answer.headers["Referrer-Policy"] = "no-referrer"
            answer.delete_cookie(COOKIE, path=cookie_path(request))
            return answer

        try:
            user = person(request, Response())
        except ZofNeutralError:
            return finish("couldnt_link")
        workspace_id = current_workspace_id()
        found = zof_member_link.pending_for(
            user, workspace_id, request.cookies.get(COOKIE), time.time()
        )
        # Bound to this person's own open link in this browser, or no Control Plane call.
        if found is None or not secrets.compare_digest(found.nonce.encode(), state_hint.encode()):
            return finish("couldnt_link")
        zof_member_link.forget(user, workspace_id)
        if not code:
            return finish("couldnt_link")
        try:
            await zof_member_link.complete(found, code, transport=transport)
        except ConnectRefused as error:
            _logger.warning("Couldn't finish a Zof account link (%s)", error.code)
            return finish("couldnt_link")
        return finish("linked")

    return router
