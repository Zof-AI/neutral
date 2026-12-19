"""Elicitation routes: resolve and get elicitations."""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import (
    APIRouter,
    Request,
)

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.routing import RunnerRouter
from zof_neutral.runtime import (
    pending_elicitations,
)
from zof_neutral.runtime.policies.approval import _ELICITATION_MODE
from zof_neutral.server._elicitation_registry import (
    _harness_elicitation_owners,
    _harness_elicitation_registry,
    _harness_parked_elicitations,
    _harness_pre_resolved_elicitations,
    _ParkedHarnessElicitation,
    _PreResolvedHarnessElicitation,
)
from zof_neutral.server.auth import (
    LEVEL_EDIT,
    AuthProvider,
)
from zof_neutral.server.neutral_room_folder import RetryLater
from zof_neutral.server.neutral_rooms import ROOM_AGENT_STOPPED, default_agent
from zof_neutral.server.room_direct_writes import (
    ROOM_JOINING,
    handed_off,
    has_bound_runner_authority,
    room_closed_sentence,
    room_closed_to_direct_writes,
    room_is_joining,
    settle_sub_agent,
)
from zof_neutral.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from zof_neutral.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from zof_neutral.server.routes._errors import session_not_found as _session_not_found
from zof_neutral.server.routes._sessions.common import (
    _logger,
    get_server_runner_router,
    set_server_runner_router,
)
from zof_neutral.server.routes._sessions.helpers import (
    _apply_pending_policy_ask_writes,
    _record_approval_answer,
    _require_answerable,
    note_browser_answer,
)
from zof_neutral.server.routes._sessions.orchestration import (
    _resolve_elicitation,
)
from zof_neutral.server.schemas import (
    ElicitationAnswer,
)
from zof_neutral.server.shown_requests import DIGEST_KEY, SHORTENED_KEY
from zof_neutral.stores import AgentStore, ConversationStore
from zof_neutral.stores.permission_store import PermissionStore

# Level needed to view or answer an elicitation. Elicitations carry
# collaborative prompts (``AskUserQuestion``, plan review, MCP forms) as
# well as policy ASK gates, and the in-band ``approval`` session event
# resolves the same elicitations at the events route's edit bar — so the
# two paths must stay at the same level. Raising it to owner is a product
# decision that needs a "waiting for the owner" UI state first.
ELICITATION_RESOLVE_LEVEL: int = LEVEL_EDIT


def _room_runner_closed(request: Request, conv: Any) -> bool:
    """Whether a room's own runner takes no answers: it has members and the caller isn't it.

    A handed-off agent takes none even from its own runner: its worktree is its successor's.
    """
    return room_closed_to_direct_writes(request.app.state, conv.labels) and (
        handed_off(conv.labels)
        or (
            default_agent(conv, None) is not None
            and not has_bound_runner_authority(request.headers, conv)
        )
    )


