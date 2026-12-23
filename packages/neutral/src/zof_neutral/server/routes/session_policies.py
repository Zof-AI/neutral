"""Routes for per-session policy CRUD.

Session policies are managed via
``POST/GET/PATCH/DELETE /v1/sessions/{session_id}/policies[/{policy_id}]``.

The List endpoint merges store-persisted (``source="session"``) and
spec-declared (``source="spec"``) policies so the UI shows a unified
view. Spec policies have ``id=None`` and cannot be patched or deleted.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any

from fastapi import APIRouter, Request
from sqlalchemy.exc import IntegrityError

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.policies.registry import (
    RESTRICT_ONLY_HANDLERS,
    get_entry,
    is_registered_handler,
    validate_factory_params,
)
from zof_neutral.runtime import get_caps
from zof_neutral.runtime.agent_cache import AgentCache
from zof_neutral.runtime.policies.builder import invalidate_session_policy_specs_cache
from zof_neutral.runtime.policies.command_check import load_agent_spec, session_command_check
from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, AuthProvider
from zof_neutral.server.routes._auth_helpers import get_user_id, require_access
from zof_neutral.server.routes._browser_session import require_browser_session, session_page
from zof_neutral.server.routes._errors import session_not_found
from zof_neutral.server.schemas import (
    _DOTTED_PATH_RE,
    CreateSessionPolicyRequest,
    UpdateSessionPolicyRequest,
)
from zof_neutral.spec.types import FunctionPolicySpec, PolicySpec
from zof_neutral.stores import AgentStore, ConversationStore
from zof_neutral.stores.entities import Conversation, Policy
from zof_neutral.stores.permission_store import PermissionStore
from zof_neutral.stores.policy_store import PolicyStore
from zof_neutral.telemetry import emit as _tel_emit
from zof_neutral.telemetry.anon import anon_user_id as _tel_anon_user_id
from zof_neutral.telemetry.events import PolicyDeletedEvent as _TelPolicyDeletedEvent
from zof_neutral.telemetry.events import PolicyRegisteredEvent as _TelPolicyRegisteredEvent
from zof_neutral.telemetry.installation_id import get_installation_id as _get_installation_id

_logger = logging.getLogger(__name__)

# Sessions of one tree read to say which agents aren't checked, in id order; with more, the
# notice says that some weren't looked at.
_MAX_TREE = 500


def _generate_policy_id() -> str:
    """Generate a unique policy identifier.

    :returns: A bare 32-char hex uuid,
        e.g. ``"a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6"``.
    """
    return uuid.uuid4().hex


def _entity_to_response(policy: Policy) -> dict[str, Any]:
    """Convert a :class:`Policy` entity to a session policy response dict.

    :param policy: The entity to convert.
    :returns: Dict matching :class:`SessionPolicyObject` shape.
    """
    result: dict[str, Any] = {
        "id": policy.id,
        "object": "session.policy",
        "name": policy.name,
        "type": policy.type,
        "handler": policy.handler,
        "enabled": policy.enabled,
        "source": "session",
        "created_at": policy.created_at,
        "updated_at": policy.updated_at,
    }
    if policy.factory_params is not None:
        result["factory_params"] = policy.factory_params
    return result


def _spec_to_response(spec: PolicySpec, source: str) -> dict[str, Any]:
    """Convert a :class:`PolicySpec` to a policy list response dict.

    Used to surface admin (server-wide) policies in the list
    endpoint alongside session policies.

    :param spec: The policy spec from ``RuntimeCaps.default_policies``.
    :param source: Origin label, e.g. ``"admin"``.
    :returns: Dict matching the session policy response shape.
    """
    handler: str | None = None
    policy_type = "unknown"
    if isinstance(spec, FunctionPolicySpec) and spec.function:
        handler = spec.function.path
        policy_type = "function"

    # Look up registry for a description.
    description = None
    if handler:
        entry = get_entry(handler)
        description = entry.description if entry else handler

    return {
        "id": None,
        "object": "session.policy",
        "name": spec.name,
        "type": policy_type,
        "handler": handler,
        "enabled": True,
        "source": source,
        "description": description,
        "created_at": 0,
        "updated_at": None,
    }


def create_session_policies_router(
    store: PolicyStore,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_store: AgentStore | None = None,
    agent_cache: AgentCache | None = None,
) -> APIRouter:
    """Build the session policies router.

    All routes are scoped to
    ``/sessions/{session_id}/policies[/{policy_id}]``.

    When both ``permission_store`` and ``conversation_store``
    are provided (multi-user mode), every handler enforces
    session-level access: read endpoints require ``LEVEL_READ``,
    mutating endpoints require ``LEVEL_EDIT``.

    :param store: The shared :class:`PolicyStore` instance.
    :param conversation_store: Conversation store used to verify
        the session exists and by the permission checker for
        sub-agent session delegation.
    :param auth_provider: Auth provider used to identify the
        requesting user. ``None`` in single-user mode.
    :param permission_store: Permission store used to check
        session-level access grants. ``None`` disables
        permission enforcement.
    :param agent_store: Resolves a session's agent, to say how far
        policies on commands reach. ``None`` leaves that out.
    :param agent_cache: Loads that agent's spec.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()

    def _command_check(session_id: str) -> dict[str, str | None] | None:
        """How far command policies reach in this session, ``None`` when all the way."""
        conversation = conversation_store.get_conversation(session_id)
        if conversation is None or agent_store is None:
            return None
        started: list[Conversation] = []
        has_more = False
        if conversation.root_conversation_id == conversation.id:
            tree = conversation_store.list_spawn_tree(conversation.id, limit=_MAX_TREE)
            has_more = tree.has_more
            started = [row for row in tree.data if row.id != conversation.id and not row.archived]
        specs = {
            agent_id: load_agent_spec(agent_id, agent_store, agent_cache)
            for agent_id in {row.agent_id for row in (conversation, *started)}
        }
        return session_command_check(
            spec=specs[conversation.agent_id],
            conversation=conversation,
            children=[(row, specs[row.agent_id]) for row in started],
            more_children=has_more,
            default_policies=get_caps().default_policies,
            policy_store=store,
        )

    def _require_session_exists(session_id: str) -> None:
        """Raise 404 if the session does not exist.

        :param session_id: The session to check, e.g.
            ``"conv_abc123"``.
        :raises ZofNeutralError: 404 if the session is not found.
        """
        conv = conversation_store.get_conversation(session_id)
        if conv is None:
            raise session_not_found()

    @router.post("/sessions/{session_id}/policies")
    async def create_policy(
        request: Request,
        session_id: str,
        body: CreateSessionPolicyRequest,
    ) -> dict[str, Any]:
        """Create a new session policy.

        Requires ``LEVEL_EDIT`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The owning session, e.g.
            ``"conv_abc123"``.
        :param body: Policy payload including name, type, and
            handler.
        :returns: The created policy as a serialized dict.
        :raises ZofNeutralError: 401/403 if the user lacks edit
            permission, 404 if the session is not found, or 409
            if a policy with the same name already exists.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await require_access(
                user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
            )
        _require_session_exists(session_id)
        if body.type != "python" or body.handler not in RESTRICT_ONLY_HANDLERS:
            if permission_store is not None:
                await require_access(
                    user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
                )
            require_browser_session(
                request,
                auth_provider,
                "add a policy that can change what other policies decide",
                session_page(session_id),
            )
        if body.type == "python":
            # Restrict handlers to the registry allowlist.
            # An arbitrary dotted path is imported and called by the
            # policy engine, so accepting unregistered handlers is RCE.
            # Custom handlers must be added by a server admin via the
            # ``policy_modules`` config so they appear in the registry.
            if not is_registered_handler(body.handler):
                raise ZofNeutralError(
                    f"Policy handler '{body.handler}' is not registered. Only "
                    f"handlers from the policy registry (browse "
                    f"GET /v1/policy-registry) may be attached; a server admin "
                    f"must add custom handlers via the 'policy_modules' config.",
                    code=ErrorCode.INVALID_INPUT,
                )
            # Validate factory_params against the registry schema. Off the event
            # loop: a handler's validator can evaluate user code (CEL dry runs).
            validation_error = await asyncio.to_thread(
                validate_factory_params, body.handler, body.factory_params
            )
            if validation_error:
                raise ZofNeutralError(validation_error, code=ErrorCode.INVALID_INPUT)
        policy_id = _generate_policy_id()
        try:
            policy = store.create(
                policy_id=policy_id,
                session_id=session_id,
                name=body.name,
                type=body.type,
                handler=body.handler,
                factory_params=body.factory_params,
            )
        except IntegrityError as exc:
            raise ZofNeutralError(
                f"Policy with name '{body.name}' already exists in this session",
                code=ErrorCode.CONFLICT,
            ) from exc
        invalidate_session_policy_specs_cache(session_id)
        _logger.info(
            "session_policies/create: user=%s created policy_id=%s session_id=%s handler=%s",
            user_id or "(single-user)",
            policy.id,
            session_id,
            policy.handler,
        )
        try:
            _srv_id = _get_installation_id()
            _anon = _tel_anon_user_id(user_id, _srv_id)
            _tel_emit(
                _TelPolicyRegisteredEvent(
                    installation_id=_srv_id,
                    handler=policy.handler,
                    policy_type=policy.type,
                    scope="session",
                    session_id=session_id,
                    anon_user_id=_anon,
                )
            )
        except Exception:  # noqa: BLE001
            pass
        return _entity_to_response(policy)

    @router.get("/sessions/{session_id}/policies")
    async def list_policies(
        request: Request,
        session_id: str,
    ) -> dict[str, Any]:
        """List all policies for a session.

        Returns both store-persisted (``source="session"``) and
        spec-declared (``source="spec"``) policies. Spec policies
        have ``id=None`` and cannot be patched or deleted.

        Requires ``LEVEL_READ`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The session to query, e.g.
            ``"conv_abc123"``.
        :returns: ``{"object": "list", "data": [...], "command_check": ...}``.
            ``command_check`` is ``null`` when there is nothing to say.
            Otherwise ``policy_notice`` says what a policy on commands can't
            do here, and ``session_notice`` says it for the policies in
            force, and what an agent can't do because it is checked. Either
            may be ``null``.
        :raises ZofNeutralError: 401/403 if the user lacks read
            permission, 404 if the session is not found.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await require_access(
                user_id, session_id, LEVEL_READ, permission_store, conversation_store
            )
        _require_session_exists(session_id)
        # Admin (server-wide) policies from the --config YAML.
        admin_specs = get_caps().default_policies
        admin_data = [_spec_to_response(s, "admin") for s in admin_specs]
        # Session policies from the store.
        session_policies = store.list_for_session(session_id)
        session_data = [_entity_to_response(p) for p in session_policies]
        return {
            "object": "list",
            "data": admin_data + session_data,
            "command_check": await asyncio.to_thread(_command_check, session_id),
        }

    @router.get("/sessions/{session_id}/policies/{policy_id}")
    async def get_policy(
        request: Request,
        session_id: str,
        policy_id: str,
    ) -> dict[str, Any]:
        """Get a single session policy.

        Requires ``LEVEL_READ`` on the session in multi-user mode.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The owning session, e.g.
            ``"conv_abc123"``.
        :param policy_id: The policy to retrieve, e.g.
            ``"pol_abc123"``.
        :returns: The policy as a serialized dict.
        :raises ZofNeutralError: 401/403 if the user lacks read
            permission, or 404 if the policy is not found.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await require_access(
                user_id, session_id, LEVEL_READ, permission_store, conversation_store
            )
        policy = store.get(policy_id, session_id)
        if policy is None:
            raise ZofNeutralError("Policy not found", code=ErrorCode.NOT_FOUND)
        return _entity_to_response(policy)

    @router.patch("/sessions/{session_id}/policies/{policy_id}")
    async def update_policy(
        request: Request,
        session_id: str,
        policy_id: str,
        body: UpdateSessionPolicyRequest,
    ) -> dict[str, Any]:
        """Update a session policy's mutable fields.

        ``type`` is immutable — the caller must delete and
        re-create to change it. Requires ``LEVEL_EDIT``.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The owning session, e.g.
            ``"conv_abc123"``.
        :param policy_id: The policy to update, e.g.
            ``"pol_abc123"``.
        :param body: Fields to update; ``None`` fields are left
            unchanged.
        :returns: The updated policy as a serialized dict.
        :raises ZofNeutralError: 401/403 if the user lacks edit
            permission, 404 if the policy is not found, or 409 if
            renaming would collide with another policy in this
            session.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            # Turning off or changing a policy can let the agent do more: only the owner may.
            await require_access(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
        require_browser_session(
            request, auth_provider, "change this session's policies", session_page(session_id)
        )
        # Validate handler against the existing policy's type.
        if body.handler is not None:
            existing = store.get(policy_id, session_id)
            if existing is None:
                raise ZofNeutralError("Policy not found", code=ErrorCode.NOT_FOUND)
            if existing.type == "url" and not body.handler.startswith("https://"):
                raise ZofNeutralError(
                    "handler must be an https:// URL for type 'url'",
                    code=ErrorCode.INVALID_INPUT,
                )
            if existing.type == "python":
                if not re.match(_DOTTED_PATH_RE, body.handler):
                    raise ZofNeutralError(
                        "handler must be a valid dotted import path for type 'python'",
                        code=ErrorCode.INVALID_INPUT,
                    )
                # Same registry allowlist as create: a PATCH
                # must not be a back door to point a policy at an
                # arbitrary, unregistered callable.
                if not is_registered_handler(body.handler):
                    raise ZofNeutralError(
                        f"Policy handler '{body.handler}' is not registered. Only "
                        f"handlers from the policy registry (browse "
                        f"GET /v1/policy-registry) may be attached; a server admin "
                        f"must add custom handlers via the 'policy_modules' config.",
                        code=ErrorCode.INVALID_INPUT,
                    )
        try:
            policy = store.update(
                policy_id,
                session_id,
                name=body.name,
                handler=body.handler,
                enabled=body.enabled,
            )
        except IntegrityError as exc:
            raise ZofNeutralError(
                f"Policy with name '{body.name}' already exists in this session",
                code=ErrorCode.CONFLICT,
            ) from exc
        if policy is None:
            raise ZofNeutralError("Policy not found", code=ErrorCode.NOT_FOUND)
        invalidate_session_policy_specs_cache(session_id)
        _logger.info(
            "session_policies/update: user=%s updated policy_id=%s session_id=%s",
            user_id or "(single-user)",
            policy_id,
            session_id,
        )
        return _entity_to_response(policy)

    @router.delete("/sessions/{session_id}/policies/{policy_id}")
    async def delete_policy(
        request: Request,
        session_id: str,
        policy_id: str,
    ) -> dict[str, Any]:
        """Delete a session policy.

        Idempotent — deleting a missing policy returns 204.
        Requires ``LEVEL_EDIT``.

        :param request: The incoming request, used to extract the
            user identity.
        :param session_id: The owning session, e.g.
            ``"conv_abc123"``.
        :param policy_id: The policy to delete, e.g.
            ``"pol_abc123"``.
        :returns: ``{"deleted": true}``.
        :raises ZofNeutralError: 401/403 if the user lacks edit
            permission.
        """
        user_id = get_user_id(request, auth_provider)
        if permission_store is not None:
            await require_access(
                user_id, session_id, LEVEL_OWNER, permission_store, conversation_store
            )
        require_browser_session(
            request, auth_provider, "remove this session's policies", session_page(session_id)
        )
        store.delete(policy_id, session_id)
        invalidate_session_policy_specs_cache(session_id)
        _logger.info(
            "session_policies/delete: user=%s deleted policy_id=%s session_id=%s",
            user_id or "(single-user)",
            policy_id,
            session_id,
        )
        try:
            _srv_id = _get_installation_id()
            _anon = _tel_anon_user_id(user_id, _srv_id)
            _tel_emit(
                _TelPolicyDeletedEvent(
                    installation_id=_srv_id,
                    scope="session",
                    session_id=session_id,
                    anon_user_id=_anon,
                )
            )
        except Exception:  # noqa: BLE001
            pass
        return {"deleted": True}

    return router
