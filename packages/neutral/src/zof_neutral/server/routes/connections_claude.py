"""A person's own Claude API key for Claude Code in their sandboxes: status, save, remove."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Coroutine
from typing import Any, Final

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from zof_neutral.server.auth import RESERVED_USER_LOCAL, AuthProvider
from zof_neutral.server.claude_key import ClaudeKeyRejectedError, ClaudeKeys
from zof_neutral.server.managed_hosts import box_lacks_claude
from zof_neutral.server.routes._agent_origin import is_agent_connection
from zof_neutral.server.routes._auth_helpers import require_user
from zof_neutral.server.routes._content_type import require_json_content_type
from zof_neutral.server.routes._origin import require_trusted_origin

PREFIX = "/v1/connections/claude"

_REFUSALS = {
    "subscription_token": (
        "That's a Claude subscription token. This form takes an API key from the Claude "
        "Console; a server admin can set a subscription token for the whole server."
    ),
    "malformed": "That doesn't look like a Claude API key. Copy it again from the Claude Console.",
}


# FastAPI's stock 422 quotes the input back, and here the input may be the key.
_INVALID_BODY: Final = "invalid_claude_key_request"


class _ClaudeKeyRoute(APIRoute):
    """Answer a body that fails validation with a plain reason, never the stock echo."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()

        async def plain_handler(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse(
                    status_code=422,
                    content={"code": _INVALID_BODY, "detail": _REFUSALS["malformed"]},
                    headers={"Cache-Control": "no-store"},
                )

        return plain_handler


class ClaudeKeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: SecretStr = Field(max_length=1024)


def _write_checks(request: Request) -> None:
    require_json_content_type(request)
    require_trusted_origin(request)


def create_claude_key_router(auth_provider: AuthProvider | None) -> APIRouter:
    router = APIRouter(prefix=PREFIX, route_class=_ClaudeKeyRoute)

    def person(request: Request, response: Response) -> str:
        response.headers["Cache-Control"] = "no-store"
        # An agent acts for its session; it may never read, set or remove a person's key.
        if is_agent_connection(request):
            raise HTTPException(403, "Only you can manage your Claude key, from Settings.")
        return require_user(request, auth_provider) or RESERVED_USER_LOCAL

    def keys(request: Request, user_id: str) -> ClaudeKeys:
        found: ClaudeKeys | None = getattr(request.app.state, "claude_keys", None)
        if found is None:
            raise HTTPException(
                503, "This server can't store keys yet. Ask an admin to set a credential key."
            )
        if not found.enabled(user_id):
            raise HTTPException(403, "An admin turned off personal Claude keys on this server.")
        return found

    @router.get("/status")
    async def status(request: Request, user_id: str = Depends(person)) -> dict[str, Any]:
        # Only whether the operator set one, and its kind; never its value.
        sandbox = getattr(request.app.state, "sandbox_config", None)
        server = getattr(sandbox, "server_claude", None)
        server_credential = server.kind if server is not None else None
        # So New session can say so before a sandbox is asked for.
        without_claude: list[str | None] = []
        if sandbox is not None:
            for config in getattr(sandbox, "configs", ()):
                # A sandbox setting that can't be read is reported at launch, not here.
                with contextlib.suppress(Exception):
                    if await box_lacks_claude(config, sandbox, user_id):
                        without_claude.append(config.provider)
        found: ClaudeKeys | None = getattr(request.app.state, "claude_keys", None)
        if found is None or not found.enabled(user_id):
            return {
                "enabled": False,
                "connected": False,
                "connected_at": None,
                "server_credential": server_credential,
                "sandboxes_without_claude": without_claude,
            }
        row = await asyncio.to_thread(found.status, user_id)
        return {
            "enabled": True,
            "connected": row is not None,
            "connected_at": row.updated_at if row is not None else None,
            "server_credential": server_credential,
            "sandboxes_without_claude": without_claude,
        }

    @router.put("", dependencies=[Depends(_write_checks)])
    async def save(
        request: Request, body: ClaudeKeyBody, user_id: str = Depends(person)
    ) -> dict[str, bool]:
        store = keys(request, user_id)
        try:
            await asyncio.to_thread(store.save, user_id, body.api_key.get_secret_value())
        except ClaudeKeyRejectedError as error:
            raise HTTPException(400, _REFUSALS[error.problem]) from None
        return {"connected": True}

    @router.delete("", dependencies=[Depends(require_trusted_origin)])
    async def remove(request: Request, user_id: str = Depends(person)) -> dict[str, bool]:
        found: ClaudeKeys | None = getattr(request.app.state, "claude_keys", None)
        if found is None:
            return {"disconnected": False}
        # Removing always works, even with the switch off, so nobody's key is stuck here.
        return {"disconnected": await asyncio.to_thread(found.remove, user_id)}

    return router


__all__ = ["PREFIX", "create_claude_key_router"]