def register_elicitations_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the elicitations routes on router."""

    @router.post(
        "/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        status_code=202,
        # response_model=None: the body is a small acknowledgement
        # dict, not a domain model.
        response_model=None,
    )
    async def resolve_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
        body: ElicitationAnswer,
    ) -> dict[str, bool]:
        """
        Resolve an outstanding elicitation by its URL (URL-based
        elicitation).

        The dedicated, RESTful counterpart to delivering a verdict
        via the ``type == "approval"`` event on
        ``POST /v1/sessions/{id}/events``. An elicitation request
        published in ``mode == "url"`` carries this endpoint's path
        as its ``params.url``; the client hits it directly with the
        MCP :class:`ElicitationResult` body instead of POSTing a
        generic approval event. The verdict routes through the
        shared :func:`_resolve_elicitation`, so resolution semantics
        are identical to the event path.

        The ``elicitation_id`` is taken from the URL rather than the
        body, so the unguessable id (``secrets.token_hex(16)``) is
        the capability scoping the resolution — combined with the
        :data:`ELICITATION_RESOLVE_LEVEL` gate below (edit, not owner:
        any collaborator who can drive the agent may answer it) and
        the server-side ownership check inside
        :func:`_resolve_elicitation`.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation to
            resolve, e.g. ``"elicit_abc123"``. Taken from the URL
            path, not the body.
        :param body: The MCP-shaped verdict — ``action``
            (``"accept"`` / ``"decline"`` / ``"cancel"``) plus
            optional form ``content``.
        :returns: ``{"queued": False}`` — resolution is synchronous
            and persists no conversation item.
        :raises ZofNeutralError: 404 if no session exists.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, ELICITATION_RESOLVE_LEVEL, permission_store, conversation_store
        )
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()
        conv = await settle_sub_agent(request.app.state, conversation_store, conv)
        if room_is_joining(conv.id) and not has_bound_runner_authority(request.headers, conv):
            raise RetryLater(ROOM_JOINING)
        if _room_runner_closed(request, conv):
            # The room's own turn was stopped when members joined; an answer must not resume it.
            raise ZofNeutralError(
                room_closed_sentence(conv.labels, ROOM_AGENT_STOPPED), code=ErrorCode.CONFLICT
            )
        _resolve_data = {"elicitation_id": elicitation_id, **body.model_dump(exclude_none=True)}
        _resolve_data = await _require_answerable(
            request, user_id, auth_provider, conv, conversation_store, _resolve_data
        )
        note_browser_answer(request, auth_provider, session_id, _resolve_data)
        _record_approval_answer(session_id, _resolve_data, user_id)
        await _resolve_elicitation(
            session_id, _resolve_data, runner_router, conversation_store, answered_by=user_id
        )
        # Apply any policy writes deferred by the relay tool-call ASK gate
        # (e.g. a cost-budget checkpoint) now that the verdict is in.
        await _apply_pending_policy_ask_writes(
            session_id, conv, conversation_store, agent_store, _resolve_data
        )
        return {"queued": False}

    @router.get(
        "/sessions/{session_id}/elicitations/{elicitation_id}",
        # Internal elicitation flow — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
    )
    async def get_elicitation(
        request: Request,
        session_id: str,
        elicitation_id: str,
        full: bool = False,
    ) -> dict[str, Any]:
        """
        Return the state of a pending elicitation as JSON.

        Used by the frontend's standalone approval page
        (``/approve/:sessionId/:elicitationId``) to fetch the
        elicitation prompt and render approve/reject controls.
        The payload is read from the in-memory
        :mod:`zof_neutral.runtime.pending_elicitations` index — no
        database persistence required.

        :param request: The inbound request, used for identity
            extraction.
        :param session_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param elicitation_id: Correlation id of the elicitation,
            e.g. ``"elicit_abc123"``.
        :param full: Also return ``full_request``, the whole text, with the digest that
            approves it. The card alone can't approve a request it cuts short.
        :returns: JSON with ``status`` (``"pending"`` or
            ``"resolved"``), and when pending: ``message``,
            ``phase``, ``policy_name``, ``content_preview``. Native requests
            may include ``resolution`` (``"unanswered"`` or ``"confirmed"``)
            after clearing; absence alone does not prove native confirmation.
        :raises ZofNeutralError: 404 if the session does not exist.
        """
        user_id = _get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, ELICITATION_RESOLVE_LEVEL, permission_store, conversation_store
        )
        if access.conversation is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is None:
                raise _session_not_found()

        found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
        if found is None:
            resolution = pending_elicitations.native_resolution_for(session_id, elicitation_id)
            return {"status": "resolved", **({"resolution": resolution} if resolution else {})}

        _conv_id, event = found
        params_value = event.get("params")
        params = params_value if isinstance(params_value, dict) else {}
        if params.get("target_session_id") not in (None, session_id):
            return {"status": "resolved"}
        whole = pending_elicitations.full_request_for(session_id, elicitation_id) if full else None
        if whole is not None and whole.shown != params.get(DIGEST_KEY):
            whole = None
        return {
            "status": "pending",
            "message": params.get("message", "Approval required"),
            "phase": params.get("phase", ""),
            "policy_name": params.get("policy_name", ""),
            "content_preview": params.get("content_preview", ""),
            **{
                key: params[key]
                for key in (
                    "native_delivery",
                    "permission_directories",
                    "file_edit",
                    "cwd",
                    DIGEST_KEY,
                    SHORTENED_KEY,
                )
                if key in params
            },
            **(
                {"full_request": whole.text, DIGEST_KEY: whole.digest} if whole is not None else {}
            ),
        }
