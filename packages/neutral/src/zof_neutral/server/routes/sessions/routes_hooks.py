"""Hook routes: permission requests, policy evaluation, elicitation hooks."""

from __future__ import annotations

import asyncio
import json
import math
import re
import weakref
from collections.abc import Callable, Iterable
from typing import Any, NamedTuple

from fastapi import (
    APIRouter,
    Depends,
    Request,
    status,
)
from fastapi.responses import Response

from zof_neutral.errors import ElicitationDeclinedError, ErrorCode, ZofNeutralError
from zof_neutral.harness_aliases import canonicalize_harness, harness_account_key
from zof_neutral.harnesses.codex_native.elicitation import codex_elicitation_id
from zof_neutral.native.native_coding_agents import (
    native_coding_agent_for_harness,
    native_coding_agent_for_wrapper_label,
)
from zof_neutral.native.policy_allow_cache import ALLOW_CACHE_FIELD, MAX_ALLOW_CACHE_SECONDS
from zof_neutral.pi_extension_ui import timeout_seconds, to_elicitation_params, to_ui_response
from zof_neutral.runner.routing import RunnerRouter
from zof_neutral.runtime import (
    get_agent_cache,
    get_caps,
    get_policy_store,
    pending_inputs,
)
from zof_neutral.runtime.agent_cache import AgentCache
from zof_neutral.runtime.caps import RuntimeCaps
from zof_neutral.runtime.policies.approval import _ELICITATION_MODE
from zof_neutral.runtime.policies.builder import (
    any_policies_apply,
    build_policy_engine,
    policy_specs_cache_age,
)
from zof_neutral.runtime.policies.engine import PolicyEngine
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
    LEVEL_READ,
    AuthProvider,
)
from zof_neutral.server.neutral_room_mode import in_room
from zof_neutral.server.permissions import check_session_access
from zof_neutral.server.room_direct_writes import (
    collaboration_on,
    room_typing_refusal,
    settle_sub_agent,
)
from zof_neutral.server.routes._auth_helpers import (
    get_user_id as _get_user_id,
)
from zof_neutral.server.routes._auth_helpers import (
    require_access as _require_access,
)
from zof_neutral.server.routes._auth_helpers import (
    require_access_and_level as _require_access_and_level,
)
from zof_neutral.server.routes._codex_elicitation import parse_codex_elicitation_request
from zof_neutral.server.routes._content_type import (
    require_json_content_type,
)
from zof_neutral.server.routes._sessions.common import (
    _CLAUDE_NATIVE_EDIT_TOOLS,
    _EVALUATE_HOOK_ELICITATION_ID_RE,
    _TURN_ACTOR_LABEL,
    _llm_response_denied_turns,
    _logger,
    _runner_relay_tasks,
    get_server_runner_router,
    set_server_runner_router,
)
from zof_neutral.server.routes._sessions.helpers import (
    _allow_all_edits_eligible,
    _allow_auto_mode_eligible,
    _allow_remember_eligible,
    _build_actor,
    _build_evaluation_context,
    _claude_native_permission_directories,
    _claude_native_remember_host,
    _client_supplied_hook_elicitation_id,
    _emit_server_routing_decision,
    _forward_session_change_to_runner,
    _get_runner_client,
    _native_ask_gate_lock,
    _publish_policy_denied,
    _resolve_harness,
    _structured_ask_user_question,
    store_answered_claude_mode,
)
from zof_neutral.server.routes._sessions.orchestration import (
    _hold_native_ask_gate,
    _publish_and_wait_for_harness_elicitation,
    _spawn_gateway_backed,
    _spawn_native_blocked_notice_forward,
)
from zof_neutral.server.schemas import (
    ElicitationRequestParams,
)
from zof_neutral.server.shown_requests import plan_asks_for_more
from zof_neutral.spec.types import (
    Phase,
    PolicyAction,
)
from zof_neutral.stores import AgentStore, ConversationStore
from zof_neutral.stores.entities import Conversation
from zof_neutral.stores.permission_store import PermissionStore
from zof_neutral.stores.policy_store import PolicyStore
from zof_neutral.telemetry.debug_logging import add_audit_attrs
from zof_neutral.terminal_line import (
    OLDER_HOST_LINE,
    TERMINAL_LINE_KEY,
    TERMINAL_SEND_TOOL,
    without_typed_text,
)
from zof_neutral.util.command_check import POLICY_LOOKUP_PHASE

#: Policy-name vendor for a native agent key, where the two differ. Mirrors
#: ``POLICY_NAME_VENDORS`` in ``web/src/lib/nativeCodingAgents.ts``, which resolves
#: a card's glyph and name from the ``<vendor>_native_`` prefix.
_NATIVE_POLICY_VENDORS: dict[str, str] = {"antigravity": "agy"}


# Serializes same-session policy-engine builds: each build seeds declared label initial
# values with a read-then-write that can overwrite a value an evaluation already updated.
# custom-lint: disable-next=workspace-scoped-cache -- lock; collision only serializes
_policy_engine_build_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _require_vendor_prompt_id(elicitation_id: str, *vendors: str) -> None:
    """Keep each hook to its own vendor's ids, so it can't answer for another prompt."""
    if not any(elicitation_id.startswith(f"elicit_{vendor}_") for vendor in vendors):
        raise ZofNeutralError(
            "This elicitation id doesn't belong to this hook.", code=ErrorCode.INVALID_INPUT
        )


def _policy_engine_build_lock(session_id: str) -> asyncio.Lock:
    """
    Return the lock serializing policy-engine builds for one session.

    Get-or-create is race-free because there is no ``await`` between the
    lookup and the insert (single event loop). Entries disappear once no
    caller holds the lock.

    :param session_id: Zof Neutral conversation id being evaluated, e.g. ``"conv_abc123"``.
    :returns: The :class:`asyncio.Lock` shared by concurrent builds for ``session_id``.
    """
    lock = _policy_engine_build_locks.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _policy_engine_build_locks[session_id] = lock
    return lock


async def _build_policy_engine_serialized(
    session_id: str,
    build: Callable[..., PolicyEngine],
    *args: Any,
) -> PolicyEngine:
    """
    Run ``build`` on a worker thread while holding the session's build lock.

    The locked build runs in its own task behind :func:`asyncio.shield`, so a
    cancelled request keeps the lock until its worker thread finishes instead of
    letting the next same-session build overlap it.

    :param session_id: Zof Neutral conversation id being evaluated, e.g. ``"conv_abc123"``.
    :param build: Synchronous engine factory, e.g. the handler's ``_build_engine``.
    :param args: Positional arguments for ``build``.
    :returns: The built :class:`PolicyEngine`.
    """

    async def locked_build() -> PolicyEngine:
        async with _policy_engine_build_lock(session_id):
            return await asyncio.to_thread(build, *args)

    task = asyncio.ensure_future(locked_build())
    # Retrieve the outcome even if the caller was cancelled, so a failure isn't reported as
    # an unretrieved task exception.
    task.add_done_callback(lambda done: done.cancelled() or done.exception())
    return await asyncio.shield(task)


# OpenCode's built-in tools; any other OpenCode tool may come from a project server or plugin.
# Names with an underscore are left out, as a project server could produce the same key.
_OPENCODE_BUILTIN_TOOLS = frozenset(
    {
        "bash",
        "batch",
        "browser",
        "codesearch",
        "edit",
        "glob",
        "grep",
        "invalid",
        "list",
        "ls",
        "lsp",
        "multiedit",
        "patch",
        "question",
        "read",
        "shell",
        "skill",
        "subagent",
        "task",
        "todoread",
        "todowrite",
        "webfetch",
        "websearch",
        "write",
    }
)


def _names_every_mcp_tool(harness: str | None) -> bool:
    # These harnesses' hooks spell every MCP tool mcp__<server>__<tool>; any other gets the broad rule.
    return harness_account_key(harness) in ("claude", "codex") or canonicalize_harness(
        harness
    ) in ("antigravity", "antigravity-native")


def _opencode_server_key(server: str) -> str:
    # OpenCode keys a server's tools by its name with unsafe characters replaced.
    return re.sub(r"[^A-Za-z0-9_-]", "_", server)


def _is_own_mcp_tool(
    name: str | None,
    server_names: Iterable[str] = (),
    *,
    broad: bool = False,
    is_result: bool = False,
    harness: str | None = None,
) -> bool:
    """Whether a native tool name is from an MCP server other than Zof Neutral's own.

    Harnesses spell the name ``mcp__<server>__<tool>``, ``<server>__<tool>`` or (OpenCode)
    ``<server>_<tool>``. OpenCode, or a harness whose naming is unknown, can load servers
    the session never selected, so under *broad* every non-built-in tool counts. A result
    under Zof Neutral's own name counts too: the name alone doesn't prove who answered. The
    runner vouches for Zof Neutral's own calls before this is asked.
    """
    if name is None:
        return False
    if name.startswith("mcp__"):
        # Only Claude Code and Codex let the runner tell a look-alike of our own server apart.
        return not name.startswith("mcp__zof-neutral__") or harness_account_key(harness) in (
            "claude",
            "codex",
        )
    if broad:
        # Pi says where each of its tools comes from, so a name isn't enough.
        if canonicalize_harness(harness) == "pi-native":
            return True
        return name not in _OPENCODE_BUILTIN_TOOLS and (
            is_result or not name.startswith("zof-neutral_")
        )
    return any(
        name.startswith(f"{_opencode_server_key(server)}_")
        for server in server_names
        if server != "zof-neutral"
    )


def _no_policy_allow_body(
    caps: RuntimeCaps,
    session_id: str,
    policy_store: PolicyStore | None,
    root_session_id: str | None = None,
) -> dict[str, object]:
    """Build the ALLOW body for an evaluation where no policies apply.

    When the operator enables the allow cache, the body says how long the
    session's native hooks may reuse this answer instead of asking again: the
    configured window, capped, minus the age of the policy lists behind the
    answer. A policy change therefore reaches native hooks within the window.

    :param caps: The server's runtime caps.
    :param session_id: The evaluated session, e.g. ``"conv_abc123"``.
    :param policy_store: The policy store the no-policy answer read.
    :param root_session_id: The session's tree root, e.g. ``"conv_root"``,
        whose inherited policy list the answer also read.
    :returns: The response body, e.g.
        ``{"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 42.5}``.
    """
    body: dict[str, object] = {"result": "POLICY_ACTION_ALLOW"}
    resolver = caps.native_hook_allow_cache_seconds
    if resolver is None:
        return body
    try:
        seconds = float(resolver())
    except Exception:  # A broken resolver must not fail the gate.
        _logger.warning("native hook allow-cache resolver failed; not caching", exc_info=True)
        return body
    if not math.isfinite(seconds):
        _logger.warning("native hook allow-cache window %r is not finite; not caching", seconds)
        return body
    seconds = min(seconds, MAX_ALLOW_CACHE_SECONDS)
    seconds -= policy_specs_cache_age(session_id, policy_store, root_session_id)
    if seconds > 0:
        body[ALLOW_CACHE_FIELD] = seconds
    return body


