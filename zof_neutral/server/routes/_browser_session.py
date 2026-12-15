"""Decisions that belong to a person: on a server with sign-in, a bearer token can't make them."""

from __future__ import annotations

from fastapi import Request
from starlette.requests import HTTPConnection

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.auth import AuthProvider, UnifiedAuthProvider, auth_mode

SHARING_PAGE = "/settings/sharing"
INTEGRATIONS_PAGE = "/settings/integrations"
POLICIES_PAGE = "/settings/policies"
MEMBERS_PAGE = "/settings/members"
CUSTOM_AGENTS_PAGE = "/settings/custom-agents"
#: Machine-readable reason, where a route's answers carry one.
BROWSER_REQUIRED = "browser_sign_in_required"


def session_page(session_id: str) -> str:
    """The web app's page for one session."""
    return f"/c/{session_id}"


def has_sign_in(auth_provider: AuthProvider | None) -> bool:
    """Whether people sign in here with accounts or OIDC, so a person can be told apart."""
    return isinstance(auth_provider, UnifiedAuthProvider) and auth_mode(auth_provider) in (
        "accounts",
        "oidc",
    )


def needs_browser_session(request: object, auth_provider: AuthProvider | None) -> bool:
    """Whether this request can't be told from a program's on a server with sign-in.

    Hosts and agents hold their owner's bearer token. Without accounts or OIDC sign-in
    nothing tells a person from a program, so nothing is asked for there.
    """
    if not isinstance(auth_provider, UnifiedAuthProvider) or not has_sign_in(auth_provider):
        return False
    # Imported here because that module's imports reach the share routes, which use this one.
    from zof_neutral.server.routes._agent_origin import is_agent_connection

    # Input a runner sent over its tunnel, or that waited for a start, has no request.
    if not isinstance(request, HTTPConnection) or is_agent_connection(request):
        return True
    user_id = auth_provider.get_user_id(request)
    return user_id is None or not auth_provider.has_browser_session(request, user_id)


def browser_refusal(
    request: Request, auth_provider: AuthProvider | None, action: str, page: str
) -> str | None:
    """The sentence that sends the caller to *page* to do *action*, or ``None`` to go on.

    :param action: What was asked for, e.g. ``"change server policies"``.
    :param page: Where a person does it in the web app, e.g. ``"/settings/policies"``.
    """
    if not needs_browser_session(request, auth_provider):
        return None
    base = (
        (auth_provider.public_url or "") if isinstance(auth_provider, UnifiedAuthProvider) else ""
    )
    base_path: str = getattr(request.app.state, "base_path", "")
    if base_path and not base.endswith(base_path):
        base = f"{base}{base_path}"
    return f"To {action}, sign in to the web app in your browser and open {base}{page}"


def require_browser_session(
    request: Request, auth_provider: AuthProvider | None, action: str, page: str
) -> None:
    """Refuse with 403 unless a signed-in person asked from the web app."""
    refusal = browser_refusal(request, auth_provider, action, page)
    if refusal is not None:
        raise ZofNeutralError(refusal, code=ErrorCode.FORBIDDEN)
