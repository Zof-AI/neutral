"""Which edits of a running session let its agent do more."""

from __future__ import annotations

import logging
from collections.abc import Mapping

from zof_neutral._wrapper_labels import DEVIN_NATIVE_WRAPPER_VALUE, WRAPPER_LABEL_KEY
from zof_neutral.entities import Conversation
from zof_neutral.native.permission_modes import loosens_permission_mode, strictest_permission_mode
from zof_neutral.runtime.agent_cache import AgentCache
from zof_neutral.server.routes._browser_session import session_page
from zof_neutral.server.routes._sessions.common import (
    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
    _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    _CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY,
)
from zof_neutral.server.schemas import UpdateSessionRequest
from zof_neutral.session_level_cap import fold_label_key
from zof_neutral.stores import AgentStore
from zof_neutral.stores.conversation_store import (
    CLAUDE_NATIVE_REPORTED_MODE_LABEL_KEY,
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    CODEX_NATIVE_REPORTED_MODE_LABEL_KEY,
    CODEX_NATIVE_REPORTED_PLAN_LABEL_KEY,
)

_logger = logging.getLogger(__name__)

# Labels that say which mode the session is in, or whose mode vocabulary applies.
_MODE_LABEL_KEYS = frozenset(
    {
        CLAUDE_NATIVE_REPORTED_MODE_LABEL_KEY,
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
        CODEX_NATIVE_REPORTED_MODE_LABEL_KEY,
        CODEX_NATIVE_REPORTED_PLAN_LABEL_KEY,
        WRAPPER_LABEL_KEY,
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
        _CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY,
    }
)
# The server's own labels. ``cost_control.`` ones have their own check, for the runner's proof.
_OWN_LABEL_PREFIXES = ("zof_neutral", "cost_control.")


def _mode_loosens(session: Conversation, harness: str, requested: str) -> bool:
    """Whether a program may not switch to *requested*: only the strictest mode is open to it.

    A program can also send the harness's own mode reports, so the mode the session is really
    in can't be relied on to judge the modes in between.
    """
    from zof_neutral.server.scheduled.harness_settings import confirmed_permission_mode

    current = confirmed_permission_mode(session, harness)
    return requested != strictest_permission_mode(harness) or loosens_permission_mode(
        harness, current, requested
    )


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
    if body.approval_mode is not None and _mode_loosens(
        session, "codex-native", body.approval_mode
    ):
        return switch
    # Codex edits nothing while planning, so a program may only start that.
    if body.collaboration_mode not in (None, "plan"):
        return switch
    if body.terminal_launch_args is not None and body.terminal_launch_args != list(
        session.terminal_launch_args or []
    ):
        return "use other launch options in a new session", "/"
    labels: Mapping[str, str] = body.labels or {}
    # Some databases match keys without case or accents, so a variant can write the real one.
    changed = {
        fold_label_key(key) for key, value in labels.items() if session.labels.get(key) != value
    }
    if changed & _MODE_LABEL_KEYS:
        return switch
    if any(not key.startswith(_OWN_LABEL_PREFIXES) for key in changed) and (
        _policies_may_read_labels(session, agent_store, agent_cache)
    ):
        return "change this session's policies or its labels", page
    return None