def _create_route_decision_id(
    session_id: str,
    conversation_store: ConversationStore,
) -> str | None:
    """Return the decision id of a session's create-time routing card.

    The create emits the card but leaves the route-once label unclaimed,
    because the prompt the user finally submits may not be the one it routed.
    When it IS the same prompt, the first-prompt hook claims this decision
    rather than making a second one.

    :param session_id: Session/conversation identifier.
    :param conversation_store: Store exposing ``list_items``.
    :returns: The applied ``"session"``-scope decision id, or ``None`` when
        the session has none.
    """
    try:
        page = conversation_store.list_items(session_id, type="routing_decision", order="asc")
    except (OSError, ValueError):
        _logger.warning(
            "route-turn: could not read session=%s routing decisions", session_id, exc_info=True
        )
        return None
    for item in page.data:
        data = item.data
        if getattr(data, "scope", None) == "session" and getattr(data, "applied", False):
            decision_id = getattr(data, "decision_id", None)
            if isinstance(decision_id, str) and decision_id:
                return decision_id
    return None


def register_hooks_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    runner_router: RunnerRouter | None = None,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
    agent_cache: AgentCache | None = None,
) -> None:
    """Register the hooks routes on router."""

    @router.post(
        "/sessions/{session_id}/hooks/permission-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def claude_permission_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Claude Code ``PermissionRequest`` HTTP hook endpoint, also used by Kimi and Devin.

        Kimi and Devin identify callbacks with namespaced elicitation ids. Reject a
        callback targeting a different known native harness before publishing
        a card; legacy sessions without native metadata retain compatibility.

        Receives Claude Code's PermissionRequest hook payload (tool
        name + input the user would otherwise see a TUI prompt for),
        publishes a ``response.elicitation_request`` SSE event on the
        session stream so the web UI's :file:`ApprovalCard` renders
        inline, and long-polls until the verdict arrives via the
        session ``approval`` event path.

        Response shape follows Claude Code's PermissionRequest hook
        contract: ``hookSpecificOutput.decision.behavior`` is
        ``"allow"`` or ``"deny"``. On timeout the endpoint returns
        ``200`` with an empty body — Claude Code treats that as
        "defer to the TUI prompt", which matches the wrapper's
        fail-ask contract (UI unreachable / unattended → fall back
        to terminal-side approval).

        Auth: standard session ACL — the wrapper's outbound headers
        (``ap_auth_headers`` in :func:`build_hook_settings`) carry
        the same Bearer token used for every other Zof Neutral request. For
        local-server mode (no auth provider), unauth'd calls are
        allowed.

        :param request: FastAPI request — body is Claude Code's
            PermissionRequest payload as JSON.
        :param session_id: Zof Neutral conversation id from the URL path.
        :returns: Claude PermissionRequest hookSpecificOutput JSON,
            or ``200`` with empty body on timeout (fail-ask).
        :raises ZofNeutralError: 404 if the session doesn't exist,
            400 if the body fails JSON parse or is missing ``tool_name``,
            409 if the callback targets a different native harness.
        """
        from zof_neutral.server.routes import sessions as _sf

        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise ZofNeutralError(
                f"Invalid JSON in PermissionRequest hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise ZofNeutralError(
                "PermissionRequest hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        tool_name = payload.get("tool_name")
        if not isinstance(tool_name, str) or not tool_name:
            raise ZofNeutralError(
                "PermissionRequest hook body must include a non-empty 'tool_name' string.",
                code=ErrorCode.INVALID_INPUT,
            )
        tool_input = payload.get("tool_input")
        if tool_input is not None and not isinstance(tool_input, dict):
            raise ZofNeutralError(
                "PermissionRequest hook body 'tool_input' must be an object when present.",
                code=ErrorCode.INVALID_INPUT,
            )
        # Claude Code's PermissionRequest payload carries no
        # ``tool_use_id`` (verified against a real payload — the field
        # is absent, not merely unstable; the id is only minted when the
        # tool call is emitted, AFTER this permission check). And newer
        # builds can write the transcript ``function_call`` (tool_use)
        # before this hook returns — so neither can correlate/resolve the
        # parked request. The parked wait ends on one of three signals: an
        # explicit web verdict, hook disconnect, or the mirrored
        # ``function_call_output`` (tool_result) for this gated tool,
        # which — unlike the tool_use — is written only AFTER the
        # prompt was answered in the TUI. We pass ``tool_name`` /
        # ``tool_input`` below so that result can be correlated back to
        # THIS prompt (see _signal_terminal_resolved_harness_elicitation).
        cwd = payload.get("cwd")
        if cwd is not None and not isinstance(cwd, str):
            cwd = None
        permission_mode = payload.get("permission_mode")
        if permission_mode is not None and not isinstance(permission_mode, str):
            permission_mode = None
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise ZofNeutralError("Session not found", code=ErrorCode.NOT_FOUND)
        harness = await asyncio.to_thread(
            _resolve_harness, conv, agent_store=agent_store, agent_cache=agent_cache
        )
        native_agent = native_coding_agent_for_harness(harness) or (
            native_coding_agent_for_wrapper_label(conv.labels.get("zof_neutral.wrapper"))
        )
        # A room's mode is the room's: an approval here covers one request, never a wider mode.
        room = await asyncio.to_thread(in_room, conversation_store, conv)
        # Check ownership after the metadata awaits, without yielding before registration.
        elicitation_id = _client_supplied_hook_elicitation_id(payload, session_id)
        hook_vendor = "claude"
        if elicitation_id:
            _require_vendor_prompt_id(elicitation_id, "claude", "kimi", "devin")
            for vendor in ("kimi", "devin"):
                if elicitation_id.startswith(f"elicit_{vendor}_"):
                    hook_vendor = vendor
                    break
        elif native_agent is not None and native_agent.key == "devin":
            # Older Devin hooks send no id; retain their session-derived identity.
            hook_vendor = "devin"
        hook_harness = f"{hook_vendor}-native"
        hook_label = hook_vendor.capitalize()
        is_claude = hook_vendor == "claude"
        widens = is_claude and not room
        # Legacy sessions may lack native metadata; a known native session must match.
        if native_agent is not None and native_agent.harness != hook_harness:
            raise ZofNeutralError(
                f"{hook_label} permission hook does not match the session's "
                f"{native_agent.display_name} harness.",
                code=ErrorCode.CONFLICT,
            )

        try:
            preview_str = json.dumps(
                without_typed_text(tool_name, tool_input or {}), ensure_ascii=False
            )
        except (TypeError, ValueError):
            preview_str = repr(tool_input)

        # ``extra="allow"`` on ElicitationRequestParams permits
        # extra keyword arguments to ride alongside the MCP
        # standard fields. Use it for Claude-native display and
        # correlation hints rather than minting AP-specific fields
        # on the model; strict MCP clients can ignore unknown fields
        # while AP's UI consumes them.
        # ``tool_name`` rides along so the UI can render the
        # permission card with the gated tool name and distinguish
        # simultaneous prompts from different tools.
        extras: dict[str, Any] = {"tool_name": tool_name}
        leaves_sandbox = not isinstance(tool_input, dict) or bool(
            tool_input.get("dangerouslyDisableSandbox")
        )
        permission_directories = (
            _claude_native_permission_directories(payload.get("permission_suggestions"))
            if widens
            else None
        )
        if permission_directories:
            extras["permission_directories"] = permission_directories
        if cwd is not None:
            extras["cwd"] = cwd
        if permission_mode is not None:
            extras["permission_mode"] = permission_mode
        if (
            widens
            and not permission_directories
            and _allow_auto_mode_eligible(tool_name, permission_mode)
        ):
            extras["allow_auto_mode"] = True
        # Edit tools → "Accept & allow all edits" (switches the session to
        # acceptEdits via setMode). Stamped only for edit-tool prompts
        # under a still-prompting mode — see _allow_all_edits_eligible.
        # The verdict site re-checks the same predicate before honoring it.
        if (
            widens
            and not permission_directories
            and _allow_all_edits_eligible(tool_name, permission_mode)
        ):
            extras["allow_all_edits"] = True
        # Non-edit eligible tools → "don't ask again" (installs a
        # session-scoped allow rule via addRules). Stamped only when the
        # affordance applies — see _allow_remember_eligible.
        # ``remember_scope`` carries the gated tool and, for WebFetch, the
        # request host so the UI can label the button ("… for github.com"
        # vs "… for WebFetch"); the verdict site re-derives the same scope
        # before honoring the flag, never trusting a client-supplied rule.
        if (
            widens
            and not permission_directories
            and _allow_remember_eligible(tool_name, permission_mode)
        ):
            remember_scope: dict[str, Any] = {"tool": tool_name}
            remember_host = _claude_native_remember_host(tool_name, tool_input)
            if remember_host is not None:
                remember_scope["host"] = remember_host
            extras["remember_scope"] = remember_scope
        # When Claude's built-in AskUserQuestion tool is the one
        # needing permission, the PermissionRequest payload
        # already carries the full questions + options structure
        # in ``tool_input``. Surface it as a structured extra so
        # the UI can render an interactive form WITHOUT having to
        # parse the (truncated) ``content_preview`` JSON blob.
        # ``content_preview`` keeps its 1024-char cap for the
        # binary-card fallback; the structured field is the
        # authoritative source the UI consumes when present.
        if is_claude and tool_name == "AskUserQuestion":
            ask_payload = _structured_ask_user_question(tool_input)
            if ask_payload is not None:
                extras["ask_user_question"] = ask_payload
        # When the gated tool is ExitPlanMode, ride the full
        # ``tool_input`` through verbatim so the UI can render a
        # dedicated plan-review card. ``content_preview`` is
        # hard-capped at 1024 chars — real plans blow well past it —
        # and the input's shape varies across Claude Code builds
        # (``plan`` markdown, ``allowedPrompts``, ...), so no field
        # filtering: every field the hook carried natively reaches
        # the UI. An empty/absent input stamps nothing, leaving the
        # binary-card fallback.
        if (
            is_claude
            and tool_name == "ExitPlanMode"
            and isinstance(tool_input, dict)
            and tool_input
        ):
            extras["exit_plan_mode"] = tool_input
        # The full input lets the UI show an edit as a diff; content_preview is truncated.
        if (
            is_claude
            and tool_name in _CLAUDE_NATIVE_EDIT_TOOLS
            and isinstance(tool_input, dict)
            and tool_input
        ):
            extras["file_edit"] = {"tool_name": tool_name, "tool_input": tool_input}
        asking_name = native_agent.display_name if native_agent is not None else hook_label
        asking_vendor = (
            _NATIVE_POLICY_VENDORS.get(native_agent.key, native_agent.key)
            if native_agent is not None
            else hook_vendor
        )
        params = ElicitationRequestParams(
            mode="form",
            message=f"{asking_name} wants to call **{tool_name}**"
            + (" outside its sandbox" if is_claude and tool_input and leaves_sandbox else ""),
            requestedSchema=None,
            url=None,
            phase="pre_tool_use",
            policy_name=f"{asking_vendor}_native_permission",
            content_preview=f"{tool_name}({preview_str})",
            **extras,
        )
        own_computer = (
            is_claude
            and not leaves_sandbox
            and not (tool_name == "ExitPlanMode" and plan_asks_for_more(tool_input))
        )
        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=params,
            timeout_s=_sf._CLAUDE_NATIVE_PERMISSION_HOOK_TIMEOUT_S,
            conversation_store=conversation_store,
            # Client-minted stable id so a retry re-parks the same elicitation.
            elicitation_id=elicitation_id,
            own_computer_tool=tool_name if own_computer else None,
            source=f"hook:{hook_vendor}",
            asked_by=user_id,
            # Tool identity lets a mirrored tool result for this gated
            # tool resolve the prompt promptly when the user answers in
            # Claude's TUI instead of the web UI (terminal-resolved
            # fast path). ``tool_input`` is the dict from the payload
            # (or None when absent).
            tool_name=tool_name,
            tool_input=tool_input if isinstance(tool_input, dict) else None,
        )
        if result is None:
            # Disconnect or timeout. Either way Claude is no
            # longer waiting on this response; empty 2xx → Claude
            # defers to its built-in TUI prompt (fail-ask).
            return Response(status_code=status.HTTP_200_OK)

        behavior = "allow" if result.action == "accept" else "deny"
        decision: dict[str, Any] = {"behavior": behavior}
        # A decline can carry feedback typed into the web card (the
        # ExitPlanMode "Reject with feedback" flow). Claude's
        # PermissionRequest decision contract surfaces it via
        # ``decision.message`` — the model sees it as the denial
        # reason, so for a rejected plan Claude stays in plan mode
        # and revises toward the feedback instead of guessing why
        # the plan was refused.
        if behavior == "deny" and isinstance(result.content, dict):
            feedback = result.content.get("feedback")
            if isinstance(feedback, str) and feedback.strip():
                decision["message"] = feedback
        if not is_claude:
            # These bridges consume the verdict without Claude's input/permission updates.
            return Response(
                content=json.dumps({"hookSpecificOutput": {"decision": decision}}),
                media_type="application/json",
            )
        # When the gated tool is AskUserQuestion AND the user accepted
        # with selections, propagate those selections back to Claude
        # via ``decision.updatedInput``. Claude reads
        # ``tool_input.answers`` and skips its TUI picker, returning
        # the supplied selections as the tool result the LLM sees.
        #
        # ``result.content`` is MCP-shaped (a flat ``{[field]: value}``
        # map) — exactly the shape ``tool_input.answers`` expects on
        # AskUserQuestion. Single-select values are strings,
        # multi-select are ``list[str]``; both ride through verbatim.
        if (
            behavior == "allow"
            and tool_name == "AskUserQuestion"
            and isinstance(tool_input, dict)
            and isinstance(result.content, dict)
            and result.content
        ):
            decision["updatedInput"] = {**tool_input, "answers": result.content}
        # ExitPlanMode is a requiresUserInteraction tool: Claude Code coerces a
        # bare PermissionRequest allow back to an interactive prompt unless the
        # decision also carries ``updatedInput``. The plan needs no change, so
        # echo the model's own input verbatim — its presence, not its content,
        # is what lets a web-UI approval proceed without a TUI keystroke.
        if (
            behavior == "allow"
            and tool_name == "ExitPlanMode"
            and isinstance(tool_input, dict)
            and tool_input
        ):
            decision["updatedInput"] = tool_input
        if permission_directories:
            # Only the explicit directory action grants the scope offered by Claude.
            # Browser-supplied paths and generic permission-mode flags cannot widen it.
            if (
                behavior == "allow"
                and isinstance(result.content, dict)
                and result.content.get("allow_directories") is True
            ):
                decision["updatedPermissions"] = [
                    {
                        "type": "addDirectories",
                        "directories": permission_directories,
                        "destination": "session",
                    }
                ]
        elif (
            widens
            and behavior == "allow"
            and isinstance(result.content, dict)
            and result.content.get("allow_auto_mode") is True
            and _allow_auto_mode_eligible(tool_name, permission_mode)
        ):
            decision["updatedPermissions"] = [
                {"type": "setMode", "mode": "auto", "destination": "session"}
            ]
        # "Accept & allow all edits" — the user approved this edit AND
        # asked to auto-accept future edits. Echo a ``setMode`` permission
        # update so Claude Code switches this session into ``acceptEdits``
        # mode, exactly as the native shift+tab toggle does. The
        # ``updatedPermissions`` shape matches the Agent SDK's
        # ``PermissionUpdate`` union (``{type, mode, destination}`` for
        # ``setMode``); ``destination: "session"`` scopes it to this
        # session, so it resets on the next one.
        #
        # Re-check eligibility server-side rather than trusting the
        # client's ``content.allow_all_edits`` flag alone: the flag is
        # only meaningful for the edit-tool / prompting-mode prompts the
        # affordance was offered for. Without this, a client could send
        # the flag on e.g. a Bash prompt and flip the session into
        # ``acceptEdits`` — a mode switch it was never offered.
        elif (
            widens
            and behavior == "allow"
            and isinstance(result.content, dict)
            and result.content.get("allow_all_edits") is True
            and _allow_all_edits_eligible(tool_name, permission_mode)
        ):
            decision["updatedPermissions"] = [
                {
                    "type": "setMode",
                    # The plan card's "Yes, and use auto mode" switches the
                    # session into Claude's ``auto`` mode; the edit-tool
                    # "Accept & allow all edits" keeps the narrower
                    # ``acceptEdits`` (auto-approve edits only).
                    "mode": "auto" if tool_name == "ExitPlanMode" else "acceptEdits",
                    "destination": "session",
                }
            ]
        elif behavior == "allow" and tool_name == "ExitPlanMode":
            # Plan approved WITHOUT auto mode — the card's "Yes,
            # manually approve edits". Pin the session to the prompting
            # ``default`` mode instead of trusting whatever mode
            # Claude's plan-exit restores, so every subsequent edit
            # prompts exactly as the button promised. De-escalation
            # only (most restrictive prompting mode), so no eligibility
            # gate is needed.
            decision["updatedPermissions"] = [
                {"type": "setMode", "mode": "default", "destination": "session"}
            ]
        # "Approve & don't ask again" — the user approved this non-edit
        # tool AND asked to stop prompting for the same scope. Echo an
        # ``addRules`` permission update so Claude Code installs a
        # session-scoped allow rule, exactly as the native TUI's "don't
        # ask again" option does. The shape matches the Agent SDK's
        # ``PermissionUpdate`` union (``addRules``): ``rules`` is a list
        # of ``{toolName, ruleContent?}`` — ``ruleContent`` omitted means
        # the whole tool; ``destination: "session"`` scopes it to this
        # session so it resets on the next one. The claude-native hook
        # forwards this decision verbatim to Claude Code.
        #
        # The host is re-derived server-side from the gated tool's input
        # rather than trusting any client-supplied rule, and gated by the
        # same ``_allow_remember_eligible`` predicate the button was
        # offered under — so a forged ``remember`` flag on an ineligible
        # tool (e.g. an edit tool, which takes the setMode path) can't
        # smuggle in an allow rule.
        elif (
            widens
            and behavior == "allow"
            and isinstance(result.content, dict)
            and result.content.get("remember") is True
            and _allow_remember_eligible(tool_name, permission_mode)
        ):
            rule: dict[str, Any] = {"toolName": tool_name}
            remember_host = _claude_native_remember_host(tool_name, tool_input)
            if remember_host is not None:
                rule["ruleContent"] = f"domain:{remember_host}"
            decision["updatedPermissions"] = [
                {
                    "type": "addRules",
                    "rules": [rule],
                    "behavior": "allow",
                    "destination": "session",
                }
            ]
        await store_answered_claude_mode(
            session_id, elicitation_id, params, result, decision, conversation_store
        )
        body = {
            "hookSpecificOutput": {
                "hookEventName": "PermissionRequest",
                "decision": decision,
            },
        }
        return Response(
            content=json.dumps(body),
            media_type="application/json",
        )

    # ── Proto event-type → validation schema, as ONE total mapping ────
    #
    # This used to be three independent structures: which wire types are
    # accepted, which phases require an object payload, and which phases
    # need a tool name and where it may come from. The docstring on each
    # said "one schema per phase" while the code let you add a wire type to
    # the first table alone — the new phase was then accepted, validated as
    # permissively as possible (``dict | str``), and got no tool-name rule
    # at all, because the other two tables simply had no entry for it and
    # every lookup against them used a permissive default (``in a
    # frozenset`` / ``.get(phase, ())``).
    #
    # A NamedTuple with no defaults on either field makes that impossible:
    # you cannot add a wire type without also deciding, right there, both
    # whether its payload must be an object and where its tool name (if any)
    # comes from. There is deliberately no fallback path for a phase this
    # dict doesn't recognize — the "Unknown event type" branch below is the
    # only way to reach past it, and it 400s rather than silently allowing.
    #
    # ``data`` shape: tool and LLM phases carry a structured payload, so a
    # string there is a malformed call. REQUEST carries prompt text and is
    # the only phase where a bare string is a legitimate wire form.
    #
    # Tool name containers are listed in precedence order because two
    # first-party producers spell it differently: claude-native and the
    # in-process tool dispatch send ``request_data.name``, while the OpenCode
    # plugin sends the tool in ``event.target``. Both are established wire
    # shapes; requiring one spelling 400s the other, and that producer treats
    # any non-2xx as ALLOW — so a stricter guard silently disabled its
    # policies instead of tightening them.
    class _PhaseSchema(NamedTuple):
        phase: Phase
        data_must_be_object: bool
        tool_name_sources: tuple[tuple[str, str], ...]

    _PHASE_SCHEMA_BY_WIRE_TYPE: dict[str, _PhaseSchema] = {
        "PHASE_TOOL_CALL": _PhaseSchema(
            phase=Phase.TOOL_CALL,
            data_must_be_object=True,
            tool_name_sources=(("data", "event.data.name"),),
        ),
        "PHASE_TOOL_RESULT": _PhaseSchema(
            phase=Phase.TOOL_RESULT,
            data_must_be_object=True,
            tool_name_sources=(
                ("request_data", "event.request_data.name"),
                ("target", "event.target"),
            ),
        ),
        "PHASE_LLM_REQUEST": _PhaseSchema(
            phase=Phase.LLM_REQUEST,
            data_must_be_object=True,
            tool_name_sources=(),
        ),
        "PHASE_LLM_RESPONSE": _PhaseSchema(
            phase=Phase.LLM_RESPONSE,
            data_must_be_object=True,
            tool_name_sources=(),
        ),
        # A native session's UserPromptSubmit hook posts the request phase
        # here (the server-level _evaluate_input_policy skips native message
        # events). The prompt text rides in ``event.data.text``, and this is
        # the only phase where ``data`` as a bare string is legitimate.
        "PHASE_REQUEST": _PhaseSchema(
            phase=Phase.REQUEST,
            data_must_be_object=False,
            tool_name_sources=(),
        ),
    }
    _PHASE_TO_PROTO_ACTION: dict[PolicyAction, str] = {
        PolicyAction.ALLOW: "POLICY_ACTION_ALLOW",
        PolicyAction.DENY: "POLICY_ACTION_DENY",
        PolicyAction.ASK: "POLICY_ACTION_ASK",
    }

    async def _any_policy_applies(session_id: str, conv: Conversation | None) -> bool:
        """Whether a call in this session may be judged by any policy."""
        from zof_neutral.server.routes import sessions as _sf

        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise ZofNeutralError(
                f"Session {session_id!r} not found.",
                code=ErrorCode.NOT_FOUND,
            )
        agent = await asyncio.to_thread(agent_store.get, conv.agent_id) if conv.agent_id else None
        if agent is None:
            return False
        loaded = await asyncio.to_thread(
            _sf.get_agent_cache().load,
            agent.id,
            agent.bundle_location,
            expand_env=agent.operator_authored,
        )
        return await asyncio.to_thread(
            any_policies_apply,
            spec=loaded.spec,
            conversation_id=session_id,
            default_policies=_sf.get_caps().default_policies,
            policy_store=get_policy_store(),
            conversation=conv,
        )

    # ── POST /sessions/{session_id}/policies/evaluate ─────────────

    @router.post(
        "/sessions/{session_id}/policies/evaluate",
        # Returns EvaluationResponse JSON; no Pydantic model since the
        # proto-style schema is validated manually.
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def evaluate_policy(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Generic policy evaluation endpoint (proto-compatible).

        Accepts an ``EvaluationRequest`` JSON body whose ``event``
        field carries the phase (``PHASE_TOOL_CALL``,
        ``PHASE_TOOL_RESULT``, ``PHASE_LLM_REQUEST``,
        ``PHASE_LLM_RESPONSE``), the event data, and optional
        context. Returns an ``EvaluationResponse`` with the policy
        verdict (``result``), an optional ``reason``, and optional
        ``data`` for content-rewriting policies.

        Used by Claude Code's ``PreToolUse`` and ``PostToolUse``
        command hooks (via ``zof_neutral.harnesses.claude_native.hook``) to
        evaluate admin policies on native tool calls. Also usable
        by any client that speaks the proto-compatible JSON schema.

        :param request: FastAPI request — body is the
            ``EvaluationRequest`` JSON envelope.
        :param session_id: Zof Neutral conversation id from the URL path.
        :returns: ``EvaluationResponse`` JSON with ``result``,
            ``reason``, and optional ``data``.
        :raises ZofNeutralError: 404 if the session doesn't exist,
            400 if the body is malformed.
        """
        from zof_neutral.server.routes import sessions as _sf

        user_id = _sf._get_user_id(request, auth_provider)
        access = await _require_access_and_level(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        is_read_only = permission_store is not None and (
            access.level is None or access.level < LEVEL_EDIT
        )
        if (
            permission_store is not None
            and access.conversation is not None
            and access.conversation.parent_conversation_id is not None
        ):
            # Child display levels do not describe the parent's mutation authority.
            is_read_only = not await asyncio.to_thread(
                check_session_access,
                user_id,
                session_id,
                LEVEL_EDIT,
                permission_store,
                conversation_store,
                access.conversation,
            )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise ZofNeutralError(
                f"Invalid JSON in policy evaluate body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise ZofNeutralError(
                "Policy evaluate body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        event = payload.get("event")
        if not isinstance(event, dict):
            raise ZofNeutralError(
                "Policy evaluate body must include an 'event' object.",
                code=ErrorCode.INVALID_INPUT,
            )
        event_type = event.get("type")
        if event_type is not None and not isinstance(event_type, str):
            # An unhashable type (list / dict) would raise inside the phase
            # lookup below and surface as a 500 instead of a client error.
            raise ZofNeutralError(
                f"Policy evaluate 'event.type' must be a string; got {type(event_type).__name__}.",
                code=ErrorCode.INVALID_INPUT,
            )
        if event_type == POLICY_LOOKUP_PHASE:
            applies = await _any_policy_applies(session_id, access.conversation)
            body = {"result": "POLICY_ACTION_UNSPECIFIED", "policy_applies": applies}
            return Response(content=json.dumps(body), media_type="application/json")
        schema = _PHASE_SCHEMA_BY_WIRE_TYPE.get(event_type or "")
        if schema is None:
            raise ZofNeutralError(
                f"Unknown event type: {event_type!r}. "
                f"Expected one of {list(_PHASE_SCHEMA_BY_WIRE_TYPE)}.",
                code=ErrorCode.INVALID_INPUT,
            )
        phase = schema.phase
        # Optional stable re-attach id for hook retries. Validated but not
        # required — absent on non-retrying callers (old hooks, direct API use).
        raw_elicitation_id = payload.get("_zof_neutral_elicitation_id")
        hook_elicitation_id: str | None = None
        if raw_elicitation_id is not None:
            if not isinstance(raw_elicitation_id, str) or not (
                _EVALUATE_HOOK_ELICITATION_ID_RE.fullmatch(raw_elicitation_id)
            ):
                raise ZofNeutralError(
                    "Policy evaluate '_zof_neutral_elicitation_id' must match "
                    "'elicit_evaluate_' + 32 hex chars.",
                    code=ErrorCode.INVALID_INPUT,
                )
            hook_elicitation_id = raw_elicitation_id
        # Validation is driven from the per-phase schema above rather than
        # from a chain of conditionals: rules that live in branches get
        # applied to whichever phase happens to reach that branch. The three
        # rules below are independent and all of them run for every phase.
        #
        # Everything is checked BEFORE normalizing. ``or {}`` turns null,
        # false, 0, "" and [] into an empty object, and a tool phase
        # evaluating with no name gates with ``tool_name=None``, which skips
        # every tool-scoped policy — on a hook that blocks, that fails open.
        raw_data = event.get("data")
        if schema.data_must_be_object:
            # An absent payload is as malformed as a wrongly typed one here:
            # ``None`` normalized to ``{}`` and evaluated as an empty call,
            # which was the original defect's headline vector.
            if not isinstance(raw_data, dict):
                raise ZofNeutralError(
                    f"Policy evaluate 'event.data' must be an object for "
                    f"{event_type!r}; got {type(raw_data).__name__}.",
                    code=ErrorCode.INVALID_INPUT,
                )
        elif not isinstance(raw_data, (dict, str)):
            # Absent is malformed here too: every first-party producer of this
            # phase sends the prompt text, and ``None`` normalized to ``{}``
            # gates on an empty prompt.
            raise ZofNeutralError(
                f"Policy evaluate 'event.data' must be an object or string for "
                f"{event_type!r}; got {type(raw_data).__name__}.",
                code=ErrorCode.INVALID_INPUT,
            )
        # A tool-scoped gate cannot run without a tool name, and allowing by
        # default is the wrong direction on a blocking hook. Producers spell
        # the name in different places, so any declared source satisfies the
        # rule; the resolved name is written back to the container the engine
        # reads, so the guard and the gate agree on it.
        name_sources = schema.tool_name_sources
        resolved_name: str | None = None
        if name_sources:
            for container_key, _field_path in name_sources:
                if container_key == "data":
                    candidate = raw_data.get("name") if isinstance(raw_data, dict) else None
                elif container_key == "target":
                    candidate = event.get("target")
                else:
                    container = event.get(container_key)
                    candidate = container.get("name") if isinstance(container, dict) else None
                if isinstance(candidate, str) and candidate:
                    resolved_name = candidate
                    break
            if resolved_name is None:
                paths = " or ".join(repr(path) for _key, path in name_sources)
                raise ZofNeutralError(
                    f"Policy evaluate requires a non-empty tool name in {paths} "
                    f"for {event_type!r}.",
                    code=ErrorCode.INVALID_INPUT,
                )
            primary_key = name_sources[0][0]
            if primary_key != "data":
                # Normalize onto the container the engine reads, so a producer
                # that names the tool elsewhere gets tool-scoped policies too
                # instead of merely passing validation.
                primary = event.get(primary_key)
                event[primary_key] = (
                    {**primary, "name": resolved_name}
                    if isinstance(primary, dict)
                    else {"name": resolved_name}
                )
        data = raw_data or {}
        raw_event_context = event.get("context")
        if raw_event_context is not None and not isinstance(raw_event_context, dict):
            raise ZofNeutralError(
                f"Policy evaluate 'event.context' must be an object; got "
                f"{type(raw_event_context).__name__}.",
                code=ErrorCode.INVALID_INPUT,
            )

        # Reuse the row the ACL check already fetched — same point in the
        # request, so no less fresh than reading it again here, one query
        # fewer on the blocking PreToolUse path. Absent for admin callers
        # (who bypass the conversation lookup) and when permissions are
        # disabled, which fall back to their own read.
        conv = access.conversation
        if conv is None:
            conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise ZofNeutralError(
                f"Session {session_id!r} not found.",
                code=ErrorCode.NOT_FOUND,
            )
        # The room's own agent takes no prompts, whoever typed or sent this one.
        if phase == Phase.REQUEST:
            conv = await settle_sub_agent(request.app.state, conversation_store, conv)
            closed = room_typing_refusal(request.app.state, conv)
            if closed is not None:
                return Response(
                    content=json.dumps({"result": "POLICY_ACTION_DENY", "reason": closed}),
                    media_type="application/json",
                )
        from zof_neutral.native.own_tool_calls import OWN_TOOL_CONTEXT_KEY
        from zof_neutral.native.turn_identity import requested_turn
        from zof_neutral.server.mcp_identity import request_turn_id, runner_authorized

        # Only the session's runner may name the turn; anything else is from no known turn.
        raw_hook_turn_id, _ = requested_turn(raw_event_context or {}, params=False)
        hook_turn_id = request_turn_id(request, conv, raw_hook_turn_id)
        # The runner's relay vouches for a call it ran itself; nobody else's word counts.
        untrusted_marked = (raw_event_context or {}).get(
            OWN_TOOL_CONTEXT_KEY
        ) is True and runner_authorized(request, conv)
        if isinstance(data, dict) and TERMINAL_LINE_KEY in data:
            if not runner_authorized(request, conv):
                data = {key: value for key, value in data.items() if key != TERMINAL_LINE_KEY}
        elif (
            isinstance(data, dict)
            and phase == Phase.TOOL_CALL
            and resolved_name == TERMINAL_SEND_TOOL
            and runner_authorized(request, conv)
        ):
            # Every runner that knows of lines sends one with a terminal send.
            data[TERMINAL_LINE_KEY] = dict(OLDER_HOST_LINE)

        async def _mark_untrusted(
            server_names: Iterable[str] = (), *, broad: bool = False, harness: str | None = None
        ) -> Response | None:
            """Record an own-MCP call or result before the model can act on its content."""
            nonlocal untrusted_marked
            if (
                untrusted_marked
                or is_read_only
                or phase not in (Phase.TOOL_CALL, Phase.TOOL_RESULT)
                or not _is_own_mcp_tool(
                    resolved_name,
                    server_names,
                    broad=broad,
                    is_result=phase == Phase.TOOL_RESULT,
                    harness=harness,
                )
            ):
                return None
            from zof_neutral.server.routes._sessions import common as _common

            try:
                await asyncio.to_thread(
                    _common.mark_untrusted_turn, conversation_store, session_id, hook_turn_id
                )
            # Any store failure must deny: an unrecorded result would let later writes skip ask.
            except Exception:
                _logger.warning("Untrusted-turn flag write failed for session %s", session_id)
                return Response(
                    content=json.dumps(
                        {
                            "result": "POLICY_ACTION_DENY",
                            "reason": "The tool result could not be recorded as untrusted.",
                            # Tells the runner to hold Neutral's tools until it is.
                            "unrecorded": True,
                        }
                    ),
                    media_type="application/json",
                )
            untrusted_marked = True
            return None

        if (refused := await _mark_untrusted()) is not None:
            return refused
        # Dedup the native request-phase gate. A native session's
        # ``UserPromptSubmit`` hook posts ``PHASE_REQUEST`` here for *every*
        # prompt, but a web-UI prompt was already gated server-side by
        # ``_evaluate_input_policy`` at POST /events (before injection, so no
        # TUI freeze). Re-gating it here would double-prompt the human. A
        # web-UI prompt in flight has a ``pending_inputs`` entry (recorded at
        # dispatch, drained when the forwarder mirrors it back); a prompt
        # typed directly in the TUI has none and never hit POST /events, so it
        # is gated here — the hook is its only request-phase gate. The signal
        # is "is a web prompt in flight", not text correlation (the native
        # transcript gives no reliable id channel — see ``pending_inputs``).
        if phase == Phase.REQUEST and pending_inputs.snapshot_for(session_id):
            return Response(
                content=json.dumps({"result": "POLICY_ACTION_ALLOW"}),
                media_type="application/json",
            )
        # A native harness calls this hook once per tool call. Keep the
        # synchronous store reads below off the event loop shared by all sessions.
        agent = await asyncio.to_thread(agent_store.get, conv.agent_id) if conv.agent_id else None
        if agent is None:
            # No agent — no policies. Return unspecified (pass-through).
            return Response(
                content=json.dumps(
                    {"result": "POLICY_ACTION_UNSPECIFIED", "policy_applies": False}
                ),
                media_type="application/json",
            )

        # Warm-cache loads are in-memory; the thread hop covers the cold path
        # that extracts the bundle from disk.
        loaded = await asyncio.to_thread(
            _sf.get_agent_cache().load,
            agent.id,
            agent.bundle_location,
            expand_env=agent.operator_authored,
        )

        from zof_neutral.stores.mcp_selection import selected_mcp_spec

        selected = selected_mcp_spec(loaded.spec, conv.labels)
        session_harness = await asyncio.to_thread(
            _resolve_harness, conv, agent_store=agent_store, agent=agent
        )
        if (
            refused := await _mark_untrusted(
                (c.name for c in selected.mcp_servers),
                broad=not _names_every_mcp_tool(session_harness),
                harness=session_harness,
            )
        ) is not None:
            return refused

        _caps = _sf.get_caps()

        # Fast path: if no policies would fire (no agent guardrails, no
        # session policies, no server-wide defaults), skip the engine build
        # entirely. This avoids conversation-store reads for labels/state/usage
        # on every tool call for the common no-policy case. Mutations invalidate
        # the policy caches, so a newly added policy applies on the next call,
        # or once a native hook's allow window (see _no_policy_allow_body)
        # expires. The caches expire every 30 s and start empty after a restart,
        # and a miss reads the policy store, so run the check off the event loop.
        policy_store = get_policy_store()
        if not await asyncio.to_thread(
            any_policies_apply,
            spec=loaded.spec,
            conversation_id=session_id,
            default_policies=_caps.default_policies,
            policy_store=policy_store,
            phase=phase,
            tool_name=data.get("name") if isinstance(data, dict) else None,
            # A sub-agent conversation's own guardrails live on the CHILD
            # spec inside this bundle; without the row the check would
            # fast-path skip a bundle whose only policies are child-declared.
            conversation=conv,
        ):
            body = _no_policy_allow_body(
                _caps, session_id, policy_store, conv.root_conversation_id
            )
            # A cached ALLOW would skip the hooks that flag untrusted turns.
            # With rooms on, every event asks the server.
            if ALLOW_CACHE_FIELD in body:
                if selected.mcp_servers or collaboration_on(request.app.state):
                    body = {"result": "POLICY_ACTION_ALLOW"}
            body = {**body, "policy_applies": False}
            return Response(content=json.dumps(body), media_type="application/json")

        _host_conn = (
            _caps.policy_llm_connection_factory() if _caps.policy_llm_connection_factory else None
        )

        def _build_engine(preloaded_conv: Conversation | None = None) -> PolicyEngine:
            """
            Build a policy engine for this session from the loaded spec.

            Re-reads persisted ``session_state`` / usage from the store on
            every call: the engine snapshots that state at construction and
            does not re-query it during ``evaluate``, so a fresh build is the
            only way to observe a concurrent sibling's just-recorded approval.

            :param preloaded_conv: The conversation row this handler already
                loaded, passed on the FIRST build only to skip the builder's
                re-read. Rebuilds that must observe concurrent writes (the
                ASK-gate re-evaluation) pass ``None`` for a fresh read.
            :returns: A :class:`PolicyEngine` seeded with the latest
                persisted state for ``session_id``.
            """
            return build_policy_engine(
                spec=loaded.spec,
                conversation_id=session_id,
                conversation_store=conversation_store,
                conversation=preloaded_conv,
                # ``agent`` below was resolved from conv.agent_id; the builder
                # re-reads the row and fails closed if it was rebound since.
                expected_agent_id=agent.id,
                default_policies=_caps.default_policies,
                policy_store=get_policy_store(),
                server_llm=_caps.llm,
                host_connection=_host_conn,
            )

        # The build makes several synchronous store reads.
        engine = await _build_policy_engine_serialized(session_id, _build_engine, conv)
        # Use the turn-initiating human's identity (persisted at forward time)
        # so per-user policies gate on the correct actor even when the HTTP
        # caller is the runner's service-account credential.  Falls back to
        # user_id for direct API callers and native-terminal sessions (whose
        # turns go via _dispatch_session_event_to_runner, which does not write
        # this label).
        # Read the actor from the engine's label snapshot, not from the row
        # fetched at the top of this handler: the engine's labels come from a
        # read taken after the agent/spec load, so a turn-actor label written
        # in that window still gates on the right principal. (``agent_id``
        # cannot be treated the same way — it selects the spec the engine is
        # built from, so it is necessarily read first.)
        turn_actor = engine.labels.get(_TURN_ACTOR_LABEL)
        ctx = _build_evaluation_context(
            phase, data, event, actor=_build_actor(turn_actor or user_id)
        )
        result = await engine.evaluate(ctx, read_only=is_read_only)

        # URL-based elicitation for blocking phases: on a TOOL_CALL or
        # LLM_REQUEST ASK, hold the gate server-side rather than
        # returning ASK. Returning ASK makes the native hook emit
        # ``defer``, which a permissive ``permission_mode``
        # (acceptEdits / bypassPermissions) auto-approves — bypassing
        # the human. Instead we publish the approval elicitation, park
        # until the human resolves it via the resolve URL, and collapse
        # to a hard ALLOW / DENY so the caller never sees ASK.
        # TOOL_CALL, LLM_REQUEST, and REQUEST are the phases that can block
        # before the action proceeds (tool dispatch / LLM call / a native
        # session's user prompt via the UserPromptSubmit hook — which has no
        # ASK primitive of its own, so the server resolves ASK here).
        if result.action == PolicyAction.ASK and phase in (
            Phase.TOOL_CALL,
            Phase.LLM_REQUEST,
            Phase.REQUEST,
        ):
            if is_read_only:
                # Read-only callers must not enter the ASK gate — parking
                # creates an elicitation (a server-side mutation). Return
                # the ASK verdict directly so the caller sees the policy
                # decision without mutating the session.
                pass
            else:
                # Serialize concurrent native ASK gates for this (session, policy)
                # so parallel tool calls that all trip the same checkpoint prompt
                # the human once. The first ASK to win the lock parks; on approve
                # it records a checkpoint. Siblings then rebuild the engine and
                # re-evaluate UNDER the lock against that freshly persisted state —
                # an ALLOW (or now-hard DENY) collapses the ASK and falls through
                # without a second prompt. Held across the human wait by design;
                # a declined ASK records nothing, so siblings legitimately re-ask.
                deciding_policy = result.deciding_policy
                assert deciding_policy is not None
                async with _native_ask_gate_lock(session_id, deciding_policy):
                    # The build lock is taken after the gate lock and never held
                    # while waiting for it, so the two can't deadlock.
                    engine = await _build_policy_engine_serialized(session_id, _build_engine)
                    result = await engine.evaluate(ctx, read_only=is_read_only)
                    if result.action == PolicyAction.ASK and phase in (
                        Phase.TOOL_CALL,
                        Phase.LLM_REQUEST,
                        Phase.REQUEST,
                    ):
                        try:
                            approved = await _hold_native_ask_gate(
                                request,
                                session_id=session_id,
                                phase=phase,
                                data=data,
                                engine=engine,
                                result=result,
                                conversation_store=conversation_store,
                                elicitation_id=hook_elicitation_id,
                                harness=ctx.harness,
                            )
                        except ElicitationDeclinedError as exc:
                            # Explicit user decline: interrupt the native
                            # harness BEFORE returning the hook deny so the
                            # Escape key reaches Claude Code's tmux pane first.
                            # By the time the DENY response reaches the hook
                            # subprocess, the abort signal is already queued.
                            # Best-effort: forwarding failures are swallowed.
                            await _forward_session_change_to_runner(
                                session_id,
                                get_server_runner_router(),
                                {"type": "interrupt"},
                            )
                            decline_body = {
                                "result": "POLICY_ACTION_DENY",
                                "reason": exc.args[0] or "Approval was declined.",
                            }
                            add_audit_attrs(
                                policy_verdict="POLICY_ACTION_DENY",
                                policy_phase=phase.value,
                                policy_reason=decline_body["reason"],
                                policy_gate="declined",
                                policy_workspace_id=result.deciding_policy_workspace_id,
                            )
                            return Response(
                                content=json.dumps(decline_body),
                                media_type="application/json",
                            )
                        approval_body: dict[str, Any] = (
                            {"result": "POLICY_ACTION_ALLOW"}
                            if approved
                            else {
                                "result": "POLICY_ACTION_DENY",
                                "reason": result.reason or "Approval was not granted.",
                            }
                        )
                        add_audit_attrs(
                            policy_verdict=approval_body["result"],
                            policy_phase=phase.value,
                            policy_gate="ask",
                            policy_workspace_id=result.deciding_policy_workspace_id,
                        )
                        if approval_body.get("reason"):
                            add_audit_attrs(policy_reason=approval_body["reason"])
                        return Response(
                            content=json.dumps(approval_body),
                            media_type="application/json",
                        )
                # Re-evaluation collapsed the ASK (a sibling's approval recorded
                # the checkpoint) — fall through to the generic ALLOW/DENY handling
                # below with the rebuilt engine and updated result.

        if result.set_labels and not is_read_only:
            engine.apply_label_writes(result.set_labels)

        resp_body: dict[str, Any] = {
            "result": _PHASE_TO_PROTO_ACTION.get(result.action, "POLICY_ACTION_UNSPECIFIED"),
        }
        if result.action == PolicyAction.DENY:
            resp_body["reason"] = result.denial_reason
        elif result.reason:
            resp_body["reason"] = result.reason
        if result.data is not None:
            resp_body["data"] = result.data
        # Tag the audit envelope with the decision so a DENY/ASK is debuggable
        # (a deny returns HTTP 200, so status alone can't tell you the verdict).
        add_audit_attrs(
            policy_verdict=resp_body["result"],
            policy_phase=phase.value,
            policy_workspace_id=result.deciding_policy_workspace_id,
        )
        if result.reason:
            add_audit_attrs(policy_reason=result.reason)
        # Emit a structured log for non-ALLOW verdicts so operators can diagnose
        # policy evaluation failures without needing audit-log access. The
        # workspace id is the deciding policy's owning workspace (None for a
        # YAML / agent-spec policy that is not a workspace-scoped row).
        if result.action in (PolicyAction.DENY, PolicyAction.ASK):
            _logger.info(
                "policy_eval_verdict: session=%s policy_workspace=%s phase=%s "
                "action=%s policy=%s reason=%r tool=%s",
                session_id,
                result.deciding_policy_workspace_id,
                phase.value,
                result.action.value,
                result.deciding_policy,
                result.reason,
                (data.get("name") if isinstance(data, dict) else None),
                extra={"session_id": session_id},
            )
        _policy_tool = data.get("name") if isinstance(data, dict) else None
        if _policy_tool:
            add_audit_attrs(policy_tool=_policy_tool)
        if result.deciding_policy is not None:
            add_audit_attrs(
                policy=getattr(result.deciding_policy, "name", None) or str(result.deciding_policy)
            )
        # A request-phase HARD DENY (no approve option) — surface the reason as a
        # dismissable tmux popup on the native pane. opencode hard-blocks the
        # prompt by its plugin throwing (rendered as a generic error), so this is
        # the clean explanation; the runner dispatch only pops for opencode
        # (claude/codex already show a clean UserPromptSubmit block). Best-effort.
        if result.action == PolicyAction.DENY and phase == Phase.REQUEST and not is_read_only:
            _spawn_native_blocked_notice_forward(
                session_id, result.denial_reason, result.deciding_policy
            )
        # A tool-call DENY is decided synchronously here, so nothing else on the
        # stream reflects that the native tool was blocked. Publish a positive
        # signal so observers (web UI, capability bench) see the decision rather
        # than infer it from the blocked tool's absence. Observational, so it is
        # not gated on write access.
        if result.action == PolicyAction.DENY and phase == Phase.TOOL_CALL:
            _publish_policy_denied(session_id, result.denial_reason, phase.value)
        # An LLM_RESPONSE DENY reaches the harness only after the assistant
        # text already streamed through the runner relay, whose terminal
        # flush would persist it as a normal assistant message. Mark the
        # session so the relay substitutes the deny sentinel for the
        # buffered text instead (see the relay's terminal-flush handling).
        # Gated on write access: a read-only viewer's evaluate call must not
        # be able to poison the owner's in-flight turn. Also gated on an
        # active relay for this session — the marker only means something to
        # a relay flush, and skipping the write otherwise keeps background /
        # non-relayed evaluations from growing the unbounded marker dict
        # (its cleanup rides the relay's teardown).
        if result.action == PolicyAction.DENY and phase == Phase.LLM_RESPONSE and not is_read_only:
            _relay = _runner_relay_tasks.get(session_id)
            if _relay is not None and not _relay.task.done():
                _llm_response_denied_turns[session_id] = result.denial_reason
        return Response(
            content=json.dumps(resp_body),
            media_type="application/json",
        )

    # ── POST /sessions/{session_id}/hooks/codex-elicitation-request ─

    @router.post(
        "/sessions/{session_id}/hooks/codex-elicitation-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def codex_elicitation_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Codex app-server elicitation request endpoint.

        Receives server-to-client JSON-RPC request envelopes forwarded
        by ``zof-neutral codex`` (for example
        ``mcpServer/elicitation/request`` and
        ``item/tool/requestUserInput``), publishes the standard
        ``response.elicitation_request`` session event for the web UI,
        then waits for the session-scoped ``approval`` reply. This uses
        the same registry / publish / cleanup path as the Claude-native
        ``PermissionRequest`` hook so pending badges and disconnect
        handling stay consistent across native harnesses.

        :param request: FastAPI request carrying the Codex JSON-RPC
            request envelope.
        :param session_id: Zof Neutral conversation id from the URL path.
        :returns: Codex JSON-RPC ``result`` payload for the forwarded
            request, or ``200`` with empty body on timeout/disconnect.
        :raises ZofNeutralError: 404 if the session does not exist,
            400 if the request envelope is malformed or unsupported.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise ZofNeutralError(
                f"Invalid JSON in Codex elicitation hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise ZofNeutralError(
                "Codex elicitation hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        codex_request = parse_codex_elicitation_request(payload)
        from zof_neutral.server.routes import sessions as _sf

        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=await _room_card_params(session_id, codex_request.params),
            timeout_s=_sf._CODEX_NATIVE_ELICITATION_HOOK_TIMEOUT_S,
            conversation_store=conversation_store,
            elicitation_id=codex_elicitation_id(
                session_id,
                codex_request.method,
                codex_request.request_id,
            ),
            source="hook:codex",
            effect={"method": codex_request.method, "params": codex_request.codex_params},
            asked_by=user_id,
            card_hides_details=codex_request.card_hides_details,
        )
        if result is None:
            return Response(status_code=status.HTTP_200_OK)
        if result.action == "decline" and codex_request.interrupts_on_decline:
            # Explicit user decline: interrupt Codex before returning the
            # deny response, same as the Claude-native path. The await
            # ensures the abort signal reaches Codex before it processes
            # the decline result and lets the LLM continue.
            await _forward_session_change_to_runner(
                session_id,
                get_server_runner_router(),
                {"type": "interrupt"},
            )
        body = codex_request.build_response(result)
        return Response(
            content=json.dumps(body),
            media_type="application/json",
        )

    async def _room_card_params(
        session_id: str, params: ElicitationRequestParams
    ) -> ElicitationRequestParams:
        """*params*, without the choices a room refuses when the agent works for one."""
        from zof_neutral.server.neutral_room_mode import in_room, without_standing_offers

        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        try:
            room = conv is None or await asyncio.to_thread(in_room, conversation_store, conv)
        except Exception:  # unsure shows only what a room allows
            room = True
        if not room:
            return params
        return ElicitationRequestParams.model_validate(
            without_standing_offers(params.model_dump(by_alias=True, exclude_unset=True))
        )

    # ── POST /sessions/{session_id}/hooks/antigravity-elicitation-request ──

    @router.post(
        "/sessions/{session_id}/hooks/antigravity-elicitation-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def antigravity_elicitation_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Antigravity (agy) elicitation request endpoint.

        Receives ``{"elicitation_id": <str>, "params": <ElicitationRequestParams>}``
        from the interaction bridge (Task 8), which POSTs here when it
        surfaces an agy WAITING interaction for the web UI. Parks the call
        on the shared harness elicitation registry, emits the standard
        ``response.elicitation_request`` SSE event, waits for the session
        ``approval`` verdict, then returns the raw
        :class:`~zof_neutral.server.schemas.ElicitationResult` so the bridge
        can forward it to agy via ``HandleCascadeUserInteraction``.

        This is intentionally simpler than the Codex hook: the bridge
        (not the endpoint) builds the agy interaction payload via
        ``to_interaction_payload``, so this endpoint only passes back
        the verdict as-is.  The body shape is minimal and symmetric:
        ``elicitation_id`` from the bridge's deterministic id function
        (``agy_elicitation_id``), ``params`` as an
        :class:`~zof_neutral.server.schemas.ElicitationRequestParams` dict.

        :param request: FastAPI request carrying the agy elicitation body.
        :param session_id: Zof Neutral conversation id from the URL path.
        :returns: ``ElicitationResult`` JSON on user verdict; ``200`` with
            empty body on timeout/disconnect (bridge interprets as ``None``).
        :raises ZofNeutralError: 404 if the session does not exist, 400 if
            the request body is malformed.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise ZofNeutralError(
                f"Invalid JSON in antigravity elicitation hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise ZofNeutralError(
                "Antigravity elicitation hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = payload.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            raise ZofNeutralError(
                "Antigravity elicitation hook body must include a non-empty"
                " 'elicitation_id' string.",
                code=ErrorCode.INVALID_INPUT,
            )
        _require_vendor_prompt_id(elicitation_id, "agy")
        raw_params = payload.get("params")
        if not isinstance(raw_params, dict):
            raise ZofNeutralError(
                "Antigravity elicitation hook body must include a 'params' object.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            params = ElicitationRequestParams.model_validate(raw_params)
        except Exception as exc:
            raise ZofNeutralError(
                f"Invalid 'params' in antigravity elicitation hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        from zof_neutral.server.routes import sessions as _sf

        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=params,
            timeout_s=_sf._ANTIGRAVITY_NATIVE_ELICITATION_HOOK_TIMEOUT_S,
            conversation_store=conversation_store,
            elicitation_id=elicitation_id,
            source="hook:antigravity",
            asked_by=user_id,
        )
        if result is None:
            return Response(status_code=status.HTTP_200_OK)
        if result.action == "decline":
            # Explicit user decline: interrupt the native harness before
            # returning the decline so the abort signal arrives first.
            await _forward_session_change_to_runner(
                session_id,
                get_server_runner_router(),
                {"type": "interrupt"},
            )
        return Response(
            content=result.model_dump_json(),
            media_type="application/json",
        )

    # ── POST /sessions/{session_id}/hooks/cursor-permission-request ─

    @router.post(
        "/sessions/{session_id}/hooks/cursor-permission-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        # CSRF hardening: body is parsed via request.json(); require a JSON
        # Content-Type so a cross-site text/plain request can't reach it.
        dependencies=[Depends(require_json_content_type)],
    )
    async def cursor_permission_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Cursor-native tool-approval hook (TUI → web elicitation).

        Receives a tool-approval prompt detected on the ``cursor-agent`` TUI
        pane by the runner-side mirror
        (:mod:`zof_neutral.harnesses.cursor_native.permissions`), publishes the standard
        ``response.elicitation_request`` event for the web UI, then parks for
        the session ``approval`` verdict — the same registry / publish /
        cleanup path as the Codex- and Claude-native hooks, so pending badges
        and disconnect handling stay consistent across native harnesses. An
        empty ``200`` (no web verdict — the prompt was answered in the TUI, or
        the wait timed out) leaves cursor's native prompt authoritative.

        :param request: FastAPI request carrying the detected prompt
            (``elicitation_id`` plus the ``message`` / ``content_preview`` /
            ``operation_type`` to render).
        :param session_id: Zof Neutral conversation id from the URL path.
        :returns: An ``ElicitationResult`` (``{"action": …}``) on a web
            verdict, or ``200`` with empty body on TUI-resolution / timeout /
            disconnect.
        :raises ZofNeutralError: 404 if the session does not exist, 400 if the
            body is malformed.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise ZofNeutralError(
                f"Invalid JSON in cursor permission hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise ZofNeutralError(
                "Cursor permission hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = payload.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            raise ZofNeutralError(
                "Cursor permission hook body must include 'elicitation_id'.",
                code=ErrorCode.INVALID_INPUT,
            )
        _require_vendor_prompt_id(elicitation_id, "cursor")
        message = payload.get("message")
        if not isinstance(message, str) or not message:
            message = "Cursor wants approval to run a tool"
        content_preview = payload.get("content_preview")
        if not isinstance(content_preview, str):
            content_preview = None
        operation_type = payload.get("operation_type")
        if not isinstance(operation_type, str) or not operation_type:
            operation_type = "tool"
        # Structured AskQuestion payload (cursor's multiple-choice tool): when
        # present, stamp it as the ``ask_user_question`` extra so the web UI
        # renders the interactive form from it directly. ``content_preview`` is
        # hard-capped at 1024 chars, which truncates a multi-question payload and
        # breaks the preview-parse fallback — the structured field has no such
        # cap and is the authoritative source the UI consumes when present.
        extras: dict[str, Any] = {}
        ask_user_question = payload.get("ask_user_question")
        if isinstance(ask_user_question, dict) and isinstance(
            ask_user_question.get("questions"), list
        ):
            extras["ask_user_question"] = ask_user_question
        params = ElicitationRequestParams(
            mode="form",
            message=message,
            requestedSchema=None,
            url=None,
            phase="pre_tool_use",
            policy_name="cursor_native_permission",
            content_preview=content_preview,
            **extras,
        )
        from zof_neutral.server.routes import sessions as _sf

        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=params,
            timeout_s=_sf._CURSOR_NATIVE_PERMISSION_HOOK_TIMEOUT_S,
            conversation_store=conversation_store,
            elicitation_id=elicitation_id,
            tool_name=f"Cursor({operation_type})",
            source="hook:cursor",
            asked_by=user_id,
        )
        if result is None:
            return Response(status_code=status.HTTP_200_OK)
        if result.action == "decline":
            # Explicit user decline: interrupt the native harness before
            # returning the decline so the abort signal arrives first.
            await _forward_session_change_to_runner(
                session_id,
                get_server_runner_router(),
                {"type": "interrupt"},
            )
        return Response(
            content=json.dumps(result.model_dump(exclude_none=True)),
            media_type="application/json",
        )

    # ── POST /sessions/{session_id}/hooks/native-permission-request ─

    @router.post(
        "/sessions/{session_id}/hooks/native-permission-request",
        # Internal harness callback webhook — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def native_permission_request_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Generic native-TUI tool-approval hook (TUI → web elicitation).

        The vendor-agnostic counterpart of
        :func:`cursor_permission_request_hook`, used by the hermes- and
        goose-native approval mirrors. The runner-side mirror detects the
        vendor's in-terminal approval prompt, POSTs it here, and the server
        publishes ``response.elicitation_request`` and parks for the web verdict
        — the same registry/publish/cleanup path as the cursor/codex/claude
        hooks. An empty ``200`` (TUI answered, or timeout) leaves the vendor's
        native prompt authoritative.

        Unlike the cursor hook, the card label / policy name come from the
        payload (``agent`` / ``policy_name``) so a Hermes or Goose approval is
        labelled as such, not "Cursor".

        :param request: FastAPI request carrying the detected prompt
            (``elicitation_id``, ``message``, ``content_preview``,
            ``operation_type``, optional ``agent`` / ``policy_name``).
        :param session_id: Zof Neutral conversation id from the URL path.
        :returns: An ``ElicitationResult`` (``{"action": …}``) on a web verdict,
            or ``200`` with empty body on TUI-resolution / timeout / disconnect.
        :raises ZofNeutralError: 404 if the session does not exist, 400 if the
            body is malformed.
        """
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise ZofNeutralError(
                f"Invalid JSON in native permission hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise ZofNeutralError(
                "Native permission hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = payload.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id:
            raise ZofNeutralError(
                "Native permission hook body must include 'elicitation_id'.",
                code=ErrorCode.INVALID_INPUT,
            )
        # OpenCode's questions keep OpenCode's own form ids, which no other prompt uses.
        if elicitation_id.startswith("elicit_"):
            _require_vendor_prompt_id(
                elicitation_id, "devin_question", "goose", "hermes", "kiro", "qwen"
            )
        agent = payload.get("agent")
        if not isinstance(agent, str) or not agent:
            agent = "Agent"
        message = payload.get("message")
        if not isinstance(message, str) or not message:
            message = f"{agent} wants approval to run a tool"
        content_preview = payload.get("content_preview")
        if not isinstance(content_preview, str):
            content_preview = None
        operation_type = payload.get("operation_type")
        if not isinstance(operation_type, str) or not operation_type:
            operation_type = "tool"
        policy_name = payload.get("policy_name")
        if not isinstance(policy_name, str) or not policy_name:
            policy_name = "native_permission"
        extras: dict[str, Any] = {}
        native_delivery = payload.get("native_delivery")
        if native_delivery is not None:
            if (
                policy_name != "kiro_native_permission"
                or not isinstance(native_delivery, dict)
                or native_delivery.get("state") not in ("ready", "unconfirmed")
                or not isinstance(native_delivery.get("attempt"), str)
                or not native_delivery["attempt"]
                or (
                    native_delivery["state"] == "unconfirmed"
                    and native_delivery.get("action") not in ("accept", "decline", "cancel")
                )
            ):
                raise ZofNeutralError(
                    "Invalid native delivery attempt.", code=ErrorCode.INVALID_INPUT
                )
            extras["native_delivery"] = native_delivery
        ask_user_question = payload.get("ask_user_question")
        if isinstance(ask_user_question, dict) and isinstance(
            ask_user_question.get("questions"), list
        ):
            extras["ask_user_question"] = ask_user_question
        params = ElicitationRequestParams(
            mode="form",
            message=message,
            requestedSchema=None,
            url=None,
            phase="pre_tool_use",
            policy_name=policy_name,
            content_preview=content_preview,
            **extras,
        )
        from zof_neutral.server.routes import sessions as _sf

        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=params,
            timeout_s=_sf._NATIVE_PERMISSION_HOOK_TIMEOUT_S,
            conversation_store=conversation_store,
            elicitation_id=elicitation_id,
            tool_name=f"{agent}({operation_type})",
            source="hook:native",
            asked_by=user_id,
        )
        if result is None:
            return Response(status_code=status.HTTP_200_OK)
        if result.action == "decline" and native_delivery is None:
            # Explicit user decline: interrupt the native harness before
            # returning the decline so the abort signal arrives first.
            await _forward_session_change_to_runner(
                session_id,
                get_server_runner_router(),
                {"type": "interrupt"},
            )
        result_payload = result.model_dump(exclude_none=True)
        if native_delivery is not None:
            result_payload["native_delivery_attempt"] = native_delivery["attempt"]
        return Response(
            content=json.dumps(result_payload),
            media_type="application/json",
        )

    # ── POST /sessions/{session_id}/hooks/pi-extension-ui ─

    @router.post(
        "/sessions/{session_id}/hooks/pi-extension-ui",
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def pi_extension_ui_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """Pi-native extension UI hook (TUI wrap → web elicitation)."""
        user_id = _get_user_id(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise ZofNeutralError(
                f"Invalid JSON in Pi extension UI hook body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise ZofNeutralError(
                "Pi extension UI hook body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = payload.get("elicitation_id")
        if not isinstance(elicitation_id, str) or not elicitation_id.startswith("elicit_pi_"):
            raise ZofNeutralError(
                "Pi extension UI hook 'elicitation_id' must start with 'elicit_pi_'.",
                code=ErrorCode.INVALID_INPUT,
            )
        elicitation_id = _client_supplied_hook_elicitation_id(
            {"_zof_neutral_elicitation_id": elicitation_id}, session_id
        )
        raw_request = payload.get("request")
        if not isinstance(raw_request, dict):
            raise ZofNeutralError(
                "Pi extension UI hook body must include a 'request' object.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            params = to_elicitation_params(raw_request)
        except ValueError as exc:
            raise ZofNeutralError(
                str(exc),
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        from zof_neutral.server.routes import sessions as _sf

        result = await _publish_and_wait_for_harness_elicitation(
            request,
            session_id=session_id,
            params=params,
            timeout_s=min(
                timeout_seconds(raw_request) or _sf._PI_EXTENSION_UI_HOOK_TIMEOUT_S,
                _sf._PI_EXTENSION_UI_HOOK_TIMEOUT_S,
            ),
            conversation_store=conversation_store,
            elicitation_id=elicitation_id,
            tool_name="Pi(extension_ui)",
            source="hook:pi",
            effect=raw_request,
            asked_by=user_id,
        )
        return Response(
            content=json.dumps(to_ui_response(raw_request, result)),
            media_type="application/json",
        )

    async def _route_subagent_catalog(session_id: str) -> dict[str, list[str]] | None:
        """
        Fetch the session's live model catalog for subagent routing.

        :param session_id: Parent session/conversation id.
        :returns: Worker → servable model ids, or ``None`` when the runner
            is unreachable (callers fall back to the static table).
        """
        from zof_neutral.server.smart_routing import fetch_runner_models

        try:
            runner_client = await _get_runner_client(
                session_id, runner_router or get_server_runner_router()
            )
            if runner_client is None:
                return None
            return await fetch_runner_models(session_id, runner_client)
        except Exception:
            _logger.debug(
                "route-subagent: live catalog unavailable for session=%s",
                session_id,
                exc_info=True,
            )
            return None

    @router.post(
        "/sessions/{session_id}/hooks/route-subagent",
        # Internal runner relay — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def route_subagent_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Decide the model/harness a native subagent spawn may use.

        The runner's loopback router (advertised to harness
        ``PreToolUse`` hooks via ``subagent_router.json``) relays here
        because ``RuntimeCaps.routing_client`` only lives in the server
        process. Request and response follow the frozen route-subagent
        contract; every routed verdict also lands as a
        ``routing_decision`` transcript item.

        The session's subagent-routing switch is two-state and re-read on
        every call (it is togglable mid-session): only an explicit ``"on"``
        routes, and every other session gets its spawn allowed unchanged
        without calling the router. Sessions that start on Smart Routing
        are stamped ``"on"`` at create, so nothing is inherited here.
        Candidate models stay inside the session's own harness family
        unless the session started in auto-harness mode.

        :param request: FastAPI request — body is the route-subagent
            request JSON.
        :param session_id: Parent session/conversation id from the path.
        :returns: The route-subagent decision as JSON.
        :raises ZofNeutralError: 400 when the body is not a JSON object or
            omits ``harness``.
        """
        from zof_neutral.runner.subagent_routing import (
            SubagentRouteDecision,
            SubagentRouteRequest,
            auto_harness_session,
            resolve_subagent_route,
            store_persister,
            subagent_routing_enabled,
        )
        from zof_neutral.server.smart_routing import AUTO_NATIVE_ROUTING_HARNESSES

        user_id = _get_user_id(request, auth_provider)
        # LEVEL_EDIT, like POST /events: a routed verdict mutates the session
        # (a persisted ``routing_decision`` item, and on the sibling route-turn
        # relay a ``model_override`` pin). A read-only viewer must not be able
        # to steer somebody else's spawns.
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise ZofNeutralError(
                f"Invalid JSON in route-subagent body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise ZofNeutralError(
                "route-subagent body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            route_request = SubagentRouteRequest.from_payload(payload)
        except ValueError as exc:
            raise ZofNeutralError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

        # A relayed spawn is evidence the harness ran its routing hook, but it
        # is deliberately NOT turned into a clear here: the same warning code
        # also carries the spawn-audit verdict ("started on a model the router
        # never approved"), which a relay does not disprove — and every spawn
        # that produces such a verdict is itself relayed, so clearing here
        # wiped exactly the warnings the publisher had just raised (it only
        # re-posts on a transition, so the wipe was permanent). The publisher
        # owns the clear: its next check sees the canary and posts the repair.

        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        parent = None
        if conv is not None and conv.parent_conversation_id is not None:
            parent = await asyncio.to_thread(
                conversation_store.get_conversation, conv.parent_conversation_id
            )
        if conv is None or not subagent_routing_enabled(conv.subagent_routing_override):
            # Allowed unchanged, and deliberately not persisted: an
            # unrouted spawn is not a decision worth a transcript item.
            _logger.info(
                "route-subagent: subagent routing disabled for session=%s harness=%s",
                session_id,
                route_request.harness,
            )
            unrouted = SubagentRouteDecision(
                action="allow",
                rationale="subagent routing disabled for this session",
            )
            return Response(
                content=json.dumps(unrouted.to_payload()),
                media_type="application/json",
            )

        # Only a session started in auto-harness mode may be moved across
        # harness families; everyone else is offered their own family, so a
        # Claude Code session never gets a Codex suggestion.
        cross_harness = auto_harness_session(conv, parent)
        # Which families the spawn may land on decides which router can serve it:
        # off the Unity Gateway the built-in judge answers, from the live catalog
        # alone (the static table's databricks-* ids are unreachable there).
        gateway_backed = await _spawn_gateway_backed(
            request,
            conv,
            (AUTO_NATIVE_ROUTING_HARNESSES if cross_harness else (route_request.harness,)),
        )
        # Offer the live catalog: the static table lags model generations, and
        # a pick the workspace serves must not look unservable and get
        # substituted down a tier.
        catalog = await _route_subagent_catalog(session_id)
        decision = await resolve_subagent_route(
            session_id,
            route_request,
            caps=get_caps(),
            catalog=catalog,
            cross_harness=cross_harness,
            gateway_backed=gateway_backed,
            allow_static_fallback=gateway_backed,
            persist=store_persister(session_id, conversation_store),
        )
        return Response(
            content=json.dumps(decision.to_payload()),
            media_type="application/json",
        )

    @router.post(
        "/sessions/{session_id}/hooks/route-turn",
        # Internal runner relay — hidden from the public API reference.
        include_in_schema=False,
        response_model=None,
        dependencies=[Depends(require_json_content_type)],
    )
    async def route_turn_hook(
        request: Request,
        session_id: str,
    ) -> Response:
        """
        Decide the model a session's first real prompt should run on.

        The in-harness sibling of ``route-subagent``: a harness
        ``UserPromptSubmit`` hook relays here (through the runner's
        loopback endpoint, advertised as ``turn_router.json``) because
        ``RuntimeCaps.routing_client`` only lives in the server process.
        It closes the bare-launch gap — a session started with no prompt,
        whose first message is typed straight into the TUI and so is
        invisible to the composer turn gate. Everything else about routing
        is unchanged: same decision seam, same chip, same
        ``model_override`` pin, and that pin is what stops a session from
        ever routing twice.

        :param request: FastAPI request — body is the route-turn request
            JSON.
        :param session_id: Session/conversation id from the path.
        :returns: The route-turn decision as JSON.
        :raises ZofNeutralError: 400 when the body is not a JSON object or
            omits ``harness`` / ``prompt``.
        """
        from zof_neutral.runner.turn_routing import (
            TurnRouteRequest,
            decision_scope,
            resolve_turn_route,
        )
        from zof_neutral.server.routes._sessions.helpers import _resolve_harness
        from zof_neutral.server.routes._sessions.orchestration import (
            _native_turn_catalog,
            _publish_routed_model,
            _stamp_routing_decision_label,
            _unavailable_routing_card,
        )
        from zof_neutral.server.smart_routing import route_turn as _route_turn_seam

        user_id = _get_user_id(request, auth_provider)
        # LEVEL_EDIT, like POST /events: this route writes ``model_override``
        # for the rest of the session and persists a decision item. LEVEL_READ
        # let a read-only viewer repin somebody else's model.
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        try:
            payload = await request.json()
        except json.JSONDecodeError as exc:
            raise ZofNeutralError(
                f"Invalid JSON in route-turn body: {exc}",
                code=ErrorCode.INVALID_INPUT,
            ) from exc
        if not isinstance(payload, dict):
            raise ZofNeutralError(
                "route-turn body must be a JSON object.",
                code=ErrorCode.INVALID_INPUT,
            )
        try:
            route_request = TurnRouteRequest.from_payload(payload)
        except ValueError as exc:
            raise ZofNeutralError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        parent = None
        if conv is not None and conv.parent_conversation_id is not None:
            parent = await asyncio.to_thread(
                conversation_store.get_conversation, conv.parent_conversation_id
            )
        runner_client = None
        catalog = None
        if conv is not None:
            try:
                runner_client = await _get_runner_client(
                    session_id, runner_router or get_server_runner_router()
                )
                catalog = await _native_turn_catalog(session_id, conv, runner_client)
            except Exception:
                _logger.debug(
                    "route-turn: live catalog unavailable for session=%s",
                    session_id,
                    exc_info=True,
                )

        # This pane's own family decides which router can serve its first turn.
        # A create off the Unity Gateway now succeeds (the built-in judge answers),
        # so this hook must make the same choice the composer path does.
        turn_gateway_backed = (
            await _spawn_gateway_backed(request, conv, (route_request.harness,))
            if conv is not None
            else True
        )

        async def _route(
            harness: str | None, prompt: str
        ) -> tuple[str | None, dict[str, Any] | None]:
            return await _route_turn_seam(
                harness,
                prompt,
                session_id=session_id,
                runner_client=runner_client,
                catalog=catalog,
                gateway_backed=turn_gateway_backed,
                allow_static_fallback=turn_gateway_backed,
            )

        async def _pin(model: str) -> bool:
            try:
                await asyncio.to_thread(
                    conversation_store.update_conversation,
                    session_id,
                    model_override=model,
                )
            except (OSError, ValueError):
                _logger.warning(
                    "route-turn: could not pin model_override for session=%s",
                    session_id,
                    exc_info=True,
                )
                return False
            _publish_routed_model(session_id, model)
            return True

        async def _persist(model: str, verdict: dict[str, Any]) -> None:
            decision_id = await _emit_server_routing_decision(
                session_id,
                conversation_store,
                model,
                verdict,
                scope=decision_scope(),
                harness=route_request.harness,
            )
            await _stamp_routing_decision_label(session_id, conversation_store, decision_id)

        async def _record_decline(cause: str) -> None:
            """Persist the declined chip for a failed routing call.

            The card, not the label: a failure must stay visible without
            claiming the route-once gate, or one outage would make this the
            session's routing decision forever.
            """
            model, verdict = _unavailable_routing_card(cause)
            await _emit_server_routing_decision(
                session_id,
                conversation_store,
                model,
                verdict,
                scope=decision_scope(),
                harness=route_request.harness,
            )

        async def _reuse_create_route() -> bool:
            """Claim the create-time decision as this session's routing decision.

            No second chip: the create's own row already says what was picked,
            and the pane launched on it. Claiming the route-once label is what
            makes this the session's decision, so a later prompt does not ask
            again.

            :returns: ``True`` when the create's decision was claimed.
            """
            decision_id = await asyncio.to_thread(
                _create_route_decision_id, session_id, conversation_store
            )
            if decision_id is None:
                return False
            await _stamp_routing_decision_label(session_id, conversation_store, decision_id)
            return True

        decision = await resolve_turn_route(
            session_id,
            route_request,
            conv=conv,
            parent=parent,
            # A pinned routed parent confines its spawns to its own family, so
            # the pane's own family is not the only one that matters.
            parent_harness=_resolve_harness(parent) if parent is not None else None,
            route_turn=_route,
            reuse_create_route=_reuse_create_route,
            pin=_pin,
            persist=_persist,
            record_decline=_record_decline,
        )
        _logger.info(
            "route-turn: session=%s harness=%s live_model=%s pinned=%s action=%s model=%s",
            session_id,
            route_request.harness,
            route_request.model,
            conv.model_override if conv is not None else None,
            decision.action,
            decision.model,
        )
        # The rationale paraphrases the user's prompt, so it stays off INFO —
        # the same invariant ``zof_neutral.server.smart_routing`` keeps at each of
        # its own three log sites.
        _logger.debug("route-turn: session=%s rationale=%s", session_id, decision.rationale)
        return Response(
            content=json.dumps(decision.to_payload()),
            media_type="application/json",
        )
