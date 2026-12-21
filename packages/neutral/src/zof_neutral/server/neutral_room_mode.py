"""The mode a room agent's own session starts in: the room's, never looser, else the strictest."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from zof_neutral.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    OPENCODE_NATIVE_HARNESS,
    OPENCODE_NATIVE_MODE_LABEL_KEY,
    PERMISSION_LAUNCH_ARGS,
    PERMISSION_MODE_CONCEPTS,
    loosens_permission_mode,
    strictest_permission_mode,
)

if TYPE_CHECKING:
    from zof_neutral.stores.conversation_store import ConversationStore
    from zof_neutral.stores.entities import Conversation

_CLAUDE = "claude-native"
_CODEX = "codex-native"
# Concepts a room agent may share with the room; the rest become "manual" or the strictest.
_SHARED = ("read-only", "manual", "edit-automatic", "automatic")


def _labels() -> dict[str, str]:
    from zof_neutral.server.routes._sessions.common import (
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    )

    return {
        _CLAUDE: _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX: _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
        OPENCODE_NATIVE_HARNESS: OPENCODE_NATIVE_MODE_LABEL_KEY,
    }


def _mode_of_args(harness: str, args: list[str], labels: dict[str, str]) -> str | None:
    from zof_neutral.harnesses.claude_native.bridge import claude_launch_permission_mode
    from zof_neutral.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY

    if harness == _CLAUDE:
        return claude_launch_permission_mode(args)
    if harness == _CODEX:
        # Bypass is set by a person as its own switch; without it, no flags is Default.
        if labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == "1":
            return "bypass"
        if not args:
            return "default"
    # Only flags that name one mode: Codex's flag-free default and bypass look alike.
    named = [
        name for name, flags in PERMISSION_LAUNCH_ARGS.get(harness, {}).items() if flags == args
    ]
    return named[0] if len(named) == 1 else None


def room_mode(conv: Conversation) -> tuple[str, str] | None:
    """The room's own agent and the mode its owner set, or ``None`` when that can't be told.

    The mode comes from the launch flags a person set; a label (which a runner can report)
    only ever makes it stricter.
    """
    from zof_neutral.server.routes._sessions.helpers import _native_coding_agent_for_session

    native = _native_coding_agent_for_session(conv)
    if native is None:
        return None
    harness = native.harness
    mode = _mode_of_args(harness, list(conv.terminal_launch_args or []), conv.labels)
    if mode is None:
        return None
    label = conv.labels.get(_labels().get(harness, ""))
    # Codex's Default asks like ask-for-approval, so a stricter label is still compared.
    current = "ask-for-approval" if harness == _CODEX and mode == "default" else mode
    if label is not None and not loosens_permission_mode(harness, current, label):
        mode = label
    return (harness, mode) if mode in PERMISSION_LAUNCH_ARGS.get(harness, {}) else None


def _concept(room: tuple[str, str] | None) -> str | None:
    if room is None:
        return None
    harness, mode = room
    concept = PERMISSION_MODE_CONCEPTS.get(harness, {}).get(mode)
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES or concept == "full-access":
        # It runs on the adder's computer and account, so skipping their questions is theirs.
        return "manual"
    return concept if concept in _SHARED else None


def member_mode(room: tuple[str, str] | None, harness: str, *, exact: bool = False) -> str | None:
    """*harness*'s mode for an agent joining a room in *room*'s mode; ``None`` keeps none.

    *exact* is for the room's own agent in its own copy: the same agent, account and mode.
    """
    if exact and room is not None and room[0] == harness:
        return room[1]
    concept = _concept(room)
    modes = PERMISSION_LAUNCH_ARGS.get(harness, {})
    if concept is not None:
        if room is not None and room[0] == harness and _concept((harness, room[1])) == concept:
            skips = room[1] in APPROVAL_SKIPPING_PERMISSION_MODES
            # A flag-free mode would leave the agent to its own config, as below.
            if not skips and (modes.get(room[1]) or harness == OPENCODE_NATIVE_HARNESS):
                return room[1]
        same = [
            mode
            for mode, mode_concept in PERMISSION_MODE_CONCEPTS.get(harness, {}).items()
            if mode_concept == concept and mode in modes
        ]
        # A flag-free mode leaves the agent to its own config, unless the server enforces it.
        pinned = [m for m in same if modes[m] or harness == OPENCODE_NATIVE_HARNESS]
        if pinned:
            return pinned[0]
    return strictest_permission_mode(harness)


CODEX_MANUAL_NOTE = (
    "Codex asks before every edit; read-only commands like listing files run without asking."
)


def mode_note(conv: Conversation, harness: str) -> str | None:
    """What a person should know before adding *harness* to room *conv*, in its mode."""
    if harness != _CODEX:
        return None
    try:
        mode = member_mode(room_mode(conv), harness)
    except Exception:  # noqa: BLE001 - a note must never stop the member list
        return None
    return CODEX_MANUAL_NOTE if mode == "read-only" else None


def member_start(
    conv: Conversation, harness: str, *, exact: bool = False
) -> tuple[list[str] | None, dict[str, str]]:
    """Launch args and mode labels that start *harness* in room *conv*'s mode.

    :raises ZofNeutralError: *harness* has no mode Neutral can set, so it would run on its
        own config, whatever the room's mode.
    """
    from zof_neutral.errors import ErrorCode, ZofNeutralError
    from zof_neutral.server.neutral_rooms import room_agent_title

    room = room_mode(conv)
    if exact and room is None:
        # The room's own agent in its own copy: the very flags the room runs with, and
        # OpenCode (which asks by its label) in its asking mode.
        strict = {_labels()[harness]: "default"} if harness == OPENCODE_NATIVE_HARNESS else {}
        return list(conv.terminal_launch_args or []), strict
    mode = member_mode(room, harness, exact=exact)
    if mode is None:
        raise ZofNeutralError(
            f"{room_agent_title(harness)} can't join this room: Neutral can't start it in "
            "the room's mode, so it would ask nothing before editing or running commands.",
            code=ErrorCode.CONFLICT,
        )
    label = _labels().get(harness)
    return list(PERMISSION_LAUNCH_ARGS[harness][mode]), ({label: mode} if label else {})


# Every room label: the room's own ("neutral.room.*", its agents "neutral.agent.*") and a
# room agent's ("neutral.room", "neutral.room_agent", "neutral.room.sub_agent").
_ROOM_LABEL_PREFIXES = ("neutral.room", "neutral.agent.")
# On a room agent's own session, and a sub-agent of the room's own agent.
_ROOM_AGENT_LABELS = ("neutral.room", "neutral.room.sub_agent")

ROOM_APPROVES_ONCE = (
    "In a room, an approval covers this one request: the room's mode decides what agents may "
    "do unasked. Approve it once, or change the room's mode."
)


ROOM_MODE_LOCKED = (
    "This agent works in its room's mode. To change it, change the room's mode, which every "
    "agent in the room follows."
)


def _related_labels(
    conversation_store: ConversationStore, conv: Conversation
) -> list[dict[str, str]] | None:
    """The labels of *conv*, its parent and its root, read again; ``None`` if one can't be."""
    ids = {
        conv.id,
        getattr(conv, "root_conversation_id", None),
        getattr(conv, "parent_conversation_id", None),
    } - {None}
    found = [dict(conv.labels)]
    try:
        for session_id in sorted(str(i) for i in ids):
            row = conversation_store.get_conversation(session_id)
            if row is None:
                return None
            found.append(dict(row.labels))
    except Exception:  # noqa: BLE001 - not knowing must not widen what an agent may do
        return None
    return found


