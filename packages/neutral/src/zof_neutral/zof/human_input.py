"""Identify advisory turns admitted from a person's authenticated chat message."""

import asyncio
import hashlib
import json
from collections.abc import Mapping
from typing import TypeGuard

from sqlalchemy.exc import SQLAlchemyError
from starlette.requests import Request

from zof_neutral.db.account_authority import account_generation
from zof_neutral.server.auth import (
    RESERVED_USER_LOCAL,
    RESERVED_USER_PUBLIC,
    AuthProvider,
    UnifiedAuthProvider,
    auth_mode,
)
from zof_neutral.server.routes._agent_origin import is_agent_connection
from zof_neutral.server.scheduled.telemetry import current_scheduled_run
from zof_neutral.server.schemas import SessionEventInput
from zof_neutral.server.session_journal import open_store
from zof_neutral.stores import ConversationStore, PermissionStore
from zof_neutral.zof.copilot_client import load_settings


def browser_identity(actor: str, generation: str | None) -> str:
    """Keep the account generation out of public and runner-visible item metadata."""
    return hashlib.sha256(json.dumps([actor, generation]).encode()).hexdigest()


def _has_sign_in(auth_provider: AuthProvider | None) -> TypeGuard[UnifiedAuthProvider]:
    return isinstance(auth_provider, UnifiedAuthProvider) and auth_mode(auth_provider) in (
        "accounts",
        "oidc",
    )


def needs_browser_answer(
    request: Request,
    actor: str | None,
    auth_provider: AuthProvider | None,
    answer: Mapping[str, object],
) -> bool:
    """Whether approving takes a browser session this request doesn't have.

    A host and its agent hold the owner's bearer token, so it can only turn a request down.
    Without sign-in nothing tells a person from a program, and approvals are only a prompt.
    """
    return (
        _has_sign_in(auth_provider)
        and answer.get("action") not in ("decline", "cancel")
        and (
            is_agent_connection(request)
            or actor is None
            or not auth_provider.has_browser_session(request, actor)
        )
    )


def person_wrote(
    request: Request,
    actor: str | None,
    event: SessionEventInput,
    auth_provider: AuthProvider | None,
) -> bool:
    """Whether a person sent this message, so it may start a turn that drops untrusted ones.

    Only a browser session counts, since a host and its agent hold the owner's bearer token.
    Modes without one (no sign-in, a proxy header, a custom provider) can't tell a person from
    a program, so there no message does.
    """
    if (
        is_agent_connection(request)
        or event.type != "message"
        or event.created_by is not None
        or event.workflow_run_id is not None
        or current_scheduled_run() is not None
        or event.data.get("role", "user") != "user"
        or event.data.get("is_meta")
        or any(event.data.get(key) is not None for key in ("origin", "subagent_return_id"))
    ):
        return False
    return (
        _has_sign_in(auth_provider)
        and actor is not None
        and auth_provider.has_browser_session(request, actor)
    )


async def browser_chat_actor(
    request: Request,
    actor: str | None,
    event: SessionEventInput,
    auth_provider: AuthProvider | None,
    conversations: ConversationStore,
    session_id: str,
) -> str | None:
    """Return the authenticated author of an ordinary chat input eligible for Zof."""
    if (
        event.type != "message"
        or not actor
        or actor in {RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC}
        or not isinstance(auth_provider, UnifiedAuthProvider)
        or load_settings() is None
        or is_agent_connection(request)
        or event.created_by is not None
        or event.workflow_run_id is not None
        or current_scheduled_run() is not None
        or event.data.get("role") != "user"
        or event.data.get("is_meta")
        or any(
            event.data.get(key) is not None
            for key in ("agent", "model", "origin", "subagent_return_id")
        )
        or not isinstance(content := event.data.get("content"), list)
        or not any(
            isinstance(block, dict)
            and block.get("type") == "input_text"
            and isinstance(text := block.get("text"), str)
            and text.strip()
            for block in content
        )
        or (auth_mode(auth_provider) == "accounts" and account_generation(actor) is None)
        or not auth_provider.has_browser_session(request, actor)
    ):
        return None

    # A saved workflow's external-host launch posts its generated prompt as an
    # ordinary message. Its journal already records that run before the POST.
    def ordinary_session() -> bool:
        permissions: PermissionStore | None = getattr(request.app.state, "permission_store", None)
        if permissions is None:
            return False
        account = permissions.get_user(actor)
        if account is None or account.account_generation != account_generation(actor):
            return False
        journal = open_store(conversations)
        return journal is not None and journal.current_workflow_run(session_id) is None

    try:
        return actor if await asyncio.to_thread(ordinary_session) else None
    except SQLAlchemyError:
        return None
