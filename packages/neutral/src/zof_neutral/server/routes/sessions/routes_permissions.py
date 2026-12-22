"""Permission management routes."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TypedDict

from fastapi import (
    APIRouter,
    Query,
    Request,
)
from fastapi.responses import Response

from zof_neutral.db.account_authority import target_account_scope
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.native.native_coding_agents import native_coding_agent_for_agent_name
from zof_neutral.runtime.agent_cache import AgentCache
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
    LEVEL_MANAGE,
    LEVEL_OWNER,
    LEVEL_READ,
    RESERVED_USER_PUBLIC,
    AuthProvider,
    canonical_grantee_id,
)
from zof_neutral.server.neutral_rooms import publish_members_changed
from zof_neutral.server.routes._auth_helpers import (
    get_session_owner_id as _get_session_owner_id,
)
from zof_neutral.server.routes._auth_helpers import (
    require_access as _require_access,
)
from zof_neutral.server.routes._auth_helpers import (
    require_user as _require_user,
)
from zof_neutral.server.routes._browser_session import (
    needs_person,
    require_person,
    session_page,
)
from zof_neutral.server.routes._sessions.common import (
    _logger,
    get_server_runner_router,
    set_server_runner_router,
)
from zof_neutral.server.routes._sessions.helpers import (
    _announce_session_added,
)
from zof_neutral.server.routes.scheduled_task_permissions import automation_managing_session
from zof_neutral.server.schemas import (
    AgentObject,
    GrantPermissionRequest,
    MCPServerSummary,
    PermissionObject,
    PolicySummary,
    SkillSummary,
)
from zof_neutral.server.session_sharing import (
    require_grantee_has_account,
    require_public_grant_allowed,
    require_sharing_mode_allows_grant,
)
from zof_neutral.spec.types import (
    FunctionPolicySpec,
    PolicySpec,
)
from zof_neutral.stores import AgentStore, ConversationStore
from zof_neutral.stores.entities import Agent, SessionPermission
from zof_neutral.stores.permission_store import (
    MAX_GRANTS_PAGE_SIZE,
    PermissionStore,
    require_grantee_id_fits,
)
from zof_neutral.telemetry.debug_logging import add_audit_attrs


class _ManagingAutomation(TypedDict):
    id: str
    name: str


class _PermissionListResponse(TypedDict):
    permissions: list[PermissionObject]
    next_cursor: str | None
    # The caller's automation that overwrites this session's sharing on each run.
    managed_by_automation: _ManagingAutomation | None


def _known_display_names(store: PermissionStore, user_ids: Sequence[str]) -> dict[str, str | None]:
    """The store's name for each grantee, or ``None`` where it knows no name.

    The default store echoes the ID back, and an ID is often an email, so an echoed
    ID, an email or a failed lookup stays ``None`` and clients keep their own
    fallback instead of showing an address as a name.
    """
    if not user_ids:
        return {}
    try:
        names = store.display_names(user_ids)
    except Exception:
        _logger.exception("could not look up display names for %d grantees", len(user_ids))
        return dict.fromkeys(user_ids)
    known: dict[str, str | None] = {}
    for user_id in user_ids:
        name = names.get(user_id)
        name = name.strip() if isinstance(name, str) else ""
        known[user_id] = name if name and name != user_id and "@" not in name else None
    return known


def _session_workspace(conversation_store: ConversationStore, session_id: str) -> str | None:
    """Return the session's recorded working directory, or ``None`` if it has none."""
    conversation = conversation_store.get_conversation(session_id)
    return conversation.workspace if conversation is not None else None