def in_room(conversation_store: ConversationStore, conv: Conversation) -> bool:
    """Whether *conv*, its parent or its root is a room or works for one; unsure counts as yes."""
    found = _related_labels(conversation_store, conv)
    return found is None or any(
        key.startswith(_ROOM_LABEL_PREFIXES) for labels in found for key in labels
    )


def typing_via_relay(
    app_state: object, conversation_store: ConversationStore, conv: Conversation
) -> bool:
    """Whether typing into *conv* must pass the relay's room checks; unsure counts as yes."""
    from zof_neutral.server.room_direct_writes import room_closed_to_direct_writes

    try:
        return room_closed_to_direct_writes(app_state, conv.labels) or in_room(
            conversation_store, conv
        )
    except Exception:  # noqa: BLE001 - not knowing must not skip the room's checks
        return True


def follows_room_mode(conversation_store: ConversationStore, conv: Conversation) -> bool:
    """Whether *conv* is a room agent's session or its child, whose mode is the room's.

    The room itself is left out: its mode control is where the room's mode is changed.
    """
    found = _related_labels(conversation_store, conv)
    return found is None or any(labels.get(key) for labels in found for key in _ROOM_AGENT_LABELS)


# Card hints that offer more than this one request: a remembered command prefix, a remembered
# tool, or a looser mode. In a room the server refuses each (ROOM_APPROVES_ONCE).
_STANDING_OFFERS = (
    "execpolicy_amendment",
    "allow_auto_mode",
    "allow_all_edits",
    "remember_scope",
    "always_allow_pattern",
)


def without_standing_offers(params: dict[str, Any]) -> dict[str, Any]:
    """*params* of a room agent's approval card without the choices the room refuses."""
    kept = {key: value for key, value in params.items() if key not in _STANDING_OFFERS}
    meta = kept.get("_meta")
    if isinstance(meta, dict) and "persist" in meta:
        kept["_meta"] = {key: value for key, value in meta.items() if key != "persist"}
    return kept
