"""Resolve MCP policy attribution without changing credential ownership."""

from fastapi import Request

from zof_neutral.factory.notifications import LEVEL_CAP_ACTOR_KEY
from zof_neutral.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from zof_neutral.server.routes._sessions.common import _TURN_ACTOR_LABEL, _TURN_LEVEL_CAP_LABEL
from zof_neutral.server.routes._sessions.helpers import _build_actor
from zof_neutral.stores.entities import Conversation


def runner_authorized(
    request: Request, conversation: Conversation, *, bound_only: bool = False
) -> bool:
    """Check the session's runner binding, allowing server tokens unless bound_only is set."""
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    allowed = getattr(request.app.state, "runner_tunnel_tokens", None)
    return bool(token) and (
        token_bound_runner_id(token) == conversation.runner_id
        or (not bound_only and allowed is not None and token in allowed)
    )


def mcp_policy_actor(
    request: Request, conversation: Conversation, caller: str | None
) -> dict[str, str] | None:
    """Use the recorded turn actor, and the session's level cap, only for a
    server-authorized runner. The cap is passed as written, so the tools refuse one they
    can't read."""
    if runner_authorized(request, conversation):
        actor = _build_actor(conversation.labels.get(_TURN_ACTOR_LABEL) or caller)
        cap = conversation.labels.get(_TURN_LEVEL_CAP_LABEL)
        if cap is not None:
            actor = {**(actor or {}), LEVEL_CAP_ACTOR_KEY: cap}
        return actor
    return _build_actor(caller)


def request_turn_id(request: Request, conversation: Conversation, raw: object) -> str | None:
    """The runner turn a tool request names, or ``None`` (unknown, so untrusted).

    Only the session's server-authorized runner may name a turn: a value from any
    other caller is ignored, since a chosen turn id could escape a per-turn rule.
    """
    from zof_neutral.native.turn_identity import valid_turn_id

    if not runner_authorized(request, conversation):
        return None
    return valid_turn_id(raw)


def request_carried_turn_ids(
    request: Request, conversation: Conversation, raw: object
) -> tuple[str, ...] | None:
    """Earlier turns a runner request carries; ``None`` (untrusted) when the list is malformed.

    A caller other than the session's runner carries nothing, like its turn id.
    """
    from zof_neutral.native.turn_identity import MAX_CARRIED_TURN_IDS, valid_turn_id

    if raw is None or not runner_authorized(request, conversation):
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_CARRIED_TURN_IDS:
        return None
    carried = tuple(valid_turn_id(item) for item in raw)
    return None if None in carried else tuple(t for t in carried if t is not None)
