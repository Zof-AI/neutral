"""Prove that a request came through the sign-in proxy, with a secret only the two share.

Without it, anything that can reach this server can send the proxy's identity header. The
secret is optional in this release, so existing proxies keep working; a server that has one
refuses every request that doesn't carry it.
"""

from __future__ import annotations

import hmac
import os
from typing import TYPE_CHECKING, Final

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

from zof_neutral.errors import ErrorCode
from zof_neutral.runner.identity import SIGN_IN_PROXY_SECRET_ENV_VAR

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

    from zof_neutral.server.auth import AuthProvider

SECRET_ENV: Final = SIGN_IN_PROXY_SECRET_ENV_VAR
SECRET_HEADER: Final = "X-Zof-Neutral-Proxy-Secret"
_MIN_SECRET_CHARS: Final = 32
_PROVEN_USER_KEY: Final = "zof_neutral.sign_in_proxy_user"
_REFUSED: Final = "Open this server at its sign-in proxy's address. It refuses direct requests."


def resolve_secret() -> bytes | None:
    """The configured secret, or ``None`` when unset or blank.

    :raises RuntimeError: For one too short to be random, or that a header can't carry.
    """
    secret = os.environ.get(SECRET_ENV, "").strip()
    if not secret:
        return None
    if len(secret) < _MIN_SECRET_CHARS or not secret.isascii():
        raise RuntimeError(
            f"{SECRET_ENV} must be at least {_MIN_SECRET_CHARS} plain characters. "
            "Make one with: openssl rand -hex 32"
        )
    return secret.encode()


def take_secret_from_environment() -> None:
    """Forget the secret once the provider holds it, so no process started later inherits it."""
    os.environ.pop(SECRET_ENV, None)


def _values(scope: Scope, name: str) -> list[bytes]:
    wanted = name.lower().encode()
    return [value for key, value in scope["headers"] if key.lower() == wanted]


def is_proven(scope: Scope, secret: bytes, identity_header: str) -> bool:
    """Whether the request carries *secret*, once, and names at most one person."""
    sent = _values(scope, SECRET_HEADER)
    return (
        len(sent) == 1
        and hmac.compare_digest(sent[0], secret)
        and len(_values(scope, identity_header)) <= 1
    )


def proven_user(scope: Scope) -> tuple[bool, str | None]:
    """Whether the middleware already decided who is asking, and who that is."""
    return _PROVEN_USER_KEY in scope, scope.get(_PROVEN_USER_KEY)


def missing_secret_warning(provider: AuthProvider | None) -> str | None:
    """What to tell whoever runs a server that trusts its proxy's header without a secret."""
    from zof_neutral.server.auth import UnifiedAuthProvider

    if not isinstance(provider, UnifiedAuthProvider) or not provider.trusts_unproven_header:
        return None
    return (
        f"SECURITY: {SECRET_ENV} is not set.\n"
        "    This server believes the identity header on every request it gets, so anyone who\n"
        "    can reach it without going through your sign-in proxy can act as any person.\n"
        f"    Have the proxy send the secret in {SECRET_HEADER}. A later release will\n"
        "    require it. See deploy/README.md, Header mode."
    )


class SignInProxyMiddleware:
    """Refuse requests without the proxy's secret, and drop it before anything can log it.

    The identity header goes too once it has been read, so only this check says who asks.
    The health check stays open, as anybody: platforms call it without the proxy.
    """

    def __init__(self, app: ASGIApp, auth_provider: AuthProvider, base_path: str = "") -> None:
        from zof_neutral.server.auth import UnifiedAuthProvider

        self._app = app
        self._provider = auth_provider if isinstance(auth_provider, UnifiedAuthProvider) else None
        self._open_paths = {"/health", f"{base_path}/health"}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or self._provider is None:
            await self._app(scope, receive, send)
            return
        secret, identity_header = self._provider.sign_in_proxy
        dropped = {SECRET_HEADER.lower().encode()}
        decided: dict[str, str | None] = {}
        if secret is not None:
            dropped.add(identity_header.lower().encode())
            if is_proven(scope, secret, identity_header):
                decided[_PROVEN_USER_KEY] = self._provider.get_user_id(HTTPConnection(scope))
            elif scope["type"] == "http" and scope["path"] in self._open_paths:
                decided[_PROVEN_USER_KEY] = None
            else:
                await self._refuse(scope, receive, send)
                return
        headers = [(key, value) for key, value in scope["headers"] if key.lower() not in dropped]
        await self._app({**scope, "headers": headers, **decided}, receive, send)

    @staticmethod
    async def _refuse(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008, "reason": "Sign in again."})
            return
        error = {"code": ErrorCode.UNAUTHORIZED, "message": _REFUSED}
        await JSONResponse({"error": error}, status_code=401)(scope, receive, send)
