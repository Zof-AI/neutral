"""What lets a running session's agent do more, and keeping its policies when it moves on."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping, Sequence
from functools import partial

from sqlalchemy.exc import IntegrityError

from zof_neutral._wrapper_labels import DEVIN_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
from zof_neutral.entities import Conversation, Policy
from zof_neutral.native.native_coding_agents import native_coding_agent_for_wrapper_label
from zof_neutral.native.permission_modes import (
    OPENCODE_NATIVE_HARNESS,
    OPENCODE_NATIVE_MODE_LABEL_KEY,
    PERMISSION_LAUNCH_ARGS,
    loosens_permission_mode,
    strictest_permission_mode,
)
from zof_neutral.policies.registry import RESTRICT_ONLY_HANDLERS
from zof_neutral.runtime.agent_cache import AgentCache
from zof_neutral.server.routes._browser_session import session_page
from zof_neutral.server.routes._sessions.common import (
    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
    _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    _CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY,
)
from zof_neutral.server.schemas import UpdateSessionRequest
from zof_neutral.session_level_cap import fold_label_key
from zof_neutral.spec.types import GuardrailsSpec
from zof_neutral.stores import AgentStore, ConversationStore
from zof_neutral.stores.conversation_store import (
    CLAUDE_NATIVE_REPORTED_MODE_LABEL_KEY,
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    CODEX_NATIVE_REPORTED_MODE_LABEL_KEY,
    CODEX_NATIVE_REPORTED_PLAN_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
)

_logger = logging.getLogger(__name__)

# Labels that say which mode the session is in, or whose mode vocabulary applies.
_MODE_LABEL_KEYS = frozenset(
    {
        CLAUDE_NATIVE_REPORTED_MODE_LABEL_KEY,
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
        CODEX_NATIVE_REPORTED_MODE_LABEL_KEY,
        CODEX_NATIVE_REPORTED_PLAN_LABEL_KEY,
        OPENCODE_NATIVE_MODE_LABEL_KEY,
        WRAPPER_LABEL_KEY,
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
        _CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY,
    }
)
# The server's own labels. ``cost_control.`` ones have their own check, for the runner's proof.
_OWN_LABEL_PREFIXES = ("zof_neutral", "cost_control.")


# Modes that let an agent do no more than its harness's ordinary mode, in any harness.
_NO_LOOSER_MODES = frozenset({"plan", "default", "read-only", "ask-for-approval", "ask", "normal"})
# The launch args of those modes, which a new session may start with.
_NO_LOOSER_LAUNCH_ARGS: tuple[tuple[str, ...], ...] = tuple(
    tuple(PERMISSION_LAUNCH_ARGS[harness][mode])
    for harness, mode in (
        ("claude-native", "plan"),
        ("claude-native", "default"),
        ("codex-native", "read-only"),
        ("codex-native", "ask-for-approval"),
        ("cursor-native", "plan"),
        ("cursor-native", "ask"),
        ("devin-native", "normal"),
    )
)
# Options that choose what a native agent may do without asking, in any harness.
_PERMISSION_OPTIONS = frozenset(
    {
        "--permission-mode",
        "--permission-prompt-tool",
        "--allowedTools",
        "--allowed-tools",
        "--add-dir",
        "--settings",
        "--sandbox",
        "-s",
        "--ask-for-approval",
        "-a",
        "-c",
        "--config",
        "--full-auto",
        "--yolo",
        "--auto",
        "--auto-review",
        "--mode",
    }
)


def _without(args: list[str], part: tuple[str, ...]) -> list[str]:
    """*args* with the first run equal to *part* taken out."""
    for start in range(len(args) - len(part) + 1):
        if tuple(args[start : start + len(part)]) == part:
            return args[:start] + args[start + len(part) :]
    return args


def launch_args_loosen(args: Sequence[str], baseline: Sequence[str] | None) -> bool:
    """Whether *args* could let an agent do more than *baseline* does, or, without one, than
    its harness's ordinary mode. What can't be told counts, so against a baseline only the
    same args pass."""
    from zof_neutral.server.scheduled.fire import launch_args_skip_approval

    wanted = list(args)
    if baseline is not None:
        return wanted != list(baseline)
    if launch_args_skip_approval(wanted):
        return True
    for allowed in _NO_LOOSER_LAUNCH_ARGS:
        wanted = _without(wanted, allowed)
    return any(
        arg.partition("=")[0] in _PERMISSION_OPTIONS
        or arg.startswith(("--dangerously", "--allow-dangerously"))
        for arg in wanted
    )


def mode_loosens_default(mode: str | None) -> bool:
    """Whether *mode* lets an agent do more than its harness's ordinary mode."""
    return mode is not None and mode not in _NO_LOOSER_MODES