def register_permissions_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_cache: AgentCache | None = None,
) -> None:
    """Register the permissions routes on router."""

    @router.put(
        "/sessions/{session_id}/permissions",
        response_model=None,
        responses={200: {"model": PermissionObject}},
    )
    async def grant_permission(
        request: Request,
        session_id: str,
        body: GrantPermissionRequest,
    ) -> PermissionObject:
        """Grant or update a permission on a session.

        Requires manage-level access. Upserts the grant — can
        upgrade or downgrade an existing level unless ``ensure_minimum``
        preserves stronger access. On an accounts server a new
        grant needs a registered account; other modes create the grantee on demand.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session to grant access to,
            e.g. ``"conv_abc123"``.
        :param body: The grant request with ``user_id`` and ``level``.
        :returns: The resulting :class:`PermissionObject`.
        :raises ZofNeutralError: 404 if no session or no access,
            401 if unauthenticated, 400 for a name with no account.
        """
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_MANAGE, permission_store, conversation_store
        )
        # Server-wide sharing policy (see SharingMode), for new grants only. Runs off
        # the event loop in every mode: the mode callable can read a file, and
        # RESTRICTED_READ_ONLY also loads the session's workspace from the store.
        await asyncio.to_thread(
            require_sharing_mode_allows_grant,
            request.app.state,
            level=body.level,
            load_workspace=lambda: _session_workspace(conversation_store, session_id),
        )
        if permission_store is None:
            raise ZofNeutralError(
                "Permissions not enabled",
                code=ErrorCode.INTERNAL_ERROR,
            )
        grantee = canonical_grantee_id(auth_provider, body.user_id)
        require_grantee_id_fits(grantee)
        if grantee == user_id:
            raise ZofNeutralError(
                "Cannot modify your own permissions",
                code=ErrorCode.FORBIDDEN,
            )
        if grantee == RESERVED_USER_PUBLIC:
            if body.user_id != RESERVED_USER_PUBLIC:
                raise ZofNeutralError(
                    "Public access requires the exact public grantee ID",
                    code=ErrorCode.INVALID_INPUT,
                )
            require_public_grant_allowed(request.app.state, level=body.level)
        target = await asyncio.to_thread(permission_store.get_user, grantee)
        # Read before the grantee's account is pinned below, since it reads the caller's.
        by_token = needs_person(request, auth_provider)
        with target_account_scope(grantee, target.account_generation if target else None):
            existing = await asyncio.to_thread(permission_store.get, grantee, session_id)
            if existing is not None and existing.level == LEVEL_OWNER:
                raise ZofNeutralError(
                    "Cannot modify owner permissions",
                    code=ErrorCode.FORBIDDEN,
                )
            # A grant made before names were checked stays changeable.
            if existing is None:
                require_grantee_has_account(auth_provider, grantee, target)
            if by_token:
                # A token may lower access someone has, never give or raise it.
                level = (
                    existing.level if existing is not None and body.ensure_minimum else body.level
                )
                if (
                    existing is None
                    or existing.level < body.level
                    or (
                        level < existing.level
                        and not await asyncio.to_thread(
                            permission_store.lower_grant, grantee, session_id, level
                        )
                    )
                ):
                    require_person(
                        request, auth_provider, "share this session", session_page(session_id)
                    )
                perm = SessionPermission(grantee, session_id, level)
            else:
                await asyncio.to_thread(permission_store.ensure_user, grantee)
                perm = await asyncio.to_thread(
                    permission_store.grant,
                    grantee,
                    session_id,
                    body.level,
                    ensure_minimum=body.ensure_minimum,
                )
        # Push the now-shared session to the GRANTEE's open tabs so it
        # appears in their sidebar without a list poll.
        _announce_session_added(grantee, session_id)
        publish_members_changed(session_id)
        add_audit_attrs(target_user_id=grantee, level=perm.level)
        names = await asyncio.to_thread(_known_display_names, permission_store, [perm.user_id])
        return PermissionObject(
            user_id=perm.user_id,
            conversation_id=perm.conversation_id,
            level=perm.level,
            display_name=names.get(perm.user_id),
        )

    @router.delete(
        "/sessions/{session_id}/permissions/{target_user_id}",
        status_code=204,
        response_model=None,
    )
    async def revoke_permission(
        request: Request,
        session_id: str,
        target_user_id: str,
    ) -> Response:
        """Revoke a permission on a session — someone else's, or your own.

        Two shapes, one endpoint:

        * *Revoke* — removing **another** user's grant is a management
          action and needs manage access.
        * *Leave* — removing **your own** grant ("unshare myself", so a
          shared session stops cluttering your sidebar) needs only read
          access, since giving up access requires no privilege.

        Either way the owner grant is protected: it is what keeps the
        session reachable, so revoking it would orphan the session. That
        guard covers the self case too — an owner cannot leave, and
        archives or deletes instead. A manage-level *grantee* is still a
        guest and may leave. Leaving records no lasting refusal, so the
        owner re-granting brings the session back.

        Idempotent: 204 whether or not a grant existed.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session to revoke access from,
            e.g. ``"conv_abc123"``.
        :param target_user_id: The grantee ID returned by the grant or list
            response, or the caller's own ID to leave, e.g. ``"alice@example.com"``.
        :returns: 204 No Content.
        :raises ZofNeutralError: 404 if no session or no access, 403 when the
            target holds the owner grant, 400 when leaving a sub-agent
            session, 401 if unauthenticated.
        """
        user_id = _require_user(request, auth_provider)
        # Leaving needs only read access; revoking someone else needs manage.
        leaving_self = target_user_id == user_id
        await _require_access(
            user_id,
            session_id,
            LEVEL_READ if leaving_self else LEVEL_MANAGE,
            permission_store,
            conversation_store,
        )
        if permission_store is None:
            raise ZofNeutralError(
                "Permissions not enabled",
                code=ErrorCode.INTERNAL_ERROR,
            )
        # Single-user mode has one identity that owns everything, so a
        # self-revoke there could only strand the local user's own sessions.
        if leaving_self and user_id is None:
            raise ZofNeutralError(
                "Cannot leave a session on a single-user server.",
                code=ErrorCode.FORBIDDEN,
            )
        # A sub-agent holds no grant of its own — access delegates to its
        # parent — so revoking here would delete nothing and still report
        # success, leaving the row in place. Scoped to the self case: the
        # manager path is unchanged.
        if leaving_self:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
            if conv is not None and conv.parent_conversation_id is not None:
                raise ZofNeutralError(
                    "This is a sub-agent session; its access comes from its parent. "
                    f"Leave the parent session {conv.parent_conversation_id!r} instead.",
                    code=ErrorCode.INVALID_INPUT,
                )
        existing = await asyncio.to_thread(permission_store.get, target_user_id, session_id)
        if existing is not None and existing.level == LEVEL_OWNER:
            raise ZofNeutralError(
                "Cannot leave a session you own. Delete or archive it instead."
                if leaving_self
                else "Cannot revoke owner permissions",
                code=ErrorCode.FORBIDDEN,
            )
        await asyncio.to_thread(permission_store.revoke, target_user_id, session_id)
        publish_members_changed(session_id)
        # The leaver's own tab drops the row via the client mutation's success
        # handler; their other tabs converge on the next watch-set diff, which
        # reports the now-inaccessible id as removed. No extra push needed.
        add_audit_attrs(target_user_id=target_user_id, left_self=leaving_self)
        return Response(status_code=204)

    @router.get(
        "/sessions/{session_id}/owner",
        response_model=None,
    )
    async def get_session_owner(
        request: Request,
        session_id: str,
    ) -> dict[str, str | None]:
        """Return the owner of a session.

        Requires read-level access.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session to look up,
            e.g. ``"conv_abc123"``.
        :returns: ``{"owner": "<user_id>"}`` or
            ``{"owner": null}``.
        """
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        return {
            "owner": await asyncio.to_thread(_get_session_owner_id, session_id, permission_store)
        }

    @router.get(
        "/sessions/{session_id}/permissions",
        response_model=None,
    )
    async def list_permissions(
        request: Request,
        session_id: str,
        limit: int = Query(default=100, ge=1, le=MAX_GRANTS_PAGE_SIZE),
        after: str | None = Query(default=None, description="Cursor: user_id to start after"),
    ) -> _PermissionListResponse:
        """List permission grants on a session with cursor pagination.

        Requires manage-level access. ``managed_by_automation`` names the caller's
        shared continue-session automation that syncs this session's sharing on each
        run, overwriting changes made here.

        :param request: The incoming FastAPI request (for auth).
        :param session_id: Session to list grants for,
            e.g. ``"conv_abc123"``.
        :param limit: Max grants to return (1–1000, default 100).
        :param after: Cursor — user_id to start after (exclusive).
        :returns: ``{"permissions": [...], "next_cursor": str|null,
            "managed_by_automation": {"id": str, "name": str}|null}``.
        :raises ZofNeutralError: 404 if no session or no access.
        """
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_MANAGE, permission_store, conversation_store
        )
        if permission_store is None:
            raise ZofNeutralError(
                "Permissions not enabled",
                code=ErrorCode.INTERNAL_ERROR,
            )
        grants, next_cursor = await asyncio.to_thread(
            permission_store.list_for_session, session_id, limit=limit, after_user_id=after
        )
        state = request.app.state
        try:
            managing = await automation_managing_session(
                session_id,
                user_id,
                conversation_store=conversation_store,
                scheduled_task_store=(
                    getattr(state, "scheduled_task_store", None)
                    if getattr(state, "automations_available", lambda: False)()
                    else None
                ),
                permission_store=permission_store,
            )
        except Exception:
            # The marker only informs the share dialog; the grants list must still load.
            _logger.exception("could not find the automation managing session %s", session_id)
            managing = None
        names = await asyncio.to_thread(
            _known_display_names, permission_store, [g.user_id for g in grants]
        )
        return {
            "permissions": [
                PermissionObject(
                    user_id=g.user_id,
                    conversation_id=g.conversation_id,
                    level=g.level,
                    display_name=names.get(g.user_id),
                )
                for g in grants
            ],
            "next_cursor": next_cursor,
            "managed_by_automation": (
                {"id": managing.id, "name": managing.name} if managing is not None else None
            ),
        }