def new_session_loosens(
    *,
    launch_args: Sequence[str] | None,
    permission_mode: str | None = None,
    labels: Mapping[str, str] | None = None,
    source: Conversation | None = None,
    bypass_sandbox: bool = False,
) -> bool:
    """Whether a session started with these settings could let its agent do more than
    *source*, the session it copies or continues, or, without one, than the default mode."""
    if bypass_sandbox or mode_loosens_default(permission_mode):
        return True
    for key, value in (labels or {}).items():
        folded = fold_label_key(key)
        if folded in _MODE_LABEL_KEYS and folded != WRAPPER_LABEL_KEY:
            kept = source is not None and source.labels.get(key) == value
            if not kept and value not in _NO_LOOSER_MODES:
                return True
    baseline = None if source is None else list(source.terminal_launch_args or [])
    return launch_args is not None and launch_args_loosen(launch_args, baseline)


def _mode_loosens(session: Conversation, harness: str, requested: str) -> bool:
    """Whether a program may not switch to *requested*: only the strictest mode is open to it.

    A program can also send the harness's own mode reports, so the mode the session is really
    in can't be relied on to judge the modes in between.
    """
    from zof_neutral.server.scheduled.harness_settings import confirmed_permission_mode

    if requested != strictest_permission_mode(harness):
        return True
    if harness == OPENCODE_NATIVE_HARNESS:
        # The server asks for OpenCode itself, so a session of unknown mode never asks.
        return False
    current = confirmed_permission_mode(session, harness)
    return loosens_permission_mode(harness, current, requested)


def _policies_may_read_labels(
    session: Conversation, agent_store: AgentStore, agent_cache: AgentCache | None
) -> bool:
    """Whether any policy applies here; one could be gated on a label the caller changes."""
    from zof_neutral.runtime import get_caps, get_policy_store
    from zof_neutral.runtime.policies.builder import any_policies_apply
    from zof_neutral.server.routes._sessions.helpers import _load_agent_spec_for_session

    try:
        spec = _load_agent_spec_for_session(session, agent_store, agent_cache=agent_cache)
        return spec is None or any_policies_apply(
            spec=spec,
            conversation_id=session.id,
            default_policies=get_caps().default_policies,
            policy_store=get_policy_store(),
            conversation=session,
        )
    except Exception as exc:  # noqa: BLE001 — unreadable policies count as policies
        _logger.warning("Policies of %s could not be read: %s", session.id, type(exc).__name__)
        return True


def edit_sets_mode(body: UpdateSessionRequest) -> bool:
    """Whether *body* sets launch args, a mode, a sandbox or what approval does, which
    only the session's owner may change."""
    return (
        body.terminal_launch_args is not None
        or body.permission_mode is not None
        or body.approval_mode is not None
        or body.collaboration_mode is not None
        or any(fold_label_key(key) in _MODE_LABEL_KEYS for key in body.labels or {})
    )


def loosening_edit(
    session: Conversation,
    body: UpdateSessionRequest,
    *,
    agent_store: AgentStore,
    agent_cache: AgentCache | None,
) -> tuple[str, str] | None:
    """What in *body* could let *session*'s agent do more, and the web page for it, if anything.

    What can't be told counts.
    """
    page = session_page(session.id)
    switch = ("switch a running session to this mode", page)
    if body.permission_mode is not None:
        devin = session.labels.get(WRAPPER_LABEL_KEY) == DEVIN_NATIVE_WRAPPER_VALUE
        harness = "devin-native" if devin else "claude-native"
        if _mode_loosens(session, harness, body.permission_mode):
            return switch
    if body.approval_mode is not None:
        agent = native_coding_agent_for_wrapper_label(session.labels.get(WRAPPER_LABEL_KEY))
        opencode = agent is not None and agent.harness == OPENCODE_NATIVE_HARNESS
        harness = OPENCODE_NATIVE_HARNESS if opencode else "codex-native"
        if _mode_loosens(session, harness, body.approval_mode):
            return switch
    # Codex edits nothing while planning, so a program may only start that.
    if body.collaboration_mode not in (None, "plan"):
        return switch
    if body.terminal_launch_args is not None and launch_args_loosen(
        body.terminal_launch_args, list(session.terminal_launch_args or [])
    ):
        return "use other launch options in a new session", "/"
    labels: Mapping[str, str] = body.labels or {}
    # Some databases match keys without case or accents, so a variant can write the real one.
    changed = {
        fold_label_key(key) for key, value in labels.items() if session.labels.get(key) != value
    }
    if changed & _MODE_LABEL_KEYS:
        return switch
    if FORK_SOURCE_LABEL_KEY in changed:
        return "change which session this one continues", page
    if any(not key.startswith(_OWN_LABEL_PREFIXES) for key in changed) and (
        _policies_may_read_labels(session, agent_store, agent_cache)
    ):
        return "change this session's policies or its labels", page
    return None


def _same_rule(one: Policy, other: Policy) -> bool:
    return (one.type, one.handler, one.factory_params or {}, one.enabled) == (
        other.type,
        other.handler,
        other.factory_params or {},
        other.enabled,
    )


def _policies_in_force(session: Conversation) -> list[Policy]:
    """The stored policies that judge *session*, in order: its root session's, then its own."""
    from zof_neutral.runtime import get_policy_store

    policies = get_policy_store()
    if policies is None:
        return []
    found = policies.list_for_session(session.id)
    if session.root_conversation_id == session.id:
        return found
    inherited = policies.list_for_session(session.root_conversation_id)
    return inherited + [p for p in found if not any(_same_rule(p, held) for held in inherited)]


def _not_among(policies: list[Policy], others: list[Policy]) -> list[Policy]:
    return [p for p in policies if not any(_same_rule(p, other) for other in others)]


def _agent_rules(
    session: Conversation, agent_store: AgentStore, agent_cache: AgentCache | None
) -> list[GuardrailsSpec] | None:
    """The policies *session*'s agent brings, or ``None`` when they can't be read."""
    from zof_neutral.runtime.policies.builder import _resolve_sub_agent_spec
    from zof_neutral.server.routes._sessions.helpers import _load_agent_spec_for_session

    try:
        spec = _load_agent_spec_for_session(session, agent_store, agent_cache=agent_cache)
        if spec is None:
            return None
        child = _resolve_sub_agent_spec(spec, session)
    except Exception as exc:  # noqa: BLE001 — unreadable rules can't be compared
        _logger.warning("Agent of %s could not be read: %s", session.id, type(exc).__name__)
        return None
    return [
        agent.guardrails
        for agent in (spec, child)
        if agent is not None and agent.guardrails is not None and agent.guardrails.policies
    ]


def moving_may_loosen(
    source: Conversation,
    target: Conversation,
    *,
    conversation_store: ConversationStore,
    agent_store: AgentStore,
    agent_cache: AgentCache | None = None,
) -> bool:
    """Whether moving *source*'s terminal to *target* could let either one's agent do more.

    The terminal must come under the same agent policies. Stored ones that could change what
    others decide go only to a session that merely continues *source*.
    """
    rules = _agent_rules(source, agent_store, agent_cache)
    if rules is None or rules != _agent_rules(target, agent_store, agent_cache):
        return True
    theirs, own = _policies_in_force(source), _policies_in_force(target)
    if all(
        policy.type == "python" and policy.handler in RESTRICT_ONLY_HANDLERS
        for policy in _not_among(theirs, own)
    ):
        return False
    continues = target.labels.get(FORK_SOURCE_LABEL_KEY) == source.id or not (
        conversation_store.list_items(target.id, limit=1).data
    )
    return not continues or bool(_not_among(own, theirs))


def carry_session_policies(source: Conversation, target: Conversation) -> None:
    """Give *target*, where *source*'s work goes on, the policies in force on *source*."""
    from zof_neutral.runtime import get_policy_store
    from zof_neutral.runtime.policies.builder import invalidate_session_policy_specs_cache

    policies = get_policy_store()
    if policies is None:
        return
    missing = _not_among(_policies_in_force(source), _policies_in_force(target))
    # Policies made in the same second run in the order of their ids.
    policy_ids = sorted(uuid.uuid4().hex for _ in missing)
    for policy_id, policy in zip(policy_ids, missing, strict=True):
        create = partial(
            policies.create,
            policy_id,
            target.id,
            type=policy.type,
            handler=policy.handler,
            factory_params=policy.factory_params,
            enabled=policy.enabled,
        )
        try:
            create(name=policy.name)
        except IntegrityError:
            # Another policy already has that name there.
            create(name=f"{policy.name[:200]} {policy_id}")
    invalidate_session_policy_specs_cache(target.id)