def _policy_type(spec: PolicySpec) -> str:
    """Return ``"function"`` for all policies."""
    if isinstance(spec, FunctionPolicySpec):
        return "function"
    return "unknown"


def _policy_description(spec: PolicySpec) -> str | None:
    """Return a short description for a policy spec.

    Looks up the policy registry for a human-readable
    description; falls back to the callable path.
    """
    if isinstance(spec, FunctionPolicySpec) and spec.function:
        from zof_neutral.policies.registry import get_entry

        entry = get_entry(spec.function.path)
        return entry.description if entry else spec.function.path
    return None


def _to_agent_object(
    agent: Agent,
    cache: AgentCache | None,
    *,
    mcp_servers_editable: bool,
    terminals_override: list[str] | None = None,
    mcp_selection: dict[str, str] | None = None,
    mcp_registry_editable: bool = False,
) -> AgentObject:
    """
    Convert a runtime :class:`Agent` entity to an API-layer
    :class:`AgentObject`.

    Loads the agent spec from *cache* to populate ``mcp_servers``,
    ``policies``, ``skills``, and (when the stored row has none) the
    ``description``. If the cache is ``None``, the spec is not
    cached, or the load fails, those fall back to empty lists / the
    stored value rather than raising — the endpoint must not fail
    because one spec can't be read.

    :param agent: The runtime agent entity.
    :param cache: Agent cache, or ``None`` in test setups.
    :param terminals_override: Selected host's shell inventory. Applied only
        when the loaded spec is a recognized native wrapper.
    :param mcp_selection: Session MCP selection labels, when called for a session.
    :param mcp_registry_editable: Whether the caller can change session MCP selections.
    :param mcp_servers_editable: Whether the authenticated caller may mutate
        MCP configuration for the session serving this object.
    :returns: An :class:`AgentObject` for the API response.
    """
    mcp_servers: list[MCPServerSummary] = []
    policies: list[PolicySummary] = []
    skills: list[SkillSummary] = []
    terminals: list[str] = []
    loads_user_settings = True
    # Harness/kind for the UI; None until the spec loads (mirrors the
    # GET /v1/agents catalog so both endpoints report it consistently).
    harness: str | None = None
    # Prefer the stored entity's description; fall back to the spec's
    # top-level description when the stored value is unset (single-file
    # YAML agents don't persist it at registration today). Lets the
    # new-session picker show a hover description without a migration.
    description: str | None = agent.description
    if cache is not None:
        try:
            loaded = cache.load(
                agent.id, agent.bundle_location, expand_env=agent.operator_authored
            )
            harness = loaded.spec.executor.harness_kind
            if description is None:
                description = loaded.spec.description
            # Declared terminal names, in spec order — the Web UI
            # gates its "new terminal" affordance on this list.
            terminals = (
                list(terminals_override)
                if terminals_override is not None
                and native_coding_agent_for_agent_name(loaded.spec.name) is not None
                else list(loaded.spec.terminals or {})
            )
            # Bundled suggestions stay available while the host catalog loads.
            skills = [
                SkillSummary(name=s.name, description=s.description, display_name=s.display_name)
                for s in loaded.spec.skills
                if s.user_invocable
            ]
            loads_user_settings = loaded.spec.loads_user_settings
            from zof_neutral.stores.mcp_selection import selected_mcp_spec

            mcp_servers = [
                MCPServerSummary(
                    name=srv.name,
                    transport=srv.transport,
                    description=srv.description,
                    url=srv.url,
                    headers=dict.fromkeys(srv.headers, "[REDACTED]") if srv.headers else {},
                    command=srv.command,
                    args=srv.args,
                )
                for srv in selected_mcp_spec(loaded.spec, mcp_selection or {}).mcp_servers
            ]
            if loaded.spec.guardrails and loaded.spec.guardrails.policies:
                policies = [
                    PolicySummary(
                        name=ps.name,
                        type=_policy_type(ps),
                        on=[
                            f"{sel.phase.value}:{sel.tool_name}"
                            if sel.tool_name
                            else sel.phase.value
                            for sel in (ps.on or [])
                        ],
                        description=_policy_description(ps),
                    )
                    for ps in loaded.spec.guardrails.policies
                ]
        except Exception:
            _logger.debug(
                "Failed to load spec for agent %s; mcp_servers/policies will be empty",
                agent.id,
                exc_info=True,
            )
    return AgentObject(
        id=agent.id,
        name=agent.name,
        version=agent.version,
        description=description,
        created_at=agent.created_at,
        updated_at=agent.updated_at,
        harness=harness,
        mcp_servers=mcp_servers,
        mcp_registry_editable=mcp_registry_editable,
        mcp_servers_editable=(
            mcp_servers_editable
            and agent.session_id is not None
            and not (harness or "").endswith("-native")
        ),
        policies=policies,
        skills=skills,
        terminals=terminals,
        loads_user_settings=loads_user_settings,
    )
