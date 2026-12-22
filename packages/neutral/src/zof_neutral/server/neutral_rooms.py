"""Several coding agents and people in one Neutral room.

A room is an ordinary session. Its own agent is the room's *default agent*. Each
other coding agent is a *member*: a separate session owned by the person who added
it, running on that person's host with their own login, in its own worktree on its
own branch. The room lists its members in one label per agent; each member points
back at its room. Anyone who may edit the room may tag any agent in it.

A message that starts with a tag is split into turns at each later tag that starts a
sentence, and the turns run in order: ``@Claude Code, reuse the payment ID. @Zof,
retest.`` waits for Claude Code's turn to end before Zof checks the combined change.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import time
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi import HTTPException
from starlette.datastructures import Headers

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.native.native_coding_agents import (
    NATIVE_CODING_AGENTS,
    native_coding_agent_for_harness,
)
from zof_neutral.runner.neutral_room_git import (
    COLLABORATION_OFF,
    COLLABORATION_STEPS,
    ROOMS_ON_HEADER,
    TYPING_STEPS,
)
from zof_neutral.runtime import session_stream
from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_OWNER, RESERVED_USER_PUBLIC
from zof_neutral.server.feature_flags import FeatureFlags
from zof_neutral.server.neutral_room_activity import fold_paths, without_path
from zof_neutral.server.neutral_room_folder import (
    FOLDER_LABEL,
    NOT_CONNECTED,
    OUTDATED,
    UNREACHABLE,
    WAKING,
    RetryLater,
    blames_base,
    created_notice,
    encode_folder,
    other_host_sentence,
    room_slug,
    stored_folder,
    worktree_sentence,
)
from zof_neutral.server.neutral_room_lanes import RoomLanes
from zof_neutral.server.neutral_room_requests import NEEDS_SIGN_IN, needs_ok, request_item
from zof_neutral.server.permissions import check_session_access
from zof_neutral.server.schemas import SessionEventInput
from zof_neutral.server.sharing_settings import rooms_enabled
from zof_neutral.stores.conversation_store import (
    PENDING_INPUT_RESPONSE_ID,
    STARTUP_LABEL,
    ConversationStore,
)
from zof_neutral.stores.entities import Conversation, ConversationItem, NewConversationItem
from zof_neutral.stores.entities.conversation import ErrorData, MessageData, ResourceEventData
from zof_neutral.stores.file_store import FileStore
from zof_neutral.stores.permission_store import PermissionStore
from zof_neutral.util.tmux_compat import MIN_TMUX_VERSION_HINT
from zof_neutral.zof import (
    DIRECT_RESPONSE_PREFIX,
    ROOM_AGENT_RESPONSE_PREFIX,
    ROOM_REQUEST_RESPONSE_PREFIX,
)

if TYPE_CHECKING:
    from zof_neutral.inner.git_write_window import GitWriteGate

_logger = logging.getLogger(__name__)

AGENT_LABEL_PREFIX = "neutral.agent."
MEMBER_ROOM_LABEL = "neutral.room"
MEMBER_KEY_LABEL = "neutral.room_agent"
# On an agent's own session once it handed its work on: its successor's name.
HANDED_OFF_LABEL = "neutral.handed_off"
# On a sub-agent of the room's own agent, which works in the room's folder: that room.
ROOM_SUB_AGENT_LABEL = "neutral.room.sub_agent"
SEEN_LABEL_PREFIX = "neutral.seen."
# On the room, per agent: a turn whose reply isn't in the room yet, so a restart can finish it.
TURN_LABEL_PREFIX = "neutral.turn."
SNAPSHOT_LABEL = "neutral.snapshot"
# On an agent's session: the landed commit its branch was last moved onto.
REBASED_LABEL = "neutral.rebased"
# On the room: the last Land, as ``<branch>@<commit>``.
LANDED_LABEL = "neutral.room.landed"
CHANGES_EVENT = "neutral.room_agent.changes"
CHANGES_RESOURCE = "room_agent_changes"
# On a Zof message's text block: the same sentence without file names, for viewers.
WITHOUT_FILES_KEY = "without_files"
STATUS_EVENT = "room.agent_status"
MEMBERS_EVENT = "room.members_changed"
# On the room: the session its own agent works in, a worktree of the room folder.
MAIN_LABEL = "neutral.room.main"
# On the room: the member its own agent was switched to; untagged messages go there.
MAIN_HANDED_LABEL = "neutral.room.main_handed_to"
# The main lane's own seen marker; "main" is a reserved name, so no member can share it.
MAIN_SEEN_KEY = "main"
# On the room: set once its agents were told each works in its own copy.
ISOLATED_LABEL = "neutral.room.isolated"
ISOLATION_NOTICE = (
    "From now on each agent works in its own copy. "
    "The room folder changes only when someone lands work."
)


def sub_agents_stopped(count: int) -> str:
    """What the room is told when a join stops its agent's sub-agents mid-task."""
    if count == 1:
        return "A sub-agent stopped because another agent joined. Its changes are kept."
    return f"{count} sub-agents stopped because another agent joined. Their changes are kept."


def has_room_agents(labels: Mapping[str, str]) -> bool:
    """Whether the room has agents; any agent label counts, so a damaged one never reopens it."""
    return any(key.startswith(AGENT_LABEL_PREFIX) for key in labels)


ROOM_AGENT_STOPPED = (
    "The room's agent stopped when other agents joined. Send a message in the room."
)


def unsent_note(count: int) -> str:
    """What the room says about saved messages its own agent will no longer run."""
    if count == 1:
        return "A message sent before another agent joined wasn't run. Send it again."
    return f"{count} messages sent before another agent joined weren't run. Send them again."


REMOVED_NOTE = "This agent was removed from the room, so what the room last sent it wasn't run."


# Room settings the room's owner or managers set, e.g. sharing through the remote.
SETTINGS_LABEL = "neutral.room.settings"
# On an agent's session: the last commit it pushed, the lease for its next push.
PUSHED_LABEL = "neutral.pushed"
# On the room: the last combined commit it pushed, the lease for the next combine.
COMBINED_LABEL = "neutral.room.combined"
# The combined commit Zof's check last passed; empty once a newer combine starts.
LANDABLE_LABEL = "neutral.room.landable"
# On the room: what the room was last told, so each change is said once.
SHARE_STATE_PREFIX = "neutral.share."
NO_REMOTE_LABEL = "neutral.room.no_remote"
# The digest of the room's conflict state; each checked state is also a resource event.
CONFLICTS_LABEL = "neutral.room.conflicts_hash"
CONFLICTS_EVENT = "neutral.room.conflicts"
CONFLICTS_RESOURCE = "room_conflicts"
CONFLICTS_STREAM = "room.conflicts"
# With sharing off, each change in the last local combined check (``None`` when unknown).
LOCAL_CONFLICTS_EVENT = "neutral.room.local_conflicts"
# An agent's work handed to another agent, for the room's activity.
HANDOFF_EVENT = "neutral.room.handed_off"
HANDOFF_RESOURCE = "room_handoff"
# An agent's files put back by a person.
UNDONE_EVENT = "neutral.room.undone"
UNDONE_RESOURCE = "room_undo"
MAX_CONFLICT_PAIRS = 20
MAX_CONFLICT_PATHS = 10
# Where each agent's turns are shared on the remote. Changing how a turn is shared
# (this branch space, or the agent's own branch) is a change to `share_target` alone.
SHARE_SPACE = "neutral-wip"
_BASE_BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
# A full commit id, SHA-1 or SHA-256.
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

# Names the room shows instead of an agent's own display name (the web logos use them).
ROOM_AGENT_NAMES = {"claude-native": "Claude Code", "codex-native": "Codex"}
# A name is shown and tagged as typed, so it has no punctuation that could end a tag.
_AGENT_NAME = re.compile(r"[^\W_](?:[^\W_]|[ -]){0,23}")
# Names the room or its git branches already use.
_RESERVED_NAMES = frozenset({"zof", "combined", "main", "remote"})
_RESERVED_NAME_PREFIXES = ("side-", "import-")
MAX_LABEL_CHARS = 256
_ZOF_NAMES = ("Zof",)
# A Zof turn that asks for a test runs Zof's check on the combined change.
_CHECK_INTENT = re.compile(
    r"\b(?:re-?test(?:ing)?|tests?|testing|check|verify|charges?d? twice|double[- ]charge)\b",
    re.I,
)
_RETEST = re.compile(r"\bre-?test", re.I)
_CONTEXT_MESSAGES = 20
_CONTEXT_CHARS = 8000
_TURN_ERROR_CHARS = 300
_LAUNCH_TIMEOUT_S = 180
# How long a first member waits for messages already on their way to the room's runner.
_DISPATCH_DRAIN_S = 10.0
_DISPATCH_POLL_S = 0.05
# The runner waits longer than this before it checks whether a room it closed has agents.
_CLOSE_TO_SAVE_S = 20.0
DISPATCH_STILL_SENDING = (
    "A message to this room is still being sent. Add the agent again in a moment."
)
_TURN_POLL_S = 1.5
# How long a message waits for the snapshot its turn's chip is diffed from.
_START_SNAPSHOT_S = 10.0
_TURN_TIMEOUT_S = 30 * 60
# How long a member may take to stop before it restarts in the room's new mode.
_MODE_RESTART_S = 20
# A member left idle this long is stopped; the next tag starts it again.
IDLE_STOP_S = 15 * 60
_CHECK_POLL_S = 5.0
_CHECK_TIMEOUT_S = 20 * 60
NO_ROOM_REPOSITORY = (
    "Zof can't tell which one GitHub repository this room works in, so it can't test it."
)


@dataclass(frozen=True)
class RoomAgent:
    """One coding agent in a room.

    :param key: Stable per room, e.g. ``"codex"`` or ``"claude-2"``.
    :param harness: e.g. ``"codex-native"``.
    :param added_by: The person whose host and login run it.
    :param session_id: Its session; the room itself for the default agent, ``None``
        for a member that hasn't been tagged yet.
    :param label: The name the person gave it, e.g. ``"Menu finisher"``; its slug is the key.
    :param main_lane: The default agent, working in its own session and worktree.
    :param idle: It handed its work to *handed_to*; it stays listed but takes no turns.
    """

    key: str
    harness: str
    added_by: str | None
    session_id: str | None
    default: bool = False
    added_at: int = 0
    model: str | None = None
    label: str | None = None
    main_lane: bool = False
    idle: bool = False
    handed_to: str | None = None

    @property
    def kind_name(self) -> str:
        return room_agent_title(self.harness)

    @property
    def name(self) -> str:
        base = self.kind_name
        if self.label:
            return f"{base} · {self.label}"
        suffix = self.key.rpartition("-")[2]
        return f"{base} {suffix}" if suffix.isdigit() and "-" in self.key else base

    @property
    def agent_name(self) -> str:
        native = native_coding_agent_for_harness(self.harness)
        return native.agent_name if native else self.harness


def room_agent_title(harness: str) -> str:
    """What the room calls an agent kind, e.g. ``"Claude Code"``."""
    native = native_coding_agent_for_harness(harness)
    return ROOM_AGENT_NAMES.get(harness, native.display_name if native else harness)


def addable_agents(agent_store: Any) -> list[Any]:
    """Native agent kinds this server has registered and serves; none without a store."""
    from zof_neutral.server.seeded_agents import seeded_agent_allowed, seeded_agent_allowlist

    if agent_store is None:
        return []
    allowlist = seeded_agent_allowlist()
    return [
        native
        for native in NATIVE_CODING_AGENTS
        if seeded_agent_allowed(native.agent_name, allowlist)
        and agent_store.get_by_name(native.agent_name) is not None
    ]


def _name_key(name: str) -> str:
    """The slug a name is keyed and branched by; empty without an ASCII letter or digit."""
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9-]+", "-", ascii_name).strip("-")[:24]


def add_blocked_reason(harness: str, host: Any, viewer: str | None) -> str | None:
    """Why *harness* can't join from the room's *host*; ``None`` when it can or isn't known.

    Only the host's owner is told: sharing a room doesn't share its computer's setup.
    """
    from zof_neutral.harness_availability import (
        HARNESS_BINARY_MISSING,
        HARNESS_CLI_UNRESPONSIVE,
        HARNESS_NEEDS_AUTH,
        HARNESS_TMUX_UNAVAILABLE,
        HARNESS_VERSION_TOO_HIGH,
        HARNESS_VERSION_TOO_LOW,
        reported_harness_availability,
    )

    if host is None or viewer is None or host.user_id != viewer:
        return None
    available, reason = reported_harness_availability(harness, host.configured_harnesses)
    if available is not False or reason == HARNESS_CLI_UNRESPONSIVE:
        return None
    if reason == HARNESS_NEEDS_AUTH:
        # The host can't see Pi's own login, so Pi may well be signed in.
        if harness == "pi-native":
            return None
        return f"Not signed in on {host.name}"
    if reason == HARNESS_VERSION_TOO_LOW:
        return f"Needs an update on {host.name}"
    if reason == HARNESS_VERSION_TOO_HIGH:
        return f"Newer than supported on {host.name}"
    if reason == HARNESS_TMUX_UNAVAILABLE:
        return f"Needs tmux {MIN_TMUX_VERSION_HINT} or newer on {host.name}"
    if reason == HARNESS_BINARY_MISSING:
        return f"Not installed on {host.name}"
    return f"Not set up on {host.name}"


def _reserved_name(name: str) -> bool:
    return (
        name in _RESERVED_NAMES
        or name.startswith(_RESERVED_NAME_PREFIXES)
        or _plain_agent_tag(name)
    )


def _plain_agent_tag(name: str) -> bool:
    """Whether plain agents of some kind answer to *name*, e.g. ``"claude-code"`` or ``"pi-2"``."""
    for native in NATIVE_CODING_AGENTS:
        kinds = {native.key, native.terminal_name, native.display_name.split()[0].lower()}
        kinds |= {room_agent_title(native.harness).split()[0].lower()}
        if name in kinds | {f"{kind}-code" for kind in kinds} | {f"{kind}code" for kind in kinds}:
            return True
        # Unnamed agents are keyed "<kind>-<n>", so a name can't take one of those.
        stem, _, number = name.rpartition("-")
        if stem in kinds and number.isdigit():
            return True
    return False


# Agent kinds whose runner tells the server when a background command starts and ends.
REPORTS_BACKGROUND_WORK = frozenset({"claude-native", "codex-native"})


def has_background_work(conv: Conversation) -> bool:
    """Whether the runner says a command outlives this agent's turn.

    ``False`` isn't proof of the opposite: only kinds in ``REPORTS_BACKGROUND_WORK`` report
    at all, and their report can be missing.
    """
    return conv.background_work_running is True


def member_label(key: str) -> str:
    return AGENT_LABEL_PREFIX + key


def encode_member(agent: RoomAgent) -> str:
    data: dict[str, Any] = {
        "h": agent.harness,
        "by": agent.added_by,
        "s": agent.session_id,
        "at": agent.added_at,
    }
    if agent.model:
        data["m"] = agent.model
    if agent.label:
        data["n"] = agent.label
    if agent.idle:
        data["idle"] = 1
        data["to"] = agent.handed_to
    encoded = json.dumps(data, separators=(",", ":"))
    if len(encoded) > MAX_LABEL_CHARS:
        raise ZofNeutralError("This agent's details are too long.", code=ErrorCode.INVALID_INPUT)
    return encoded


def room_members(labels: dict[str, str]) -> list[RoomAgent]:
    """The room's member agents from its labels, in the order they were added."""
    agents = []
    for label, raw in labels.items():
        if not label.startswith(AGENT_LABEL_PREFIX):
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict) or not isinstance(data.get("h"), str):
            continue
        session = data.get("s")
        added_by = data.get("by")
        label_name = data.get("n")
        handed_to = data.get("to")
        agents.append(
            RoomAgent(
                key=label[len(AGENT_LABEL_PREFIX) :],
                harness=data["h"],
                added_by=added_by if isinstance(added_by, str) else None,
                session_id=session if isinstance(session, str) and session else None,
                added_at=data["at"] if type(data.get("at")) is int else 0,
                model=data["m"] if isinstance(data.get("m"), str) else None,
                label=label_name
                if isinstance(label_name, str) and _AGENT_NAME.fullmatch(label_name)
                else None,
                idle=data.get("idle") == 1,
                handed_to=handed_to if isinstance(handed_to, str) else None,
            )
        )
    return sorted(agents, key=lambda agent: (agent.added_at, agent.key))


def default_agent(
    conv: Conversation, owner: str | None, *, main_lane: bool = False
) -> RoomAgent | None:
    """The room's own agent; in its main-lane session once it has one and *main_lane* is on."""
    from zof_neutral.server.routes._sessions.helpers import _native_coding_agent_for_session

    native = _native_coding_agent_for_session(conv)
    if native is None:
        return None
    lane = conv.labels.get(MAIN_LABEL) if main_lane else None
    # Any value, even one naming no agent, keeps the switched-from agent idle.
    handed = conv.labels.get(MAIN_HANDED_LABEL) if main_lane else None
    return RoomAgent(
        native.key,
        native.harness,
        owner,
        lane or conv.id,
        default=True,
        main_lane=bool(lane),
        idle=handed is not None,
        handed_to=handed,
    )


def untagged_target(default: RoomAgent, members: list[RoomAgent]) -> str:
    """Who takes an untagged message: the room's own agent, or the agent it was switched to.

    Follows later hand-offs too; a chain that ends at an idle agent lets the room say who to tag.
    """
    agent, seen = default, {default.key}
    while agent.idle and agent.handed_to and agent.handed_to not in seen:
        successor = next((m for m in members if m.key == agent.handed_to), None)
        if successor is None:
            break
        agent = successor
        seen.add(agent.key)
    return agent.key


@dataclass(frozen=True)
class CheckOutcome:
    """How a combined check ended: ``passed``, ``failed``, ``running``, ``inconclusive``,
    ``withheld`` (repository no longer allowed), ``unpublished`` or ``not_run``."""

    status: str
    commit: str | None = None
    names: tuple[str, ...] = ()
    # Each agent's session and the snapshot commit combined, so a joiner can tell if it's stale.
    sources: tuple[tuple[str, str], ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class RoomSettings:
    """What the room's owner or managers chose for the whole room.

    :param push: Share every agent's turn through the folder's remote, so agents on
        other computers meet in git and conflicts show early. Off unless turned on.
    :param base: The branch every new agent starts from, e.g. ``"main"``; ``None``
        starts from the folder's current branch.
    """

    push: bool = False
    base: str | None = None


def valid_base_branch(value: str) -> bool:
    return bool(_BASE_BRANCH.fullmatch(value)) and ".." not in value and not value.startswith("-")


def room_settings(labels: dict[str, str]) -> RoomSettings:
    """The room's settings; anything unreadable leaves sharing off."""
    try:
        data = json.loads(labels.get(SETTINGS_LABEL) or "{}")
    except ValueError:
        return RoomSettings()
    if not isinstance(data, dict):
        return RoomSettings()
    base = data.get("base")
    return RoomSettings(
        push=data.get("push") is True,
        base=base if isinstance(base, str) and valid_base_branch(base) else None,
    )


def encode_settings(settings: RoomSettings) -> str:
    data: dict[str, Any] = {"push": settings.push}
    if settings.base:
        data["base"] = settings.base
    encoded = json.dumps(data, separators=(",", ":"))
    if len(encoded) > 256:
        raise ZofNeutralError("That branch name is too long.", code=ErrorCode.INVALID_INPUT)
    return encoded


def share_space(room: str) -> str:
    """The branch prefix under which a room's agents share their turns."""
    return f"{SHARE_SPACE}/{room}/"


def share_target(room: str, agent: RoomAgent, snap: dict[str, Any]) -> tuple[str, str]:
    """What an agent shares after a turn, and where: ``(commit, branch)``.

    The turn's snapshot, which includes uncommitted and new files, goes to the agent's
    own branch in the room's space. The agent's local branch and worktree stay its own.
    """
    return snap["commit"], share_space(room) + agent.key


def _span(lines: object) -> str:
    if not isinstance(lines, list) or len(lines) != 2 or not all(type(n) is int for n in lines):
        return ""
    start, end = lines
    return f" line {start}" if start == end else f" lines {start}–{end}"


def conflict_notice(pairs: list[dict[str, Any]], names: dict[str, str]) -> str:
    """Say which agents changed the same lines, e.g. "Codex and Claude Code both changed …"."""
    sentences = []
    for pair in pairs[:3]:
        files = [
            f"{file.get('path')}{_span(file.get('lines'))}"
            for file in pair.get("paths", [])[:3]
            if isinstance(file, dict) and isinstance(file.get("path"), str)
        ]
        if not files:
            continue
        first = names.get(pair.get("a", ""), pair.get("a", ""))
        second = names.get(pair.get("b", ""), pair.get("b", ""))
        sentences.append(f"{first} and {second} both changed {', '.join(files)}.")
    return " ".join(sentences) + " Nothing is locked, but their work won't merge cleanly yet."


def conflict_notice_without_files(pairs: list[dict[str, Any]], names: dict[str, str]) -> str:
    """:func:`conflict_notice` for someone who may not open the room's files: no names or lines."""
    sentences = []
    for pair in pairs[:3]:
        count = sum(
            1
            for file in pair.get("paths", [])
            if isinstance(file, dict) and isinstance(file.get("path"), str)
        )
        if not count:
            continue
        first = names.get(pair.get("a", ""), pair.get("a", ""))
        second = names.get(pair.get("b", ""), pair.get("b", ""))
        what = "the same file" if count == 1 else f"{count} of the same files"
        sentences.append(f"{first} and {second} changed {what}.")
    return " ".join(sentences) + " Nothing is locked, but their work won't merge cleanly yet."


# The runner refuses to push history that touches a secret-looking file.
SECRETS_NOT_PUSHED = (
    "its branch has a commit that changes a file that looks like a secret (such as .env), "
    "so Zof didn't push it."
)

_UNCHECKED_REASONS = {
    "no_remote": "the room's folder has no remote.",
    "fetch": "the remote couldn't be read.",
    "git": "Git on the room's computer can't do this. Git 2.38 or newer is needed.",
}


def _unchecked_reason(result: dict[str, Any] | None, *, local: bool) -> str:
    """Why a trial merge couldn't run, in words the room can act on."""
    if result is None:
        return "the room's computer isn't connected."
    if local and result.get("missing_step"):
        return "update Neutral on the room's computer."
    error = result.get("error")
    if local and result.get("refused") and isinstance(error, str) and error:
        return error[0].lower() + error[1:]
    return _UNCHECKED_REASONS.get(
        str(result.get("reason")), "the room's computer isn't connected."
    )


def next_key(harness: str, taken: set[str]) -> str:
    native = native_coding_agent_for_harness(harness)
    return _free_key(native.key if native else harness, taken)


def _free_key(base: str, taken: set[str]) -> str:
    if base not in taken:
        return base
    number = 2
    while f"{base}-{number}" in taken:
        number += 1
    return f"{base}-{number}"


# ---------------------------------------------------------------------------
# Tags and turns
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Turn:
    """One step of a person's message, in order.

    :param kind: ``agent`` (a coding agent in the room, the default included),
        ``zof``, or ``absent`` (a known agent that isn't in the room).
    :param target: The agent key, ``"zof"``, or the absent agent's name.
    :param text: The part of the message addressed to it, tag included.
    """

    kind: Literal["agent", "zof", "absent"]
    target: str
    text: str
    # Agents tagged together ("@Claude Code @Codex do X") share a number and start at once.
    group: int = 0


def _kind_tags(native: Any) -> set[str]:
    """The tags a plain agent of this kind answers to, besides its own name and key."""
    names = {native.key, native.terminal_name, native.display_name.split()[0]}
    return names | {
        room_agent_title(native.harness),
        f"{native.key}-code",
        f"{native.key}code",
    }


def _aliases(agents: list[RoomAgent]) -> list[tuple[str, Turn]]:
    """Every tag name the room understands, longest first."""
    aliases: list[tuple[str, Turn]] = [(name, Turn("zof", "zof", "")) for name in _ZOF_NAMES]
    present = {agent.harness for agent in agents}
    for agent in agents:
        target = Turn("agent", agent.key, "")
        names = {agent.name, agent.key}
        if agent.label:
            # A named agent answers only to its own name, never to its kind's tags.
            names.add(agent.label)
            # Not with a space: "Claude-Code review" would take "@claude-code review this".
            if " " not in agent.label:
                names.add(f"{agent.kind_name.split()[0]}-{agent.label}")
        elif not agent.key.rpartition("-")[2].isdigit():
            native = native_coding_agent_for_harness(agent.harness)
            if native is not None:
                names |= _kind_tags(native)
        aliases += [(name, target) for name in names]
    for native in NATIVE_CODING_AGENTS:
        if native.harness in present:
            continue
        target = Turn("absent", room_agent_title(native.harness), "")
        aliases += [(alias, target) for alias in _kind_tags(native)]
    return sorted(aliases, key=lambda pair: -len(pair[0]))


def tag_names(agents: list[RoomAgent]) -> list[str]:
    """What to call each agent and Zof when suggesting a tag, e.g. ``"OpenCode"``."""
    return [*(agent.name for agent in agents if not agent.idle), "Zof"]


def _tags_clash(agents: list[RoomAgent]) -> bool:
    """Whether one tag would name two different agents in the room."""
    targets: dict[str, str] = {}
    for alias, turn in _aliases(agents):
        if (
            turn.kind == "agent"
            and targets.setdefault(alias.casefold(), turn.target) != turn.target
        ):
            return True
    return False


def _takes_tagged_text(name: str, key: str, agents: list[RoomAgent]) -> bool:
    """Whether *name* extends another tag, or the reverse, so "@Zof check" would miss Zof.

    Every kind's tags count, even before one joins: a plain agent added later answers to them.
    """
    new = name.casefold()
    tags = {alias for alias, turn in _aliases(agents) if turn.target != key}
    for native in NATIVE_CODING_AGENTS:
        tags |= _kind_tags(native)
    return any(
        new == tag or new.startswith(f"{tag} ") or tag.startswith(f"{new} ")
        for tag in map(str.casefold, tags)
    )


def _tag_at(text: str, at: int, aliases: list[tuple[str, Turn]]) -> tuple[Turn, int] | None:
    if text[at : at + 1] != "@":
        return None
    for alias, target in aliases:
        end = at + 1 + len(alias)
        if text[at + 1 : end].casefold() != alias.casefold():
            continue
        if end == len(text) or text[end] in " \t\n,:;!?.":
            return target, end
    return None


_TAG_JOINER = re.compile(r"(?:[ \t,]|and\b|&)*", re.IGNORECASE)


def _tag_group(text: str, at: int, aliases: list[tuple[str, Turn]]) -> list[Turn] | None:
    """The tags at *at* and those right after it, joined only by spaces, commas or "and"."""
    tagged = _tag_at(text, at, aliases)
    if tagged is None:
        return None
    group = [tagged[0]]
    end = tagged[1]
    while True:
        joined = _TAG_JOINER.match(text, end)
        following = _tag_at(text, joined.end() if joined else end, aliases)
        if following is None:
            return group
        group.append(following[0])
        end = following[1]


def split_turns(text: str, agents: list[RoomAgent]) -> list[Turn]:
    """Split a message that starts with a tag into ordered turns.

    Only a tag that starts the message or a sentence (after ``.``, ``!``, ``?`` or a
    line break) routes; a mid-sentence ``@Codex`` is plain text. Agents tagged together
    there, as in ``@Claude Code @Codex do X``, each get the sentence and start at once.
    Returns ``[]`` when the message doesn't start with a known tag.
    """
    aliases = _aliases(agents)
    start = len(text) - len(text.lstrip())
    first = _tag_group(text, start, aliases)
    if first is None:
        return []
    cuts = [(start, first)]
    for match in re.finditer("@", text):
        at = match.start()
        if at <= cuts[-1][0]:
            continue
        before = text[:at].rstrip(" \t")
        if not before or before[-1] not in ".!?\n":
            continue
        tagged = _tag_group(text, at, aliases)
        if tagged is not None:
            cuts.append((at, tagged))
    turns = []
    groups = 0
    for index, (at, targets) in enumerate(cuts):
        end = cuts[index + 1][0] if index + 1 < len(cuts) else len(text)
        unique = list(dict.fromkeys(targets))
        group = 0
        if len(unique) > 1:
            groups += 1
            group = groups
        turns += [Turn(t.kind, t.target, text[at:end].strip(), group) for t in unique]
    return turns


_FILE_BLOCKS = frozenset({"input_image", "input_file"})
ZOF_NOT_CONNECTED = "Zof isn't connected in this room."


def typed_message(content: object) -> tuple[str, list[dict[str, Any]]] | None:
    """The text a person typed and the uploaded files sent with it.

    ``None`` unless *content* is at most one text block and any number of uploaded
    files, the shapes the composer sends; files alone read as ``""``.
    """
    if not isinstance(content, list) or not all(isinstance(block, dict) for block in content):
        return None
    texts = [block for block in content if block.get("type") == "input_text"]
    files = [
        block
        for block in content
        if block.get("type") in _FILE_BLOCKS and isinstance(block.get("file_id"), str)
    ]
    if len(texts) > 1 or not content or len(texts) + len(files) != len(content):
        return None
    text = texts[0].get("text") if texts else ""
    return (text, files) if isinstance(text, str) else None


def _text_block(text: str) -> list[dict[str, Any]]:
    # A message of files alone has no text, as the composer sends it.
    return [{"type": "input_text", "text": text}] if text else []


def wants_check(turn: Turn) -> bool:
    if turn.kind != "zof" or _CHECK_INTENT.search(turn.text) is None:
        return False
    from zof_neutral.server.zof_room_runs import chat_request
    from zof_neutral.server.zof_workspace_answers import without_address

    # "@Zof run …" starts a Zof test for the person; it is not the combined-change check.
    return chat_request(without_address(turn.text)) is None


# Zof's own steps keep their order too; an agent key never has this form.
_ZOF_TURNS = "@zof"


class _TurnPlace:
    """A message's place in line with each agent it has a step for.

    Each agent works in its own copy, so only messages for the same agent wait for each
    other. A combined check waits for every agent, as it reads all their work.
    """

    def __init__(
        self,
        order: dict[tuple[str, str], asyncio.Future[None]],
        room: str,
        turns: list[Turn],
        agents: list[RoomAgent],
    ) -> None:
        everyone = {agent.key for agent in agents}
        self._order = order
        self._room = room
        self._steps = [
            {_ZOF_TURNS, *everyone}
            if wants_check(turn)
            else {turn.target if turn.kind == "agent" else _ZOF_TURNS}
            for turn in turns
        ]
        loop = asyncio.get_running_loop()
        self._before: dict[str, asyncio.Future[None]] = {}
        self._mine: dict[str, asyncio.Future[None]] = {}
        for key in sorted(set().union(*self._steps)):
            last = order.get((room, key))
            if last is not None and not last.done():
                self._before[key] = last
            self._mine[key] = order[(room, key)] = loop.create_future()

    async def wait(self, index: int) -> None:
        """Wait until the messages before this one are done with step *index*'s agents."""
        earlier = {self._before[key] for key in self._steps[index] if key in self._before}
        if earlier:
            await asyncio.wait(earlier)

    def done(self, index: int) -> None:
        """Let the next message have each agent no later step of this one needs."""
        later = set().union(*self._steps[index + 1 :])
        for key in list(self._mine):
            if key not in later:
                self._release(key)

    def close(self) -> None:
        for key in list(self._mine):
            self._release(key)

    def _release(self, key: str) -> None:
        mine = self._mine.pop(key)
        mine.set_result(None)
        if self._order.get((self._room, key)) is mine:
            del self._order[(self._room, key)]


def _waits_for_ok(agent: RoomAgent | None, actor: str) -> bool:
    """Whether *actor*'s step for *agent* would wait for its adder; an unknown agent waits."""
    return agent is None or (not agent.idle and needs_ok(agent, actor))


def _reported_looser(member: Conversation, harness: str, labels: dict[str, str]) -> str | None:
    """The report label saying *member* runs looser than the room's mode in *labels*, if any.

    A Shift+Tab or ``/permissions`` in its terminal changes the running agent only, so the
    launch flags still match the room's: only this report shows it.
    """
    from zof_neutral.native.permission_modes import loosens_permission_mode
    from zof_neutral.server.routes._sessions.common import (
        _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY,
        _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY,
    )
    from zof_neutral.stores.conversation_store import (
        CLAUDE_NATIVE_REPORTED_MODE_LABEL_KEY,
        CODEX_NATIVE_REPORTED_MODE_LABEL_KEY,
    )

    for mode_key, reported_key in (
        (_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY, CLAUDE_NATIVE_REPORTED_MODE_LABEL_KEY),
        (_CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY, CODEX_NATIVE_REPORTED_MODE_LABEL_KEY),
    ):
        room, said = labels.get(mode_key), member.labels.get(reported_key)
        if room is not None and said is not None and said != room:
            try:
                looser = loosens_permission_mode(harness, room, said)
            except Exception:  # noqa: BLE001 - a report that can't be read counts as looser
                looser = True
            if looser:
                return reported_key
    return None


def plan_turns(
    text: str, default: RoomAgent | None, members: list[RoomAgent], *, main_lane: bool = False
) -> list[Turn] | None:
    """The ordered turns for a message the room routes itself, or ``None``.

    ``None`` keeps today's path: an untagged message or a lone tag for the default
    agent goes to the default agent, and a lone ``@Zof`` or a tag for an agent that
    isn't in the room takes the #45/#51 paths, unless Zof is asked to test a room
    whose agents have changes to combine. With *main_lane*, the default agent's
    messages are routed too, so they reach its own copy and not the room's folder.
    """
    if not members:
        return None
    agents = ([default] if default else []) + members
    turns = split_turns(text, agents)
    if not turns:
        if not (main_lane and default):
            return None
        return [Turn("agent", untagged_target(default, members), text)]
    if len(turns) == 1:
        only = turns[0]
        if only.kind == "agent" and default and only.target == default.key:
            return turns if main_lane else None
        if only.kind == "absent":
            return None
        if only.kind == "zof" and not (members and wants_check(only)):
            return None
    return turns


# ---------------------------------------------------------------------------
# Room context: what an agent hasn't seen yet, as hidden context
# ---------------------------------------------------------------------------


def _item_text(item: ConversationItem) -> str:
    content = item.to_api_dict().get("content", [])
    return "\n".join(
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") in {"text", "input_text", "output_text"}
        and isinstance(block.get("text"), str)
    ).strip()


def turn_error(items: list[ConversationItem], labels: Mapping[str, str]) -> str | None:
    """Why an agent's turn failed, as one line for its room; ``None`` when nothing failed it.

    :param labels: The session's failure labels when this turn set them, else empty.
    """
    from zof_neutral.harnesses.diagnostics import sanitize_diagnostic_text
    from zof_neutral.server.routes._sessions.helpers import _last_task_error_from_labels

    found: str | None = None
    for item in items:
        data = item.data
        if isinstance(data, ErrorData) and data.level != "info":
            found = data.title or data.message
        elif isinstance(data, MessageData) and data.role == "assistant" and _item_text(item):
            # It recovered and went on to answer.
            found = None
    if found is None and (stored := _last_task_error_from_labels(labels)) is not None:
        found = stored.get("title") or stored["message"]
    if found is None:
        return None
    # Everyone in the room reads this; the full text stays in the agent's own session.
    line = next(iter(sanitize_diagnostic_text(found).strip().splitlines()), "").strip()
    if len(line) > _TURN_ERROR_CHARS:
        line = line[: _TURN_ERROR_CHARS - 1].rstrip() + "…"
    return line or None


def _speaker(item: ConversationItem, names: dict[str, str]) -> str:
    data = item.data
    assert isinstance(data, MessageData)
    if data.role == "user":
        return names.get(item.created_by or "", item.created_by or "Someone")
    if data.agent == "zof" or item.response_id.startswith(DIRECT_RESPONSE_PREFIX):
        return "Zof"
    native = next((n for n in NATIVE_CODING_AGENTS if n.agent_name == data.agent), None)
    if native is not None:
        return room_agent_title(native.harness)
    return "An agent"


def unseen_context(
    store: ConversationStore,
    permissions: PermissionStore | None,
    room: str,
    key: str,
    *,
    exclude: set[str] | None = None,
    waiting: Collection[str] = (),
) -> tuple[str | None, str | None]:
    """The room messages agent *key* hasn't seen, oldest first, and the newest item id.

    Read through the same projection as ``GET /items``, so receipt details stay
    masked. Private workspace answers and pending inputs are left out.
    """
    labels = store.get_labels(room, (SEEN_LABEL_PREFIX + key,))
    seen = labels.get(SEEN_LABEL_PREFIX + key)
    rows = store.list_items(room, order="desc", type="message", limit=_CONTEXT_MESSAGES).data
    if waiting:
        # Its own turn delivers it later; seen here too, the agent would answer it twice.
        oldest = max(
            (index for index, item in enumerate(rows) if item.id in waiting), default=None
        )
        if oldest is not None:
            unseen = next((index for index, item in enumerate(rows) if item.id == seen), None)
            if unseen is None or unseen > oldest:
                rows = rows[oldest + 1 :]
    newest = rows[0].id if rows else seen
    picked: list[ConversationItem] = []
    for item in rows:
        if item.id == seen:
            break
        data = item.data
        if (
            (exclude and item.id in exclude)
            or item.response_id == PENDING_INPUT_RESPONSE_ID
            or item.response_id.startswith(ROOM_REQUEST_RESPONSE_PREFIX)
            or not isinstance(data, MessageData)
            or data.is_meta
            or data.phase == "commentary"
        ):
            continue
        picked.append(item)
    picked.reverse()
    user_ids = sorted({item.created_by for item in picked if item.created_by})
    names = _display_names(permissions, user_ids)
    lines = []
    for item in picked:
        text = _item_text(item)
        if text and "/zof/workspace-answers/" not in text:
            lines.append(f"{_speaker(item, names)}: {text}")
    if not lines:
        return None, newest
    body = "\n".join(lines)[-_CONTEXT_CHARS:]
    return (
        "You are one of several coding agents and people in a shared Neutral room. "
        "These room messages arrived since your last turn, oldest first. Use them as "
        "context; answer only the message addressed to you.\n" + body,
        newest,
    )


def mark_seen(store: ConversationStore, room: str, key: str, item_id: str | None) -> None:
    if item_id:
        store.set_labels(room, {SEEN_LABEL_PREFIX + key: item_id})


def _turn_record(
    cursor: str | None, sent: str, start: dict[str, Any] | None, failed_at: str | None
) -> str:
    """The room's record of a running turn: only short ids, so it's always stored whole."""
    commit = start.get("commit") if start else None
    record = json.dumps(
        {
            "cursor": cursor,
            "sent": sent,
            "start": commit if isinstance(commit, str) else None,
            "failed_at": failed_at,
        },
        sort_keys=True,
    )
    from zof_neutral.db.db_models import LABEL_VALUE_MAX_LEN

    if len(record) > LABEL_VALUE_MAX_LEN:
        raise ValueError("a room turn record must fit in one label")
    return record


def _turn_id(kind: str, sent: str) -> str:
    """The id of the room's *kind* item ("reply" or "card") for the turn started by *sent*."""
    return uuid5(NAMESPACE_URL, f"neutral-room-{kind}:{sent}").hex


def _turn_response(sent: str) -> str:
    """The room reply's response id for the turn started by input *sent*, on every server."""
    return ROOM_AGENT_RESPONSE_PREFIX + _turn_id("turn", sent)


def _this_turn(items: list[ConversationItem]) -> list[ConversationItem]:
    """*items* up to the next message typed into the agent's own chat after the turn's own."""
    own = False
    for index, item in enumerate(items):
        data = item.data
        if not isinstance(data, MessageData) or data.role != "user" or data.is_meta:
            continue
        # The turn's input may be stored under a new id once the agent takes it.
        if not own:
            own = True
            continue
        return items[:index]
    return items


def _display_names(permissions: PermissionStore | None, user_ids: list[str]) -> dict[str, str]:
    if not user_ids:
        return {}
    if permissions is None:
        return {user_id: user_id for user_id in user_ids}
    from zof_neutral.server.routes.scheduled_task_permissions import display_names_or_ids

    names = display_names_or_ids(permissions, user_ids)
    return {user_id: _readable(names.get(user_id, user_id)) for user_id in user_ids}


def _readable(name: str) -> str:
    """A sign-in email reads as a name in the room: ``leila.arden@x`` is "Leila Arden"."""
    local, at, _ = name.partition("@")
    if not at or not local:
        return name
    words = [word for word in re.split(r"[._+-]+", local) if word]
    return " ".join(word[:1].upper() + word[1:] for word in words) or name


# ---------------------------------------------------------------------------
# The room service
# ---------------------------------------------------------------------------


PostedCheckStarter = Callable[..., Awaitable[Any]]


def _publish_agent_status(room: str, agent: RoomAgent, status: str) -> None:
    session_stream.publish(
        room,
        {
            "type": STATUS_EVENT,
            "conversation_id": room,
            "agent_key": agent.key,
            "agent_name": agent.name,
            "status": status,
        },
    )


def _log_wake_failure(task: asyncio.Task[bool | str]) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        _logger.warning("room runner wake failed task=%s", task.get_name(), exc_info=error)


def publish_members_changed(room: str) -> None:
    session_stream.publish(room, {"type": MEMBERS_EVENT, "conversation_id": room})


def publish_conflicts(room: str, pairs: list[dict[str, Any]]) -> None:
    session_stream.publish(
        room, {"type": CONFLICTS_STREAM, "conversation_id": room, "pairs": pairs}
    )


def _publish_item(room: str, item: ConversationItem) -> None:
    from zof_neutral.server.schemas import OutputItemDoneEvent

    if not item.deduplicated:
        event = OutputItemDoneEvent(type="response.output_item.done", item=item.to_api_dict())
        session_stream.publish(room, event.model_dump())


_HELD_CONTEXT_MAX = 512
# custom-lint: disable-next=workspace-scoped-cache -- keyed by globally unique session id
_held_context: dict[tuple[str, str], str] = {}


def take_room_context(session_id: str, stable_id: object) -> dict[str, object] | None:
    """The hidden room-context block for a message on its way to the harness, once."""
    from zof_neutral.inner.native_attachments import room_context_block

    if not isinstance(stable_id, str):
        return None
    context = _held_context.pop((session_id, stable_id), None)
    return None if context is None else room_context_block(context)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _conflict_digest(pairs: list[dict[str, Any]]) -> str:
    """The same files in conflict are one state, wherever their lines have moved."""
    shape = [
        [
            pair.get("a"),
            pair.get("b"),
            sorted(str(f.get("path")) for f in pair.get("paths", []) if isinstance(f, dict)),
        ]
        for pair in pairs
        if isinstance(pair, dict)
    ]
    return _digest({"pairs": shape})


def _bounded_pairs(pairs: list[Any]) -> list[dict[str, Any]]:
    return [
        {**pair, "paths": list(pair.get("paths") or [])[:MAX_CONFLICT_PATHS]}
        for pair in pairs[:MAX_CONFLICT_PAIRS]
        if isinstance(pair, dict)
    ]


class RoomService:
    """Routes a room's messages to its agents and Zof, in order."""

    def __init__(
        self,
        store: ConversationStore,
        permissions: PermissionStore | None,
        *,
        start_posted_check: PostedCheckStarter | None = None,
        file_store: FileStore | None = None,
        features: FeatureFlags | None = None,
        can_decide_requests: bool = False,
    ) -> None:
        self.store = store
        # Off where nobody could prove they approved, so such messages are refused at once.
        self.can_decide_requests = can_decide_requests
        # No flags given leaves collaboration off, the safe answer for tests and callers.
        self.features = features or FeatureFlags()
        self.file_store = file_store
        self.permissions = permissions
        self.start_posted_check = start_posted_check
        self._tasks: set[asyncio.Task[Any]] = set()
        self._idle: dict[str, asyncio.TimerHandle] = {}
        self._working: dict[tuple[str, str], int] = {}
        self.lanes = RoomLanes()
        # Held while an agent's files are put back, so its next turn starts after.
        self._copy_locks: dict[tuple[str, str], asyncio.Lock] = {}
        # Rooms and agents whose cut-off turn is being finished here.
        self._recovering: set[tuple[str, str]] = set()
        self._check_locks: dict[str, asyncio.Lock] = {}
        # The Land running in each room; a second press joins it instead of running twice.
        self._landing: dict[str, Any] = {}
        # Rooms where a second press joined a Land that hasn't started yet.
        self._land_joined: set[str] = set()
        # The combined check running in each room, so Land joins it instead of paying twice.
        self._checking: dict[str, asyncio.Future[CheckOutcome]] = {}
        # Membership changes and routed turns run one at a time per room.
        self._member_locks: dict[str, asyncio.Lock] = {}
        # A room runner's wake, run outside the member lock so adds answer at once.
        self._wakes: dict[str, asyncio.Task[bool | str]] = {}
        # When a room runner's relaunch was accepted; it boots without a pending startup.
        self._woke_at: dict[str, float] = {}
        # The last message to reach each agent in each room; the next one for it waits on it.
        self._turn_order: dict[tuple[str, str], asyncio.Future[None]] = {}
        # Room messages each agent has a turn for that hasn't started; kept out of its context.
        self._waiting_sources: dict[tuple[str, str], set[str]] = {}
        # Sharing and trial merges after turns, one at a time per room.
        self._share_locks: dict[str, asyncio.Lock] = {}
        # What each agent has changed, rebuilt by the next turn. Conflicts are cached
        # here and kept in the store (``CONFLICTS_LABEL`` and ``CONFLICTS_EVENT``).
        self._paths: dict[str, dict[str, list[str]]] = {}
        self._conflicts: dict[str, list[dict[str, Any]] | None] = {}
        # With sharing off, the last local combined check is the room's conflict state.
        self._local_conflicts: dict[str, list[dict[str, Any]] | None] = {}

    @property
    def collaboration(self) -> bool:
        """Whether rooms are on now; an admin can turn them off while the server runs."""
        return rooms_enabled(self.features)

    # -- membership -------------------------------------------------------

    def owner(self, room: str) -> str | None:
        if self.permissions is None:
            return None
        grants, _ = self.permissions.list_for_session(room, limit=100)
        return next((grant.user_id for grant in grants if grant.level >= LEVEL_OWNER), None)

    def people(self, room: str) -> list[dict[str, str]]:
        if self.permissions is None:
            return []
        grants, _ = self.permissions.list_for_session(room, limit=100)
        public = self.permissions.public_grantees()
        people = [
            (grant.user_id, "owner" if grant.level >= LEVEL_OWNER else "member")
            for grant in grants
            if grant.user_id not in public and grant.user_id != RESERVED_USER_PUBLIC
        ]
        # People who joined through a link have no grant; they count once they speak.
        listed = {user_id for user_id, _ in people}
        rows = self.store.list_items(room, order="desc", type="message", limit=200).data
        for item in rows:
            if (
                item.created_by
                and item.created_by not in listed
                and item.created_by != RESERVED_USER_PUBLIC
            ):
                listed.add(item.created_by)
                people.append((item.created_by, "member"))
        names = _display_names(self.permissions, [user_id for user_id, _ in people])
        people.sort(key=lambda person: (person[1] != "owner", names.get(person[0], person[0])))
        return [
            {"id": user_id, "name": names.get(user_id, user_id), "role": role}
            for user_id, role in people
        ]

    def agent_status(self, room: str, agent: RoomAgent) -> str:
        from zof_neutral.server.routes._sessions.helpers import _session_status_from_cache

        if self._working.get((room, agent.key)):
            return "working"
        if agent.session_id is None:
            return "offline"
        conv = self.store.get_conversation(agent.session_id, label_keys=())
        if conv is None or conv.archived:
            return "offline"
        return (
            "working"
            if _session_status_from_cache(conv.id, conv.live_status) == "running"
            else "idle"
        )

    def describe(
        self,
        room: str,
        agent: RoomAgent,
        viewer: str | None,
        owner: str | None,
        *,
        files: bool = True,
    ) -> dict[str, Any]:
        """*files* is whether *viewer* may open the room's files; without, no path is named."""
        names = _display_names(self.permissions, [agent.added_by] if agent.added_by else [])
        lane = self.lanes.running(agent.session_id)
        may_manage = viewer is not None and viewer in {agent.added_by, owner}
        return {
            "key": agent.key,
            "name": agent.name,
            "harness": agent.harness,
            "agent_name": agent.agent_name,
            "status": self.agent_status(room, agent),
            "default": agent.default,
            "idle": agent.idle,
            "handed_to": agent.handed_to,
            # The room's own agent in its own copy, which its owner can switch to another kind.
            "main_lane": agent.main_lane,
            "added_by": agent.added_by,
            "added_by_name": names.get(agent.added_by or "", agent.added_by),
            # Only the person whose session it is can open it.
            "session_id": agent.session_id if viewer == agent.added_by else None,
            "removable": not agent.default and may_manage,
            # Only the tool's kind and a path in the repository, never a command or its output.
            "activity": (lane.activity if files else without_path(lane.activity))
            if lane
            else None,
            "started_at": lane.started_at if lane else None,
            "waiting": self.lanes.waiting(room, agent.key),
            "paths": fold_paths(self._paths.get(room, {}).get(agent.key, [])) if files else [],
            "stoppable": self.collaboration and may_manage,
        }

    def members(
        self,
        conv: Conversation,
        viewer: str | None,
        *,
        agent_store: Any = None,
        host_store: Any = None,
        files: bool = True,
    ) -> dict[str, Any]:
        from zof_neutral.server.neutral_room_mode import mode_note
        from zof_neutral.server.neutral_room_switch import requests_expired_before
        from zof_neutral.zof.copilot_client import load_settings

        owner = self.owner(conv.id)
        default = default_agent(conv, owner, main_lane=self.collaboration)
        agents = ([default] if default else []) + room_members(conv.labels)
        settings = room_settings(conv.labels)
        expired_before = requests_expired_before(self.store)
        host = host_store.get_host(conv.host_id) if host_store and conv.host_id else None
        return {
            "people": self.people(conv.id),
            "agents": [
                self.describe(conv.id, agent, viewer, owner, files=files) for agent in agents
            ],
            "zof": load_settings() is not None or _verification_configured(),
            "addable": [
                {
                    "harness": native.harness,
                    "name": room_agent_title(native.harness),
                    "blocked": add_blocked_reason(native.harness, host, viewer),
                    "note": mode_note(conv, native.harness),
                }
                for native in (addable_agents(agent_store) if self.can_add(conv, viewer) else [])
            ],
            "settings": {"push": settings.push, "base": settings.base},
            "can_manage": self.can_manage(conv, viewer),
            "can_stop_all": self.collaboration and viewer is not None and viewer == owner,
            # Waiting requests asked before this were expired by an admin's rooms switch.
            "requests_expired_before": (
                expired_before.isoformat(timespec="milliseconds") if expired_before else None
            ),
            "folder": stored_folder(conv.labels) if files else None,
        }

    def can_manage(self, conv: Conversation, viewer: str | None) -> bool:
        """Whether *viewer* may change the room's settings: its owner or a manager."""
        if viewer is None:
            return False
        if self.permissions is None:
            return True
        return check_session_access(
            viewer, conv.id, LEVEL_MANAGE, self.permissions, self.store, conversation=conv
        )

    def can_add(self, conv: Conversation, viewer: str | None) -> bool:
        """Whether *viewer* may add an agent, so is offered the kinds; the add route checks too."""
        return viewer is not None and self._still_allowed(viewer, conv.id)

    def room_agents(self, conv: Conversation) -> list[RoomAgent]:
        """The room's default agent, then its members in the order they were added."""
        default = default_agent(conv, self.owner(conv.id), main_lane=self.collaboration)
        return ([default] if default else []) + room_members(conv.labels)

    async def update_settings(
        self, conv: Conversation, *, push: bool | None, base: str | None, clear_base: bool
    ) -> RoomSettings:
        """Change the room's settings; the route has already checked manage access."""
        if base is not None and not valid_base_branch(base):
            raise ZofNeutralError("That isn't a valid branch name.", code=ErrorCode.INVALID_INPUT)
        async with self._member_locks.setdefault(conv.id, asyncio.Lock()):
            fresh = await asyncio.to_thread(self.store.get_conversation, conv.id)
            now = room_settings((fresh or conv).labels)
            settings = RoomSettings(
                push=now.push if push is None else push,
                base=None if clear_base else (base if base is not None else now.base),
            )
            await asyncio.to_thread(
                self.store.set_labels, conv.id, {SETTINGS_LABEL: encode_settings(settings)}
            )
        publish_members_changed(conv.id)
        return settings

    def changed_paths(self, room: str) -> dict[str, list[str]]:
        """What each agent's work changes so far, from its last turn."""
        return dict(self._paths.get(room, {}))

    def conflicts(self, room: str) -> list[dict[str, Any]] | None:
        """The last conflicts found between agents; ``None`` when they couldn't be checked."""
        labels = self.store.get_labels(room, (SETTINGS_LABEL,))
        if not room_settings(labels).push:
            return self._stored_local_conflicts(room)
        if room not in self._conflicts:
            self._conflicts[room] = self._stored_conflicts(room)
        return self._conflicts[room]

    def _last_conflict_event(
        self, room: str, event_type: str = CONFLICTS_EVENT, *, known_only: bool = False
    ) -> dict[str, Any] | None:
        after: str | None = None
        # Newest first; other resource events (change chips) sit between conflict checks.
        for _ in range(20):
            page = self.store.list_items(
                room, order="desc", type="resource_event", limit=100, after=after
            ).data
            for item in page:
                data = item.data
                if (
                    isinstance(data, ResourceEventData)
                    and data.event_type == event_type
                    and isinstance(data.resource, dict)
                    and (
                        isinstance(data.resource.get("pairs"), list)
                        # A local check that couldn't run is kept as unknown.
                        or (
                            event_type == LOCAL_CONFLICTS_EVENT
                            and not known_only
                            and data.resource.get("pairs") is None
                        )
                    )
                ):
                    return data.resource
            if len(page) < 100:
                return None
            after = page[-1].id
        return None

    def _stored_conflicts(self, room: str) -> list[dict[str, Any]] | None:
        """The last checked pairs, if the room's recorded state is still that check."""
        labels = self.store.get_labels(room, (CONFLICTS_LABEL,))
        event = self._last_conflict_event(room)
        if event is None or labels.get(CONFLICTS_LABEL) != _conflict_digest(event["pairs"]):
            return None
        return list(event["pairs"])

    def _stored_local_conflicts(self, room: str) -> list[dict[str, Any]] | None:
        """The last local combined check, read back from the room after a restart."""
        if room not in self._local_conflicts:
            event = self._last_conflict_event(room, LOCAL_CONFLICTS_EVENT)
            pairs = None if event is None else event["pairs"]
            # A check that finished while this read ran keeps its newer answer.
            return self._local_conflicts.setdefault(room, None if pairs is None else list(pairs))
        return self._local_conflicts[room]

    async def _set_local_conflicts(self, room: str, pairs: list[dict[str, Any]] | None) -> None:
        """Keep a changed local check as a resource event; stream it while sharing is off."""
        if await asyncio.to_thread(self._stored_local_conflicts, room) == pairs:
            return
        self._local_conflicts[room] = pairs
        checked_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        item = NewConversationItem(
            response_id=DIRECT_RESPONSE_PREFIX + uuid4().hex,
            type="resource_event",
            data=ResourceEventData(
                event_type=LOCAL_CONFLICTS_EVENT,
                resource_type=CONFLICTS_RESOURCE,
                resource_id=room,
                resource={"pairs": pairs, "checked_at": checked_at},
            ),
        )
        await asyncio.to_thread(self.store.append, room, [item])
        labels = await asyncio.to_thread(self.store.get_labels, room, (SETTINGS_LABEL,))
        if pairs is not None and not room_settings(labels).push:
            publish_conflicts(room, pairs)

    def member_git(self, conv: Conversation, key: str) -> Any:
        """The branch a new member works on, started from the room's base branch if set."""
        from zof_neutral.server.schemas import SessionGitOptions

        return SessionGitOptions(
            branch_name=f"neutral/{conv.id}/{key}", base_branch=room_settings(conv.labels).base
        )

    async def add(
        self,
        conv: Conversation,
        actor: str,
        harness: str,
        model: str | None = None,
        *,
        name: str | None = None,
        agent_store: Any = None,
        app: Any = None,
    ) -> RoomAgent:
        async with self._member_locks.setdefault(conv.id, asyncio.Lock()):
            fresh = await asyncio.to_thread(self.store.get_conversation, conv.id) or conv
            if app is not None:
                refusal = await asyncio.to_thread(self._other_host, app, fresh, actor)
                if refusal is not None:
                    raise ZofNeutralError(refusal, code=ErrorCode.CONFLICT)
                if self.collaboration:
                    from zof_neutral.server.neutral_room_switch import confirm_computer

                    await confirm_computer(self, app, fresh, actor)
            agent = await asyncio.to_thread(
                self._new_agent, fresh, actor, harness, model, name=name, agent_store=agent_store
            )
            if app is not None:
                # Before saving, so a "waking" answer can be retried without a second agent.
                try:
                    await self.room_folder(app, fresh)
                except RetryLater:
                    raise
                except ZofNeutralError:
                    pass  # The room's first turn says why.
            # The room's runner is stopped before the save, so a retry can't add twice.
            first = self.collaboration and app is not None and not has_room_agents(fresh.labels)
            if first:
                from zof_neutral.server.room_direct_writes import room_joining

                # New input is refused while joining; what was already sent lands, then stops.
                with room_joining(fresh.id):
                    await self._wait_for_dispatches(app, fresh.id)
                    await self._stop_room_runner(app, fresh)
                    async with self._sub_agents_closed(app, fresh.id) as stopped:
                        await self._save_first_agent(app, fresh.id, agent)
                # Another replica's dispatch isn't counted here, so stop the runner once more.
                await self._interrupt_room_runner(fresh.id)
                with contextlib.suppress(ZofNeutralError):
                    # One its agent was starting meanwhile, which takes no turns either way.
                    stopped += await self._close_sub_agents(app, fresh.id)
                if stopped:
                    await self.post_zof(fresh.id, sub_agents_stopped(stopped))
            else:
                await asyncio.to_thread(self._save_agent, fresh.id, agent)
            if self.collaboration:
                await self._say_once(conv.id, ISOLATED_LABEL, "1", ISOLATION_NOTICE)
            return agent

    async def _wait_for_dispatches(self, app: Any, room: str) -> None:
        """Wait for messages already on their way to the room's runner; nothing is saved yet."""
        from zof_neutral.server.routes._sessions.orchestration import _dispatch_in_flight
        from zof_neutral.server.startup_inputs import session_inputs

        startup = session_inputs(app)
        # Saved inputs are delivered without the in-flight count, so they are waited on here.
        delivering = getattr(startup, "delivering", None)
        deadline = time.monotonic() + _DISPATCH_DRAIN_S
        while _dispatch_in_flight.get(room, 0) > 0 or (
            delivering is not None and delivering(room)
        ):
            if time.monotonic() > deadline:
                raise RetryLater(DISPATCH_STILL_SENDING)
            await asyncio.sleep(_DISPATCH_POLL_S)

    async def _stop_room_runner(self, app: Any, conv: Conversation) -> None:
        """Stop what the room's own agent took on before it had members: only Land writes now.

        Queued runner messages aren't marked interrupted, so each one cancelled shows as not sent.
        """
        from zof_neutral.server.routes._sessions.helpers import _session_status_from_cache

        if await self._runner(conv.id) is None:
            if _session_status_from_cache(conv.id, conv.live_status) == "running":
                # A turn may still be writing where we can't stop it; joining must wait.
                raise RetryLater(UNREACHABLE)
        elif not await self._interrupt_room_runner(conv.id):
            raise RetryLater(UNREACHABLE)
        await self._drop_saved_inputs(app, conv.id)

    async def _drop_saved_inputs(self, app: Any, session: str) -> None:
        from zof_neutral.server.startup_inputs import session_inputs

        startup = session_inputs(app)
        if startup is not None:
            try:
                await startup.drop_unclaimed(
                    session,
                    lambda _item: True,
                    note_id=f"room_members_{uuid4().hex}",
                    note=unsent_note,
                )
            except Exception:
                # Any input left is refused when delivered, with a visible error.
                _logger.exception("Could not drop the saved inputs of room %s", session)

    @contextlib.asynccontextmanager
    async def _sub_agents_closed(self, app: Any, room: str) -> AsyncIterator[int]:
        """Close the room's sub-agents around its first join; a failed join opens them again."""
        try:
            yield await self._close_sub_agents(app, room)
        except BaseException:
            left = await asyncio.to_thread(self.store.get_conversation, room)
            if left is not None and not has_room_agents(left.labels):
                await self._reopen_sub_agents(room)
            raise

    def _sub_agents(self, room: str) -> list[Conversation]:
        """Every sub-agent under the room's own agent, at any depth."""
        found: dict[str, Conversation] = {}
        parents = [room]
        while parents:
            children = self.store.list_child_conversation_ids_by_parent(parents)
            parents = [each for ids in children.values() for each in ids if each not in found]
            for session in parents:
                conv = self.store.get_conversation(session)
                if conv is not None:
                    found[session] = conv
        return list(found.values())

    async def _close_sub_agents(self, app: Any, room: str) -> int:
        """Stop the sub-agents that work in the room's folder; how many were at work.

        Like the room's agent, each is stopped rather than waited for. What it changed stays.
        """
        from zof_neutral.server.room_direct_writes import room_joining

        working = 0
        for conv in await asyncio.to_thread(self._sub_agents, room):
            if ROOM_SUB_AGENT_LABEL in conv.labels:
                continue
            with room_joining(conv.id):
                await self._wait_for_dispatches(app, conv.id)
                await asyncio.to_thread(
                    self.store.set_labels, conv.id, {ROOM_SUB_AGENT_LABEL: room}
                )
                working += await self._stop_sub_agent(app, conv, room)
        return working

    async def _stop_sub_agent(self, app: Any, conv: Conversation, room: str) -> bool:
        """Stop *conv* and end typing into its terminals; whether it was at work."""
        from zof_neutral.server.routes._sessions.helpers import _session_status_from_cache

        working = _session_status_from_cache(conv.id, conv.live_status) in ("running", "waiting")
        connected = await self._runner(conv.id) is not None
        if working or connected:
            stopped = connected and await self._interrupt_room_runner(conv.id)
            if working and not stopped:
                raise RetryLater(UNREACHABLE)
        if connected:
            await self._close_room_typing(app, conv.id, write_in=room)
        await self._drop_saved_inputs(app, conv.id)
        return working

    async def _reopen_sub_agents(self, room: str) -> None:
        """Let the room's sub-agents work again: it has one agent, as before."""
        for conv in await asyncio.to_thread(self._sub_agents, room):
            if ROOM_SUB_AGENT_LABEL in conv.labels:
                await asyncio.to_thread(self.store.delete_label, conv.id, ROOM_SUB_AGENT_LABEL)
                await self._reopen_room_typing(conv.id)

    async def _save_first_agent(self, app: Any, room: str, agent: RoomAgent) -> None:
        """Save *agent* only once nobody can type into the room's own terminals."""
        saving: asyncio.Future[None] | None = None
        try:
            started = time.monotonic()
            await self._close_room_typing(app, room)
            if time.monotonic() - started > _CLOSE_TO_SAVE_S:
                # The runner may be about to check, and reopen a room that has no agent yet.
                raise RetryLater(UNREACHABLE)
            saving = asyncio.ensure_future(asyncio.to_thread(self._save_agent, room, agent))
            await asyncio.shield(saving)
            if time.monotonic() - started > _CLOSE_TO_SAVE_S and not await self._confirmed(
                app, room, agent
            ):
                saving = None
                raise RetryLater(UNREACHABLE)
        except BaseException:
            saved = False
            if saving is not None:
                # A save already running still lands after a cancel, so its outcome decides.
                with contextlib.suppress(Exception):
                    await saving
                    saved = True
            if not saved:
                await self._reopen_room_typing(room)
            raise

    async def _confirmed(self, app: Any, room: str, agent: RoomAgent) -> bool:
        """Close typing again after a save so slow that the runner may have checked before it.

        ``False`` once the agent is taken back because that failed; if it can't be taken back
        either, the agent stays and so does the error, with typing left closed.
        """
        try:
            await self._close_room_typing(app, room)
        except ZofNeutralError:
            await asyncio.to_thread(self.store.delete_label, room, member_label(agent.key))
            publish_members_changed(room)
            return False
        return True

    async def _close_room_typing(
        self, app: Any, room: str, *, write_in: str | None = None
    ) -> None:
        """End typing by hand into the room's own terminals; an agent joins only once it ended.

        Raises unless the room's runner confirms, so a room never looks closed when it isn't.
        *write_in* is the room to write in instead, when *room* is one of its sub-agents.
        """
        from zof_neutral.server.routes._sessions.helpers import (
            _publish_and_persist_resource_event,
        )

        try:
            answer = await self._runner_call(
                room, "close_typing", {"room": write_in} if write_in else {}
            )
        except Exception as exc:
            _logger.warning("room typing close failed room=%s", room, exc_info=True)
            raise RetryLater(UNREACHABLE) from exc
        if answer is None:
            if await self._runner(room) is None:
                if await self._start_wake(app, room):
                    raise RetryLater(WAKING)
                raise ZofNeutralError(NOT_CONNECTED, code=ErrorCode.CONFLICT)
            raise RetryLater(UNREACHABLE)
        if answer.get("missing_step") is True:
            raise ZofNeutralError(OUTDATED, code=ErrorCode.CONFLICT)
        if answer.get("refused"):
            raise ZofNeutralError(str(answer.get("error")), code=ErrorCode.CONFLICT)
        terminals = answer.get("terminals")
        for terminal in terminals if isinstance(terminals, list) else []:
            if isinstance(terminal, str):
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        _publish_and_persist_resource_event,
                        room,
                        "session.resource.deleted",
                        terminal,
                        "terminal",
                        self.store,
                    )
        if answer.get("closed") is not True:
            raise RetryLater(UNREACHABLE)
        # It answered, so a later sleep starts a new wake.
        self._wakes.pop(room, None)
        self._woke_at.pop(room, None)

    async def _reopen_room_typing(self, room: str) -> None:
        """Let people type in the room's own terminals again: it has no agents.

        If this is lost, the runner finds out by asking (see ``RoomTyping`` there).
        """
        with contextlib.suppress(Exception):
            await self._runner_call(room, "reopen_typing", {})

    async def _interrupt_room_runner(self, room: str) -> bool:
        """Whether the room's own runner took an interrupt; with none, nothing needs stopping."""
        client = await self._runner(room)
        if client is None:
            return True
        try:
            # Short, since the room's member lock is held while it waits.
            response = await client.post(
                f"/v1/sessions/{room}/events", json={"type": "interrupt"}, timeout=5.0
            )
        except Exception:
            _logger.warning("Could not interrupt the runner of room %s", room, exc_info=True)
            return False
        if response.status_code >= 400:
            _logger.warning("Room %s runner refused the interrupt", room)
            return False
        return True

    def _other_host(self, app: Any, conv: Conversation, adder: str) -> str | None:
        """Why *adder*'s agent can't use the room's folder, which is only on the room's host."""
        hosts = getattr(getattr(app, "state", None), "host_store", None)
        if hosts is None or conv.host_id is None:
            return None
        room_host = hosts.get_host(conv.host_id)
        if room_host is None:
            return NOT_CONNECTED
        if room_host.user_id == adder:
            return None
        names = _display_names(self.permissions, [adder, room_host.user_id])
        return other_host_sentence(
            names.get(adder, adder), names.get(room_host.user_id, room_host.user_id)
        )

    async def room_folder(self, app: Any, conv: Conversation) -> str:
        """The git folder the room's agents branch from, resolved once; hold the member lock.

        Never waits on a sleeping runner: it starts the wake and raises :class:`RetryLater`.
        """
        try:
            return await self._resolve_folder(app, conv)
        except ZofNeutralError:
            raise
        except Exception as exc:
            _logger.exception("room folder failed room=%s", conv.id)
            raise RetryLater(UNREACHABLE) from exc

    async def _resolve_folder(self, app: Any, conv: Conversation) -> str:
        fresh = await asyncio.to_thread(self.store.get_conversation, conv.id) or conv
        kept = stored_folder(fresh.labels)
        if kept is not None:
            return kept
        answer = await self._folder_answer(app, conv.id)
        folder = answer.get("folder") if answer is not None else None
        if isinstance(folder, str):
            value = encode_folder(folder)
            await asyncio.to_thread(self.store.set_labels, conv.id, {FOLDER_LABEL: value})
            if answer is not None and answer.get("created") is True:
                await self.post_zof(conv.id, created_notice(room_slug(conv.id)))
            return value
        if answer is not None and answer.get("refused"):
            raise ZofNeutralError(str(answer.get("error")), code=ErrorCode.CONFLICT)
        # An older runner: its worktree create still refuses a folder that isn't git.
        older = answer is not None and answer.get("missing_step") is True
        if fresh.workspace and (older or self._git_backed(fresh)):
            if answer is not None and not older:
                _logger.warning(
                    "room folder step failed, using the room's workspace room=%s status=%s",
                    conv.id,
                    answer.get("status"),
                )
            return fresh.workspace
        raise ZofNeutralError(NOT_CONNECTED, code=ErrorCode.CONFLICT)

    @staticmethod
    def _git_backed(conv: Conversation) -> bool:
        """Whether the room's workspace is known to be git without asking its runner."""
        return conv.git_branch is not None or any(
            agent.session_id is not None for agent in room_members(conv.labels)
        )

    async def _folder_answer(self, app: Any, room: str) -> dict[str, Any] | None:
        """The room runner's folder answer; raises :class:`RetryLater` while it wakes."""
        answer = await self._runner_call(room, "room_folder", {"slug": room_slug(room)})
        if answer is not None or app is None:
            self._wakes.pop(room, None)
            self._woke_at.pop(room, None)
            return answer
        if await self._start_wake(app, room):
            raise RetryLater(WAKING)
        return None

    async def _start_wake(self, app: Any, room: str) -> bool:
        """Whether the room's runner is waking, starting its relaunch without waiting on it."""
        running = self._wakes.get(room)
        if running is not None:
            if not running.done():
                return True
            self._wakes.pop(room)
            # A refused or failed relaunch isn't retried here; the caller says why.
            if (
                running.cancelled()
                or running.exception() is not None
                or running.result() is not True
            ):
                return False
            self._woke_at[room] = time.monotonic()
        woke = self._woke_at.get(room)
        if woke is not None:
            # Relaunching again would replace the runner that is still booting.
            if time.monotonic() - woke < _LAUNCH_TIMEOUT_S:
                return True
            self._woke_at.pop(room)
            return False
        target = await self._relaunchable(app, room)
        if target == "starting":
            return True
        if target is None:
            return False
        task = asyncio.create_task(self._wake(app, room), name=f"neutral-room-wake-{room}")
        task.add_done_callback(_log_wake_failure)
        self._wakes[room] = task
        return True

    async def _has_commit(self, room: str) -> bool | None:
        """Whether the room's repository has a commit; ``None`` when its runner doesn't say."""
        try:
            answer = await self._runner_call(room, "room_folder", {"slug": room_slug(room)})
        except Exception:
            # A garbled answer only loses detail: the reply names both causes, never a 500.
            _logger.warning("room commit check failed room=%s", room, exc_info=True)
            return None
        value = answer.get("has_commit") if isinstance(answer, dict) else None
        return value if isinstance(value, bool) else None

    def _new_agent(
        self,
        conv: Conversation,
        actor: str,
        harness: str,
        model: str | None,
        *,
        name: str | None = None,
        agent_store: Any = None,
    ) -> RoomAgent:
        if harness not in {native.harness for native in addable_agents(agent_store)}:
            raise ZofNeutralError(
                "This agent can't join a room yet.", code=ErrorCode.INVALID_INPUT
            )
        if name is not None:
            name = re.sub(r" +", " ", name.strip(" "))
            if not _AGENT_NAME.fullmatch(name):
                raise ZofNeutralError(
                    "Use up to 24 letters, numbers, spaces or dashes for the name.",
                    code=ErrorCode.INVALID_INPUT,
                )
        if default_agent(conv, None) is None:
            raise ZofNeutralError(
                "Agents can join only a room that runs a coding agent.",
                code=ErrorCode.INVALID_INPUT,
            )
        owner = self.owner(conv.id)
        default = default_agent(conv, owner)
        members = room_members(conv.labels)
        taken = {agent.key for agent in members} | ({default.key} if default else set())
        if model is None and default is not None and default.harness == harness:
            model = conv.model_override
        slug = _name_key(name) if name is not None else ""
        # A name with no usable letter never takes its kind's key, which is a plain agent's tag.
        fallback = _free_key("agent", taken) if name is not None else next_key(harness, taken)
        agent = RoomAgent(
            slug or fallback,
            harness,
            actor,
            None,
            added_at=int(time.time()),
            model=model,
            label=name,
        )
        room = [*([default] if default else []), *members, agent]
        if name is not None and (
            agent.key in taken
            or (slug and _reserved_name(slug))
            # "Claude-2 x" would take "@claude-2 x", and "2" would answer to "@Claude-2".
            or _plain_agent_tag(name.split()[0].lower())
            or _plain_agent_tag(f"{agent.kind_name.split()[0]}-{name}".lower())
            or _tags_clash(room)
            or _takes_tagged_text(name, agent.key, room)
        ):
            raise ZofNeutralError(
                f"Pick another name: {name} is taken.", code=ErrorCode.INVALID_INPUT
            )
        # Its session id comes later; refuse now if the label won't fit with one.
        encode_member(replace(agent, session_id="0" * 36))
        return agent

    def _add(
        self,
        conv: Conversation,
        actor: str,
        harness: str,
        model: str | None,
        *,
        name: str | None = None,
        agent_store: Any = None,
    ) -> RoomAgent:
        agent = self._new_agent(conv, actor, harness, model, name=name, agent_store=agent_store)
        self._save_agent(conv.id, agent)
        return agent

    def _save_agent(self, room: str, agent: RoomAgent) -> None:
        self.store.set_labels(room, {member_label(agent.key): encode_member(agent)})
        publish_members_changed(room)

    async def remove(
        self, app: Any, conv: Conversation, actor: str, key: str, *, announce: bool = False
    ) -> None:
        """*announce* says in the room who removed it; a rolled-back switch stays silent."""
        async with self._member_locks.setdefault(conv.id, asyncio.Lock()):
            fresh = await asyncio.to_thread(self.store.get_conversation, conv.id)
            agent = await self._remove(app, fresh or conv, actor, key)
        if announce:
            names = await asyncio.to_thread(_display_names, self.permissions, [actor])
            await self.post_zof(conv.id, f"{names.get(actor, actor)} removed {agent.name}.")

    async def _remove(self, app: Any, conv: Conversation, actor: str, key: str) -> RoomAgent:
        agent = next((a for a in room_members(conv.labels) if a.key == key), None)
        if agent is None:
            raise ZofNeutralError("That agent isn't in this room.", code=ErrorCode.NOT_FOUND)
        owner = await asyncio.to_thread(self.owner, conv.id)
        if actor not in {agent.added_by, owner}:
            raise ZofNeutralError(
                "Only the person who added this agent or the room's owner can remove it.",
                code=ErrorCode.FORBIDDEN,
            )
        await asyncio.to_thread(self.store.delete_label, conv.id, member_label(key))
        if agent.session_id is not None and await self._genuine(conv.id, agent):
            # Its branch and worktree stay; past replies keep their bylines.
            self._cancel_idle(agent.session_id)
            # Before the stop, so nothing the room sent it starts it again.
            await self._withdraw(app, agent.session_id)
            await self._stop(app, agent)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    self.store.update_conversation, agent.session_id, archived=True
                )
        if self.collaboration:
            left = await asyncio.to_thread(self.store.get_conversation, conv.id)
            if left is not None and not has_room_agents(left.labels):
                await self._reopen_room_typing(conv.id)
                await self._reopen_sub_agents(conv.id)
        publish_members_changed(conv.id)
        return agent

    # -- hidden room context -------------------------------------------------

    async def with_room_context(
        self, conv: Conversation, body: SessionEventInput
    ) -> SessionEventInput:
        """Hold what this agent hasn't seen in its room for the message's delivery.

        The person's message is saved as they wrote it. The context joins it only on
        the way to the harness, as a framework notice no client can author (see
        :func:`take_room_context`).
        """
        room = conv.labels.get(MEMBER_ROOM_LABEL)
        key = conv.labels.get(MEMBER_KEY_LABEL)
        if not room or not key:
            if not room_members(conv.labels):
                return body
            default = default_agent(conv, None)
            if default is None:
                return body
            room, key = conv.id, default.key
        elif not await self._member_of(room, key, conv.id):
            return body
        agent_key = key
        if conv.id == (await asyncio.to_thread(self.store.get_labels, room, (MAIN_LABEL,))).get(
            MAIN_LABEL
        ):
            key = MAIN_SEEN_KEY
        if not isinstance(body.data.get("content"), list):
            return body
        waiting = set(self._waiting_sources.get((room, agent_key), ()))
        context, newest = await asyncio.to_thread(
            lambda: unseen_context(self.store, self.permissions, room, key, waiting=waiting)
        )
        await asyncio.to_thread(mark_seen, self.store, room, key, newest)
        if context is None:
            return body
        stable_id = body.data.get("stable_id")
        if not isinstance(stable_id, str) or not re.fullmatch(r"[0-9a-f]{32}", stable_id):
            stable_id = uuid4().hex
            body = body.model_copy(update={"data": {**body.data, "stable_id": stable_id}})
        _held_context[(conv.id, stable_id)] = context
        while len(_held_context) > _HELD_CONTEXT_MAX:
            _held_context.pop(next(iter(_held_context)))
        return body

    async def watch_default_turn(self, conv: Conversation) -> None:
        """Show the default agent working and post its changes when its turn ends.

        Await this before the message goes to the runner: it records the tree the
        turn starts from.
        """
        if not room_members(conv.labels) or conv.labels.get(MEMBER_ROOM_LABEL):
            return
        agent = default_agent(conv, None)
        if agent is None:
            return
        start = await self.turn_start(conv.id, agent)

        async def watch() -> None:
            cursor = await asyncio.to_thread(self._latest_item, conv.id)
            self._working[(conv.id, agent.key)] = self._working.get((conv.id, agent.key), 0) + 1
            _publish_agent_status(conv.id, agent, "working")
            try:
                await self._wait_turn(conv.id, cursor)
                snap = await self._post_changes(conv.id, agent, start)
                if snap is not None:
                    self.after_turn(conv.id, agent, snap)
            finally:
                left = self._working.get((conv.id, agent.key), 1) - 1
                if left:
                    self._working[(conv.id, agent.key)] = left
                else:
                    self._working.pop((conv.id, agent.key), None)
                    _publish_agent_status(conv.id, agent, "idle")

        task = asyncio.create_task(watch(), name=f"neutral-room-default-{conv.id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # -- accepting a routed message --------------------------------------

    async def accept(
        self,
        request: Any,
        conv: Conversation,
        body: SessionEventInput,
        actor: str,
        turns: list[Turn],
    ) -> dict[str, Any]:
        from zof_neutral.server.routes._sessions.helpers import (
            _build_new_item,
            _publish_input_consumed,
            _stable_id_reuse_is_exact_retry,
            _web_send_stable_id,
        )

        room = conv.id
        if not await asyncio.to_thread(self._still_allowed, actor, room):
            raise ZofNeutralError("You can't send messages in this room", code=ErrorCode.FORBIDDEN)
        source = _web_send_stable_id(body) or uuid4().hex
        response = ROOM_AGENT_RESPONSE_PREFIX + uuid4().hex
        user = _build_new_item(body, response, created_by=actor).model_copy(
            update={"stable_id": source}
        )
        previous = await asyncio.to_thread(self.store.get_item, room, source)
        if previous is not None:
            if previous.response_id.startswith(
                (ROOM_AGENT_RESPONSE_PREFIX, ROOM_REQUEST_RESPONSE_PREFIX)
            ) and _stable_id_reuse_is_exact_retry(previous, user):
                return {"queued": False, "item_id": source}
            raise ZofNeutralError(
                "This message ID already belongs to a different turn", code=ErrorCode.CONFLICT
            )
        owner = await asyncio.to_thread(self.owner, room)
        members = room_members(conv.labels)
        if (
            members
            and self.permissions is not None
            and actor != owner
            and any(map(wants_check, turns))
        ):
            # A check wakes every agent's computer and pushes their combined work.
            names = await asyncio.to_thread(_display_names, self.permissions, [owner or ""])
            who = names.get(owner or "") or "the room's owner"
            raise ZofNeutralError(
                f"Only {who} can ask Zof to test the agents' work together.",
                code=ErrorCode.FORBIDDEN,
            )
        typed = typed_message(body.data.get("content"))
        files = typed[1] if typed else []
        turns, held, rest = self._hold(conv, owner, members, turns, actor)
        items = [user]
        if held is not None:
            if not self.can_decide_requests:
                # Waiting for an answer nobody can give would be a silent dead end.
                raise ZofNeutralError(NEEDS_SIGN_IN, code=ErrorCode.CONFLICT)
            agent, turn = held
            people = [person for person in (actor, agent.added_by) if person is not None]
            names = await asyncio.to_thread(_display_names, self.permissions, people)
            shown = await asyncio.to_thread(self._stored_names, room, files)
            items.append(
                request_item(
                    room,
                    source,
                    agent,
                    turn,
                    typed[0] if typed else "",
                    files,
                    shown,
                    actor,
                    names,
                )
            )
            items[0] = user.model_copy(
                update={"response_id": ROOM_REQUEST_RESPONSE_PREFIX + uuid4().hex}
            )
        default, members = (
            await self.start_agents(request, conv, turns)
            if turns
            else (default_agent(conv, owner, main_lane=self.collaboration), members)
        )
        # Saved together, so a message to someone else's agent never loses its request.
        stored, *asked = await asyncio.to_thread(self.store.append, room, items)
        if not stored.deduplicated:
            _publish_input_consumed(room, stored, cleared_pending_id=source)
            for item in asked:
                _publish_item(room, item)
        if held is not None and rest:
            agents = {a.key: a for a in ([default] if default else []) + members}
            reason = f"{held[0].name} is waiting for an OK"
            await self.post_zof(room, skipped_notice(rest, agents, reason))
        if turns:
            self.run_turns(request.app, room, turns, actor, stored.id, default, members, files)
        else:
            await self._settle_room(room)
        return {"queued": False, "item_id": stored.id}

    def _hold(
        self,
        conv: Conversation,
        owner: str | None,
        members: list[RoomAgent],
        turns: list[Turn],
        actor: str,
    ) -> tuple[list[Turn], tuple[RoomAgent, Turn] | None, list[Turn]]:
        """*turns* that may run now, the first one that needs its agent's adder, and the rest.

        Later steps build on earlier ones, so nothing after a held step runs.
        """
        if not self.collaboration or self.permissions is None:
            # Without accounts there is one person, who added every agent.
            return turns, None, []
        default = default_agent(conv, owner, main_lane=True)
        agents = {agent.key: agent for agent in ([default] if default else []) + members}
        for index, turn in enumerate(turns):
            agent = agents.get(turn.target) if turn.kind == "agent" else None
            if agent is not None and not agent.idle and needs_ok(agent, actor):
                # Agents tagged with it work in their own copies, so only it waits.
                mates = [
                    t
                    for t in turns[index + 1 :]
                    if turn.group
                    and t.group == turn.group
                    and t.kind == "agent"
                    and not _waits_for_ok(agents.get(t.target), actor)
                ]
                rest = [t for t in turns[index + 1 :] if t not in mates]
                return turns[:index] + mates, (agent, turn), rest
        return turns, None, []

    async def start_agents(
        self, request: Any, conv: Conversation, turns: list[Turn]
    ) -> tuple[RoomAgent | None, list[RoomAgent]]:
        """The room's agents, with a session started for each one *turns* needs.

        Members are created here, inside the request, with the person who added each one
        as its owner: it runs on their host with their login.
        """
        room = conv.id
        owner = await asyncio.to_thread(self.owner, room)
        members = room_members(conv.labels)
        for turn in turns:
            if turn.kind != "agent":
                continue
            agent = next((a for a in members if a.key == turn.target), None)
            if agent is not None and agent.session_id is None:
                async with self._member_locks.setdefault(room, asyncio.Lock()):
                    fresh = await asyncio.to_thread(self.store.get_conversation, room)
                    now = next(
                        (
                            a
                            for a in room_members(fresh.labels if fresh else {})
                            if a.key == agent.key
                        ),
                        None,
                    )
                    # Someone else's new agent may have taken its name, and their account.
                    if now is None or (now.added_by, now.added_at) != (
                        agent.added_by,
                        agent.added_at,
                    ):
                        raise ZofNeutralError(
                            f"{agent.name} was removed from this room.", code=ErrorCode.CONFLICT
                        )
                    created = now
                    if now.session_id is None:
                        created = await self._create_member(request, conv, now)
                members = [created if a.key == created.key else a for a in members]
        return await self._main_lane_for(request, conv, owner, turns), members

    def run_turns(
        self,
        app: Any,
        room: str,
        turns: list[Turn],
        actor: str,
        source: str,
        default: RoomAgent | None,
        members: list[RoomAgent],
        files: list[dict[str, Any]],
    ) -> None:
        """Run *turns* in the background, after the turns this room already has."""
        self._queue_turn_sources(room, turns, source)
        task = asyncio.create_task(
            self._run(app, room, turns, actor, source, default, members, files),
            name=f"neutral-room-{room}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _main_lane_for(
        self, request: Any, conv: Conversation, owner: str | None, turns: list[Turn]
    ) -> RoomAgent | None:
        """The default agent for *turns*, its main lane started first if a turn needs it."""
        default = default_agent(conv, owner, main_lane=self.collaboration)
        if (
            not self.collaboration
            or default is None
            # Switched to another agent: its lane is never started again, only kept.
            or default.idle
            or (default.main_lane and await self._lane_usable(conv.id, default))
            or not any(turn.kind == "agent" and turn.target == default.key for turn in turns)
        ):
            return default
        async with self._member_locks.setdefault(conv.id, asyncio.Lock()):
            fresh = await asyncio.to_thread(self.store.get_conversation, conv.id) or conv
            now = default_agent(fresh, owner, main_lane=True)
            if now is None or (now.main_lane and await self._lane_usable(conv.id, now)):
                return now
            if now.main_lane:
                # Deleted, archived or no longer the owner's: start a new one, not fail every turn.
                _logger.warning("room main lane replaced room=%s lane=%s", conv.id, now.session_id)
                await asyncio.to_thread(self.store.delete_label, conv.id, MAIN_LABEL)
                await self._retire_lane(conv.id, now)
            return await self._create_main_lane(request, fresh)

    async def _retire_lane(self, room: str, lane: RoomAgent) -> None:
        """Archive a replaced lane, only if it still says it is this room's: never another's."""
        assert lane.session_id is not None
        try:
            labels = await asyncio.to_thread(
                self.store.get_labels, lane.session_id, (MEMBER_ROOM_LABEL,)
            )
            if labels.get(MEMBER_ROOM_LABEL) == room:
                await asyncio.to_thread(
                    self.store.update_conversation, lane.session_id, archived=True
                )
        except Exception:
            _logger.warning(
                "could not archive a replaced main lane %s", lane.session_id, exc_info=True
            )

    async def _lane_usable(self, room: str, lane: RoomAgent) -> bool:
        """Whether the main lane still exists, isn't archived and is still the owner's."""
        assert lane.session_id is not None
        conv = await asyncio.to_thread(self.store.get_conversation, lane.session_id, label_keys=())
        return conv is not None and not conv.archived and await self._genuine(room, lane)

    async def _create_main_lane(self, request: Any, conv: Conversation) -> RoomAgent:
        """Start the default agent's own session, as the room's owner, in the room folder.

        Not a member: it gets no member label, so it is never listed or merged twice.
        """
        owner = await asyncio.to_thread(self.owner, conv.id)
        default = default_agent(conv, owner)
        if default is None or owner is None:
            raise ZofNeutralError("This room has no owner.", code=ErrorCode.CONFLICT)
        # The room's composer shows the room's mode, so its own agent runs in exactly that one.
        session = await self._create_session(
            request, conv, replace(default, model=conv.model_override), exact_mode=True
        )
        from zof_neutral.server.neutral_room_carry import CARRY_LABEL

        # The first lane takes the edits its agent made in the room folder before (see carry).
        first = {} if MAIN_LABEL in conv.labels else {CARRY_LABEL: session}
        await self._label_new_session(session, conv.id, {MAIN_LABEL: session, **first})
        # Its first turn gets the room's last messages.
        await asyncio.to_thread(
            self.store.delete_label, conv.id, SEEN_LABEL_PREFIX + MAIN_SEEN_KEY
        )
        publish_members_changed(conv.id)
        return replace(default, session_id=session, main_lane=True)

    async def _create_member(
        self,
        request: Any,
        conv: Conversation,
        agent: RoomAgent,
        *,
        git: Any = None,
        workspace: str | None = None,
    ) -> RoomAgent:
        adder = agent.added_by
        if adder is None:
            raise ZofNeutralError("This agent has no owner.", code=ErrorCode.CONFLICT)
        session = await self._create_session(request, conv, agent, git=git, workspace=workspace)
        created = replace(agent, added_by=adder, session_id=session)
        await self._label_new_session(
            session, conv.id, {member_label(agent.key): encode_member(created)}
        )
        publish_members_changed(conv.id)
        return created

    async def _label_new_session(self, session: str, target: str, labels: dict[str, str]) -> None:
        """Write labels for a session just made; archive it if they fail, so it isn't orphaned."""
        try:
            await asyncio.to_thread(self.store.set_labels, target, labels)
        except BaseException:
            # Cancellation too: a session nothing points at would be orphaned.
            with contextlib.suppress(Exception):
                await asyncio.to_thread(self.store.update_conversation, session, archived=True)
            raise

    async def _create_session(
        self,
        request: Any,
        conv: Conversation,
        agent: RoomAgent,
        *,
        git: Any = None,
        workspace: str | None = None,
        exact_mode: bool = False,
    ) -> str:
        """Start *agent*'s session as its adder, in a worktree of the room folder; its id.

        A hand-off passes *git* and *workspace* to bind the source agent's own worktree. It
        starts in the room's mode, never a looser one (see :func:`member_start`).
        """
        from zof_neutral.server.neutral_room_mode import member_start
        from zof_neutral.server.schemas import SessionCreateRequest
        from zof_neutral.stores.host_store import host_is_live

        app = request.app
        adder = agent.added_by
        if adder is None:
            raise ZofNeutralError("This agent has no owner.", code=ErrorCode.CONFLICT)
        agents = getattr(app.state, "agent_store", None)
        registered = agents.get_by_name(agent.agent_name) if agents is not None else None
        native = native_coding_agent_for_harness(agent.harness)
        if registered is None or native is None:
            raise ZofNeutralError(
                f"{agent.name} isn't available on this server.", code=ErrorCode.NOT_FOUND
            )
        hosts = getattr(app.state, "host_store", None)
        host_id = None
        if hosts is not None:
            refusal = self._other_host(app, conv, adder)
            if refusal is not None:
                raise ZofNeutralError(refusal, code=ErrorCode.CONFLICT)
            room_host = hosts.get_host(conv.host_id) if conv.host_id else None
            if room_host is not None:
                # The room's folder is only on its own host.
                host_id = room_host.host_id if host_is_live(room_host) else None
            else:
                live = [host for host in hosts.list_hosts(adder) if host_is_live(host)]
                host_id = live[0].host_id if live else None
        if host_id is None or not conv.workspace:
            name = _display_names(self.permissions, [adder]).get(adder, adder)
            raise ZofNeutralError(
                f"{agent.name} runs on {name}'s computer, which isn't connected right now.",
                code=ErrorCode.CONFLICT,
            )
        create = getattr(app.state, "session_create", None)
        if create is None:
            raise ZofNeutralError("Agents can't be started here.", code=ErrorCode.CONFLICT)
        folder = workspace or await self.room_folder(app, conv)
        launch_args, mode_labels = member_start(conv, agent.harness, exact=exact_mode)
        body = SessionCreateRequest(
            agent_id=registered.id,
            title=f"{agent.name} in {conv.title or 'a room'}",
            host_id=host_id,
            workspace=folder,
            git=git or self.member_git(conv, agent.key),
            model_override=agent.model,
            labels=dict(native.presentation_labels),
            terminal_launch_args=launch_args,
        )
        try:
            session = await create(request, adder, body)
        except ZofNeutralError as exc:
            base = room_settings(conv.labels).base
            has_commit = (
                await self._has_commit(conv.id) if blames_base(exc.message, base) else None
            )
            sentence = worktree_sentence(exc.message, agent.name, base, has_commit)
            if sentence is None:
                raise
            raise ZofNeutralError(sentence, code=ErrorCode.CONFLICT) from exc
        # Server-owned: clients can't set neutral.* labels.
        labels = {MEMBER_ROOM_LABEL: conv.id, MEMBER_KEY_LABEL: agent.key, **mode_labels}
        labels.update(await asyncio.to_thread(self._room_apps_for, conv, adder))
        await self._label_new_session(str(session.id), session.id, labels)
        return str(session.id)

    def _room_apps_for(self, conv: Conversation, adder: str) -> dict[str, str]:
        """The room's connected-app choice for an agent its owner adds; none for anyone else.

        Blocking: reads the room's grants.
        """
        from zof_neutral.stores.mcp_selection import FACTORY_MCP_SELECTION, MCP_SELECTION_PREFIX

        owner = self.owner(conv.id) if self.permissions is not None else adder
        if owner != adder:
            return {}
        room = self.store.get_conversation(conv.id) or conv
        return {
            key: value
            for key, value in room.labels.items()
            if key.startswith(MCP_SELECTION_PREFIX) and key != FACTORY_MCP_SELECTION
        }

    # -- running turns ----------------------------------------------------

    async def _run(
        self,
        app: Any,
        room: str,
        turns: list[Turn],
        actor: str,
        source: str,
        default: RoomAgent | None,
        members: list[RoomAgent],
        files: list[dict[str, Any]] | None = None,
    ) -> None:
        was_on = self.collaboration
        self.lanes.wait(room, turns)
        # Taken before the first await, so messages keep their order for each agent.
        place = _TurnPlace(
            self._turn_order, room, turns, [*([default] if default else []), *members]
        )
        try:
            await self._run_turns(
                app,
                room,
                turns,
                actor,
                source,
                default,
                members,
                files or [],
                was_on=was_on,
                place=place,
            )
        finally:
            place.close()
            for turn in turns:
                self._release_turn_source(room, turn.target, source)
            self.lanes.done(room, turns)
            await self._settle_room(room)

    def _queue_turn_sources(self, room: str, turns: list[Turn], source: str) -> None:
        for target in {turn.target for turn in turns if turn.kind == "agent"}:
            self._waiting_sources.setdefault((room, target), set()).add(source)

    def _release_turn_source(self, room: str, key: str, source: str) -> None:
        waiting = self._waiting_sources.get((room, key))
        if waiting is None:
            return
        waiting.discard(source)
        if not waiting:
            del self._waiting_sources[(room, key)]

    async def _settle_room(self, room: str) -> None:
        """Tell browsers the routed message is done, unless the room's own agent is busy."""
        from zof_neutral.server.routes._sessions.helpers import _session_status_from_cache

        if any(waiting == room for waiting, _key in self._turn_order):
            return
        conv = await asyncio.to_thread(self.store.get_conversation, room, label_keys=())
        if conv is None or _session_status_from_cache(room, conv.live_status) == "running":
            return
        # Stream only: the room's own status cache stays the runner's.
        session_stream.publish(
            room, {"type": "session.status", "conversation_id": room, "status": "idle"}
        )

    async def _run_turns(
        self,
        app: Any,
        room: str,
        turns: list[Turn],
        actor: str,
        source: str,
        default: RoomAgent | None,
        members: list[RoomAgent],
        files: list[dict[str, Any]] | None = None,
        *,
        was_on: bool = False,
        place: _TurnPlace | None = None,
    ) -> None:
        from zof_neutral.zof.copilot_client import load_settings

        agents = {agent.key: agent for agent in ([default] if default else []) + members}

        skipped: set[int] = set()

        async def skip(rest: list[Turn], reason: str) -> None:
            # Agents tagged together share what follows them; say once that it won't run.
            if rest and id(rest) not in skipped:
                skipped.add(id(rest))
                await self.post_zof(room, skipped_notice(rest, agents, reason))

        async def step(index: int, turn: Turn, rest: list[Turn]) -> bool:
            """Run one step; whether the message goes on. *rest* is what follows it."""
            self.lanes.next(room, turns, turn)
            try:
                if not await asyncio.to_thread(self._still_allowed, actor, room):
                    return False
                if was_on and not self.collaboration:
                    # A step already running finishes; the rest don't start.
                    reason = "rooms were turned off on this server"
                    await self.post_zof(room, skipped_notice([turn, *rest], agents, reason))
                    return False
                handed = agents.get(turn.target) if turn.kind == "agent" else None
                if handed is not None and handed.idle:
                    await self.post_zof(room, _handed_off_notice(handed, agents))
                    await skip(rest, f"{handed.name} handed its work on")
                    return False
                if turn.kind == "agent" and turn.target in agents:
                    self._release_turn_source(room, turn.target, source)
                    stopped = await self.agent_turn(
                        app, room, agents[turn.target], turn.text, actor, files
                    )
                    if stopped is not None:
                        # Later steps build on this one, so they don't run on top of it.
                        await skip(rest, stopped)
                        return False
                elif turn.kind == "zof" and wants_check(turn) and members:
                    await self.combined_check(app, room, agents.values())
                elif turn.kind == "zof" and load_settings() is None:
                    await self.post_zof(room, ZOF_NOT_CONNECTED)
                    if index == 0 and rest:
                        # Nobody may mistake an agent's reply for the answer Zof didn't give.
                        await skip(rest, "Zof isn't connected in this room")
                        return False
                elif turn.kind == "zof":
                    await self._zof_advice(room, actor, turn.text, source)
                else:
                    from zof_neutral.server.zof_speaker import absent_agent_notice

                    await self.post_zof(room, absent_agent_notice(turn.target))
            except Exception:
                _logger.exception("room turn failed room=%s kind=%s", room, turn.kind)
                await self.post_zof(
                    room,
                    "Something went wrong running this step. The rest of the message was not run.",
                )
                return False
            return True

        index = 0
        while index < len(turns):
            # Agents tagged together each work in their own copy, so they start at once.
            together = [index]
            while (
                turns[index].group
                and together[-1] + 1 < len(turns)
                and turns[together[-1] + 1].group == turns[index].group
            ):
                together.append(together[-1] + 1)
            rest = turns[together[-1] + 1 :]
            if place is not None:
                for at in together:
                    await place.wait(at)
            # Zof and absent agents in the group go after its agents, as their work is what
            # a check reads.
            agents_now = [at for at in together if turns[at].kind == "agent"]
            after = [at for at in together if turns[at].kind != "agent"]
            following = [turns[at] for at in after] + rest
            went_on = await asyncio.gather(*(step(at, turns[at], following) for at in agents_now))
            if not all(went_on):
                return
            for number, at in enumerate(after):
                if not await step(at, turns[at], following[number + 1 :]):
                    return
            if place is not None:
                for at in together:
                    place.done(at)
            index = together[-1] + 1

    async def _member_of(self, room: str, key: str, session: str) -> bool:
        """Whether *room* lists *session* as its agent *key*, and its adder may still edit."""
        return await self._listed(room, key, session) is not None

    async def _listed(self, room: str, key: str, session: str) -> RoomAgent | None:
        """Agent *key* as *room* lists it now, if it is *session* and its adder may still edit."""
        conv = await asyncio.to_thread(self.store.get_conversation, room)
        if conv is None:
            return None
        agents = room_members(conv.labels)
        if self.collaboration and conv.labels.get(MAIN_LABEL) == session:
            owner = await asyncio.to_thread(self.owner, room)
            agents = [a for a in [default_agent(conv, owner, main_lane=True)] if a is not None]
        agent = next((a for a in agents if a.key == key), None)
        if (
            agent is None
            or agent.session_id != session
            or agent.added_by is None
            or not await asyncio.to_thread(self._still_allowed, agent.added_by, room)
        ):
            return None
        return agent

    async def _genuine(self, room: str, agent: RoomAgent) -> bool:
        """Whether *agent*'s session points back to *room* and belongs to its adder."""
        if agent.session_id is None or agent.added_by is None:
            return False
        labels = await asyncio.to_thread(
            self.store.get_labels, agent.session_id, (MEMBER_ROOM_LABEL, MEMBER_KEY_LABEL)
        )
        if labels.get(MEMBER_ROOM_LABEL) != room or labels.get(MEMBER_KEY_LABEL) != agent.key:
            return False
        if agent.main_lane:
            main = await asyncio.to_thread(self.store.get_labels, room, (MAIN_LABEL,))
            if main.get(MAIN_LABEL) != agent.session_id:
                return False
        if self.permissions is None:
            return True
        return await asyncio.to_thread(self.owner, agent.session_id) == agent.added_by

    def _still_allowed(self, actor: str, room: str) -> bool:
        conv = self.store.get_conversation(room, label_keys=())
        if conv is None or conv.archived:
            return False
        if self.permissions is None:
            return True
        return check_session_access(
            actor, room, LEVEL_EDIT, self.permissions, self.store, conversation=conv
        )

    async def _withdraw(self, app: Any, session: str) -> None:
        """Drop what a removed agent was sent and hasn't taken yet."""
        from zof_neutral.server.startup_inputs import session_inputs

        startup = session_inputs(app)
        if startup is None:
            return
        try:
            await startup.drop_unclaimed(
                session,
                lambda _item: True,
                note_id=f"room_removed_{uuid4().hex}",
                note=lambda _count: REMOVED_NOTE,
            )
        except Exception:
            # Its session is stopped and archived next, so nothing left there runs by itself.
            _logger.exception("Could not drop the saved inputs of removed agent %s", session)

    async def _left_room(self, room: str, agent: RoomAgent, *, ran: bool = False) -> str | None:
        """Why *agent* takes no turn here: it was removed or handed off. ``None`` if it may.

        :param ran: Its turn ended. A hand-off waits for that, so its reply still counts.
        """
        own_session = not agent.default or agent.main_lane
        if not self.collaboration or not own_session:
            return None
        now = await self._listed(room, agent.key, agent.session_id or "")
        if now is None:
            return f"{agent.name} isn't in this room anymore"
        return f"{agent.name} handed its work on" if now.idle and not ran else None

    async def _stopped_if_left(
        self, app: Any, room: str, agent: RoomAgent, *, ran: bool = False
    ) -> str | None:
        """Stop a turn already under way if *agent* left the room, maybe on another server."""
        left = await self._left_room(room, agent, ran=ran)
        if left is None:
            return None
        # The server that removed it may not reach its computer; this one gave it the turn.
        stopped = await self._stop(app, agent)
        what = (
            "so its turn was stopped"
            if stopped
            else "but its turn couldn't be stopped. Stop it on its computer"
        )
        await self.post_zof(room, f"{left}, {what}.")
        return left

    async def agent_turn(
        self,
        app: Any,
        room: str,
        agent: RoomAgent,
        text: str,
        actor: str,
        files: list[dict[str, Any]] | None = None,
    ) -> str | None:
        """Run *agent*'s turn; ``None`` when it finished, else why it didn't, for a sentence.

        The reason reads after "because", as in "Claude Code's turn failed".
        """
        from zof_neutral.server.routes._sessions.common import _LAST_TASK_ERROR_AT_LABEL_KEY
        from zof_neutral.server.startup_inputs import session_inputs

        if agent.session_id is None:
            raise ZofNeutralError(f"{agent.name} has no session", code=ErrorCode.CONFLICT)
        own_session = not agent.default or agent.main_lane
        if own_session:
            # It runs as its adder, so both the session and the adder's access must hold.
            if not await self._genuine(room, agent) or not await asyncio.to_thread(
                self._still_allowed, agent.added_by or "", room
            ):
                await self.post_zof(
                    room,
                    f"{agent.name} can't take this turn: the person who added it no longer "
                    "has access to this room.",
                )
                return f"{agent.name} couldn't take its turn"
            # Before anything touches its copy; asked again when the turn is handed over.
            if (left := await self._left_room(room, agent)) is not None:
                await self.post_zof(room, f"{left}, so this didn't run.")
                return left
        session = agent.session_id
        self._cancel_idle(session)
        self._working[(room, agent.key)] = self._working.get((room, agent.key), 0) + 1
        _publish_agent_status(room, agent, "working")
        pending: str | None = None
        try:
            # Marked working first, so an undo that hasn't started yet refuses instead.
            async with self.copy_lock(room, agent.key):
                pass
            if own_session and self.collaboration and not await self._catch_up(app, room, agent):
                return f"{agent.name} couldn't start from the landed work"
            if agent.main_lane and self.collaboration:
                from zof_neutral.server.neutral_room_carry import carry_into_lane

                await carry_into_lane(self, app, room, agent)
            if own_session and (refused := await self.follow_room_mode(app, room, agent)):
                await self.post_zof(room, f"{agent.name} didn't start: {refused}")
                return f"{agent.name} didn't start"
            own = await asyncio.to_thread(self.store.get_conversation, session, label_keys=())
            self.lanes.start(room, agent, own.workspace if own else None)
            cursor = await asyncio.to_thread(self._latest_item, session)
            failed_before = await asyncio.to_thread(
                self.store.get_labels, session, (_LAST_TASK_ERROR_AT_LABEL_KEY,)
            )
            before = await self.turn_start(room, agent)
            startup = session_inputs(app)
            if startup is None:
                raise ZofNeutralError("Messages can't be delivered here.", code=ErrorCode.CONFLICT)
            shared = await asyncio.to_thread(self._share_files, room, session, files or [])
            event = SessionEventInput(
                type="message",
                data={"role": "user", "content": [*shared, *_text_block(text)]},
            )
            # The room's own session gets the turn as the person who sent it; a member
            # runs as the person who added it, and the main lane as the room's owner.
            sender = agent.added_by if own_session else actor
            # Removing or handing off holds the same lock, so it stops this here or drops it.
            async with self._member_locks.setdefault(room, asyncio.Lock()):
                if (left := await self._left_room(room, agent)) is not None:
                    await self.post_zof(room, f"{left}, so this didn't run.")
                    return left
                sent = await startup.enqueue(
                    session, event, user_id=sender, headers=Headers({}), first=False
                )
            if own_session:
                pending = _turn_record(
                    cursor, sent.id, before, failed_before.get(_LAST_TASK_ERROR_AT_LABEL_KEY)
                )
                await asyncio.to_thread(
                    self.store.set_labels, room, {TURN_LABEL_PREFIX + agent.key: pending}
                )
            # A member made a moment ago has no runner yet; its input waits for one.
            deadline = time.monotonic() + _LAUNCH_TIMEOUT_S
            woken = False
            while True:
                # Under that lock too, so a removal already asked for goes first.
                async with self._member_locks.setdefault(room, asyncio.Lock()):
                    if (left := await self._left_room(room, agent)) is not None:
                        # Another server may have removed it without seeing what was saved here.
                        await self._withdraw(app, session)
                        # Its own computer's worker may have taken the turn since the last look.
                        await self._stop(app, agent)
                        await self.post_zof(room, f"{left}, so this didn't run.")
                        return left
                    if await startup.deliver_pending(app, session):
                        break
                if not woken:
                    woken = True
                    refused = await self._wake(app, session)
                    if isinstance(refused, str):
                        await self.post_zof(room, f"{agent.name} didn't start: {refused}")
                        return f"{agent.name} didn't start"
                if time.monotonic() > deadline:
                    await self.post_zof(
                        room, f"{agent.name} didn't start. Check that its computer is online."
                    )
                    return f"{agent.name} didn't start"
                await asyncio.sleep(1)
            if (left := await self._stopped_if_left(app, room, agent)) is not None:
                return left
            items = await self._wait_turn(session, cursor, sent.id)
            if (left := await self._stopped_if_left(app, room, agent, ran=True)) is not None:
                # What it did until then stays in its own session.
                return left
            if items is None:
                await self.post_zof(
                    room,
                    f"{agent.name} is still working after {_TURN_TIMEOUT_S // 60} minutes. "
                    "Its reply will stay in its own session.",
                )
                return f"{agent.name} is still working"
            lane = self.lanes.running(session)
            stopped_by = lane.stopped_by if lane else None
            # A Stop can arrive as the reply does, or not reach the agent: never drop a reply.
            if own_session and stopped_by is None:
                failure = await self._failure_labels(session, failed_before)
                await self._mirror_reply(
                    room,
                    agent,
                    items,
                    turn_error(items, failure),
                    turn=sent.id,
                )
            elif own_session and _replied(items):
                await self._mirror_reply(room, agent, items, None, turn=sent.id)
            if stopped_by is not None:
                await self.post_zof(room, await self._stopped_notice(agent, stopped_by))
            snap = await self._post_changes(
                room, agent, before, turn=sent.id if own_session else None
            )
            # Shared once: by whichever server removes the turn's record, here or a recovery.
            won = pending is None or await asyncio.to_thread(
                self._forget_turn, room, agent.key, pending
            )
            pending = None
            if snap is not None and won:
                self.after_turn(room, agent, snap)
            if stopped_by is not None:
                return f"{agent.name} was stopped"
            if await self._failure_labels(session, failed_before):
                return f"{agent.name}'s turn failed"
            return None
        except asyncio.CancelledError:
            # The server is stopping: the turn goes on, and recover_turns finishes it later.
            pending = None
            raise
        finally:
            self.lanes.end(session)
            if pending is not None:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        self.store.replace_label_if,
                        room,
                        TURN_LABEL_PREFIX + agent.key,
                        expected=pending,
                        value=None,
                    )
            left = self._working.get((room, agent.key), 1) - 1
            if left:
                self._working[(room, agent.key)] = left
            else:
                self._working.pop((room, agent.key), None)
                _publish_agent_status(room, agent, "idle")
            if own_session:
                self._schedule_idle_stop(app, room, agent)

    async def _stopped_notice(self, agent: RoomAgent, by: str) -> str:
        names = await asyncio.to_thread(_display_names, self.permissions, [by])
        return f"{names.get(by, 'Someone')} stopped {agent.name}. Its work so far is kept."

    def copy_lock(self, room: str, key: str) -> asyncio.Lock:
        return self._copy_locks.setdefault((room, key), asyncio.Lock())

    def _last_landed(self, room: str) -> tuple[str, str] | None:
        """The newest Land in *room* as ``(branch, commit)``; no label means nothing landed."""
        value = self.store.get_labels(room, (LANDED_LABEL,)).get(LANDED_LABEL)
        if not value:
            return None
        branch, _, commit = value.rpartition("@")
        return branch, commit

    def _agent_busy(self, session: str) -> Literal["running", "unknown"] | None:
        """Whether the agent may still be changing its tree; an unreadable status counts."""
        from zof_neutral.server.routes._sessions.helpers import _session_status_from_cache

        try:
            conv = self.store.get_conversation(session, label_keys=())
            if conv is None:
                return "unknown"
            # A turn that outlasted the wait, or one started in the agent's own session.
            if _session_status_from_cache(session, conv.live_status) == "running":
                return "running"
            return "running" if self.store.sessions_with_pending_inputs([session]) else None
        except Exception:
            _logger.warning("room agent status unreadable session=%s", session, exc_info=True)
            return "unknown"

    async def _catch_up(self, app: Any, room: str, agent: RoomAgent) -> bool:
        """Move *agent* onto the newest landed work before its turn; ``False`` stops the turn.

        Anything short of a clean rebase, an offline or older runner included, says why.
        """
        assert agent.session_id is not None
        landed = await asyncio.to_thread(self._last_landed, room)
        if landed is None:
            return True
        found, commit = landed
        if not _COMMIT.fullmatch(commit):
            await self.post_zof(
                room, f"{agent.name} didn't start: Zof couldn't read the last Land."
            )
            return False
        # The branch only names the work in sentences; the commit is what the agent moves onto.
        branch = found if _BASE_BRANCH.fullmatch(found) else "the room branch"
        done = await asyncio.to_thread(self.store.get_labels, agent.session_id, (REBASED_LABEL,))
        if done.get(REBASED_LABEL) == commit:
            return True
        busy = await asyncio.to_thread(self._agent_busy, agent.session_id)
        if busy is not None:
            reason = (
                "it's still working on an earlier turn"
                if busy == "running"
                else "Zof couldn't tell whether it's still working on an earlier turn"
            )
            await self.post_zof(
                room,
                f"{agent.name} didn't start: {reason}, so Zof didn't move it onto the landed "
                "work. Send the message again when it's done.",
            )
            return False
        # The commit, not the branch name: the branch may move again before the runner reads it.
        payload = {"onto": commit, "ref": f"refs/neutral/{room}/{agent.key}"}
        answer = await self._runner_call(agent.session_id, "rebase_onto", payload)
        if answer is None:
            woke = await self._wake(app, agent.session_id)
            if isinstance(woke, str):
                await self.post_zof(room, f"{agent.name} didn't start: {woke}")
                return False
            deadline = time.monotonic() + _LAUNCH_TIMEOUT_S
            while woke and answer is None and time.monotonic() <= deadline:
                await asyncio.sleep(1)
                answer = await self._runner_call(agent.session_id, "rebase_onto", payload)
        if answer is not None and answer.get("rebased") is True and not answer.get("conflicts"):
            await asyncio.to_thread(
                self.store.set_labels, agent.session_id, {REBASED_LABEL: commit}
            )
            return True
        text, without_files = _catch_up_refusal(agent.name, branch, answer)
        if without_files is None:
            await self.post_zof(room, text)
        else:
            await self.post_zof(room, text, without_files=without_files)
        return False

    def _stored_names(self, room: str, files: list[dict[str, Any]]) -> list[str]:
        """Each file's name as it was uploaded, which the message can't misstate."""
        if self.file_store is None:
            return []
        found = [self.file_store.get(block["file_id"], session_id=room) for block in files]
        # An agent gets only the files that are stored, so only those are shown.
        return [file.filename for file in found if file is not None]

    def _share_files(
        self, room: str, session: str, files: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """The message's file blocks, pointing at copies the agent's session may read.

        A member reads only its own session's files, so each upload gets a row there
        that shares the room's bytes, as a fork's copy does. The copy's ID comes from
        the pair, so sending the turn again reuses it.
        """
        if self.file_store is None:
            return []
        shared = []
        for block in files:
            source = self.file_store.get(block["file_id"], session_id=room)
            if source is None:
                continue
            own = session == room
            file_id = (
                source.id
                if own
                else hashlib.sha256(f"{session}:{source.id}".encode()).hexdigest()[:32]
            )
            if not own and self.file_store.get(file_id, session_id=session) is None:
                self.file_store.create(
                    filename=source.filename,
                    bytes=source.bytes,
                    content_type=source.content_type,
                    session_id=session,
                    file_id=file_id,
                    blob_key=source.blob_key or source.id,
                    source_metadata=source.source_metadata,
                )
            # Never the block as it was sent: the card names the stored file only.
            shared.append({"type": block["type"], "file_id": file_id, "filename": source.filename})
        return shared

    async def _wake(self, app: Any, session: str) -> bool | str:
        """Relaunch a stopped agent's runner on its host.

        ``True`` when it relaunched, ``False`` when there was nothing to relaunch, and
        the host's reason when it refused. A member stopped when idle, or whose host
        restarted, keeps a binding to a runner that is gone, and its saved input waits
        for that runner forever. A session whose startup is pending is still starting,
        and a runner that is up is left alone, so waking twice relaunches once. The
        last-seen stamp can't tell them apart: a clean tunnel close, as on a host
        restart, clears it too.
        """
        from zof_neutral.server.routes._sessions.helpers import _launch_runner_on_host

        target = await self._relaunchable(app, session)
        if not isinstance(target, tuple):
            return False
        conv, hosts, connection = target
        attempt = await _launch_runner_on_host(conv, self.store, hosts, connection)
        if attempt.error_code is not None:
            _logger.warning(
                "room agent relaunch refused session=%s code=%s", session, attempt.error_code
            )
            return attempt.error or "its computer refused to start it."
        return True

    async def _relaunchable(
        self, app: Any, session: str
    ) -> tuple[Conversation, Any, Any] | Literal["starting"] | None:
        """What :meth:`_wake` would relaunch; ``"starting"`` while startup is pending.

        Never an agent that handed its work on: its worktree is its successor's now.
        """
        conv = await asyncio.to_thread(
            self.store.get_conversation, session, label_keys=(STARTUP_LABEL, HANDED_OFF_LABEL)
        )
        state = getattr(app, "state", None)
        hosts = getattr(state, "host_registry", None)
        tunnels = getattr(state, "tunnel_registry", None)
        if (
            conv is None
            or conv.archived
            or HANDED_OFF_LABEL in conv.labels
            or conv.host_id is None
            or hosts is None
            or (conv.runner_id is not None and tunnels is not None and tunnels.get(conv.runner_id))
        ):
            return None
        if conv.labels.get(STARTUP_LABEL) == "pending":
            return "starting"
        connection = hosts.get(conv.host_id)
        return None if connection is None else (conv, hosts, connection)

    def _latest_item(self, session: str) -> str | None:
        rows = self.store.list_items(session, order="desc", limit=1).data
        return rows[0].id if rows else None

    async def _wait_turn(
        self, session: str, cursor: str | None, sent: str | None = None
    ) -> list[ConversationItem] | None:
        """The turn's items once it settles, or ``None`` when it outlasts the timeout."""
        from zof_neutral.server.routes._sessions.helpers import _session_status_from_cache

        deadline = time.monotonic() + _TURN_TIMEOUT_S
        settled = 0
        failed = False
        while time.monotonic() < deadline:
            await asyncio.sleep(_TURN_POLL_S)
            conv = await asyncio.to_thread(self.store.get_conversation, session, label_keys=())
            if conv is None or conv.archived:
                return []
            status = _session_status_from_cache(session, conv.live_status)
            items = await asyncio.to_thread(
                lambda: self.store.list_items(session, after=cursor, order="asc", limit=500).data
            )
            self.lanes.note(session, items)
            pending = any(
                item.response_id == PENDING_INPUT_RESPONSE_ID or item.status == "in_progress"
                for item in items
            )
            lane = self.lanes.running(session)
            stopped = lane is not None and lane.stopped_by is not None
            if sent is not None and not pending:
                # Saved inputs aren't listed until the agent takes them.
                held = await asyncio.to_thread(self.store.get_item, session, sent)
                # A Stop can end the turn before the agent echoes the input; once the agent
                # is idle that input waits only for a receipt timeout, not for the agent.
                pending = (
                    held is not None
                    and held.response_id == PENDING_INPUT_RESPONSE_ID
                    and held.status != "failed"
                    and not (stopped and held.status == "incomplete")
                )
            replied = any(
                isinstance(item.data, MessageData) and item.data.role == "assistant"
                for item in items
            )
            if status == "running" or pending:
                settled = 0
                continue
            if status == "failed":
                # The status can land before the error that explains it.
                if failed:
                    return items
                failed = True
                continue
            settled += 1
            # Two quiet polls after a reply or a Stop; a turn that ends without text waits longer.
            if ((replied or stopped) and settled >= 2) or settled >= 10:
                return items
        return None

    async def _failure_labels(self, session: str, before: Mapping[str, str]) -> dict[str, str]:
        """The session's failure labels when its last turn set them, else none."""
        from zof_neutral.server.routes._sessions.common import _LAST_TASK_ERROR_AT_LABEL_KEY

        conv = await asyncio.to_thread(self.store.get_conversation, session)
        labels = conv.labels if conv is not None else {}
        failed_at = labels.get(_LAST_TASK_ERROR_AT_LABEL_KEY)
        if not failed_at or failed_at == before.get(_LAST_TASK_ERROR_AT_LABEL_KEY):
            return {}
        return labels

    async def recover_turns(self, conv: Conversation) -> None:
        """Finish turns a restart cut off in room *conv*: their reply and card, exactly once."""
        for key, value in sorted(conv.labels.items()):
            agent_key = key.removeprefix(TURN_LABEL_PREFIX)
            if (
                agent_key == key
                or (conv.id, agent_key) in self._working
                or (conv.id, agent_key) in self._recovering
            ):
                continue
            self._recovering.add((conv.id, agent_key))
            task = asyncio.create_task(
                self._recover_turn(conv, agent_key, value), name=f"neutral-room-recover-{conv.id}"
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(lambda _t, k=(conv.id, agent_key): self._recovering.discard(k))

    async def _recover_turn(self, conv: Conversation, key: str, value: str) -> None:
        room = conv.id
        try:
            pending = json.loads(value)
            sent = str(pending["sent"])
        except (ValueError, KeyError, TypeError):
            await asyncio.to_thread(self._forget_turn, room, key, value)
            return
        agent = next((a for a in self.room_agents(conv) if a.key == key), None)
        if agent is None or agent.session_id is None:
            await asyncio.to_thread(self._forget_turn, room, key, value)
            return
        items = await self._wait_turn(agent.session_id, pending.get("cursor"), sent)
        if items is None:
            return  # Still working; the next look picks it up.
        current = await asyncio.to_thread(self.store.get_labels, room, (TURN_LABEL_PREFIX + key,))
        if current.get(TURN_LABEL_PREFIX + key) != value:
            return
        # The same checks as a turn that ends here: its adder's output, still theirs to share.
        if (
            not await self._genuine(room, agent)
            or not await asyncio.to_thread(self._still_allowed, agent.added_by or "", room)
            or await self._left_room(room, agent, ran=True) is not None
        ):
            await asyncio.to_thread(self._forget_turn, room, key, value)
            return
        from zof_neutral.server.routes._sessions.common import _LAST_TASK_ERROR_AT_LABEL_KEY

        items = _this_turn(items)
        failed_at = pending.get("failed_at")
        before = {_LAST_TASK_ERROR_AT_LABEL_KEY: failed_at} if isinstance(failed_at, str) else {}
        failure = await self._failure_labels(agent.session_id, before)
        # Both are stored under ids from the turn's input, so a second server, or a restart
        # halfway, gets the row already there instead of a second one.
        await self._mirror_reply(room, agent, items, turn_error(items, failure), turn=sent)
        start = pending.get("start")
        snap = await self._post_changes(
            room, agent, {"commit": start} if isinstance(start, str) else None, turn=sent
        )
        # Only the server that removes the record shares the work, so it's pushed once.
        if await asyncio.to_thread(self._forget_turn, room, key, value) and snap is not None:
            self.after_turn(room, agent, snap)

    def _forget_turn(self, room: str, key: str, value: str) -> bool:
        """Remove the turn's record if it still holds *value*; whether this call removed it."""
        return self.store.replace_label_if(
            room, TURN_LABEL_PREFIX + key, expected=value, value=None
        )

    async def _mirror_reply(
        self,
        room: str,
        agent: RoomAgent,
        items: list[ConversationItem],
        error: str | None = None,
        *,
        turn: str | None = None,
    ) -> None:
        """Post *agent*'s reply in the room; with *turn* (its input's id), at most once."""
        from zof_neutral.server.routes._sessions.helpers import _build_new_item

        replies = [
            item
            for item in items
            if isinstance(item.data, MessageData)
            and item.data.role == "assistant"
            and not item.data.is_meta
            and item.data.phase != "commentary"
            and _item_text(item)
        ]
        parts = [_item_text(replies[-1])] if replies else []
        if error is not None:
            end = "" if error.endswith((".", "!", "?", "…")) else "."
            parts.append(f"{agent.name} couldn't finish: {error}{end}")
        text = "\n\n".join(parts) or f"{agent.name} finished without a reply."
        response = _turn_response(turn) if turn else ROOM_AGENT_RESPONSE_PREFIX + uuid4().hex
        output = SessionEventInput(
            type="message",
            data={
                "role": "assistant",
                "agent": agent.agent_name,
                "room_agent": {
                    "key": agent.key,
                    "name": agent.name,
                    "failed": error is not None,
                },
                "content": [{"type": "output_text", "text": text}],
            },
        )
        item = _build_new_item(output, response)
        if turn:
            item = item.model_copy(update={"stable_id": _turn_id("reply", turn)})
        (stored,) = await asyncio.to_thread(self.store.append, room, [item])
        if stored.deduplicated:
            return
        _publish_item(room, stored)
        seen = MAIN_SEEN_KEY if agent.main_lane else agent.key
        await asyncio.to_thread(mark_seen, self.store, room, seen, stored.id)

    async def _runner(self, session: str) -> Any:
        from zof_neutral.server.routes._sessions.helpers import (
            _get_runner_client_for_resource_access,
        )

        conv = await asyncio.to_thread(self.store.get_conversation, session, label_keys=())
        if conv is None:
            return None
        try:
            return await _get_runner_client_for_resource_access(session, conversation=conv)
        except (ZofNeutralError, HTTPException):
            return None

    async def _runner_call(
        self, session: str, step: str, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        if step in COLLABORATION_STEPS and not self.collaboration:
            return {"error": COLLABORATION_OFF, "refused": True}
        client = await self._runner(session)
        if client is None:
            return None
        # The server's own switch goes with the step, so the computer needs no setting.
        gated = step in COLLABORATION_STEPS | TYPING_STEPS
        headers = {ROOMS_ON_HEADER: "on"} if gated else None
        try:
            response = await client.post(
                f"/v1/sessions/{session}/neutral/{step}",
                json=payload,
                timeout=120.0,
                headers=headers,
            )
        except Exception:
            _logger.warning("room git step %s failed for %s", step, session, exc_info=True)
            return None
        data = (
            response.json()
            if response.headers.get("content-type", "").startswith("application/json")
            else None
        )
        if not isinstance(data, dict):
            return None
        if response.status_code != 200:
            detail = data.get("detail") if data.get("error") == "room_git" else None
            # A runner too old to read the switch blames its own setting; it needs an update.
            older = detail == COLLABORATION_OFF
            if isinstance(detail, str) and not older:
                return {"error": detail, "refused": True}
            # An older runner doesn't know the step.
            return {
                "error": "The agent's computer couldn't do this.",
                "missing_step": older or response.status_code == 404,
                "status": response.status_code,
            }
        return data

    async def snapshot(self, room: str, agent: RoomAgent) -> dict[str, Any] | None:
        assert agent.session_id is not None
        return await self._runner_call(
            agent.session_id,
            "snapshot",
            {"ref": f"refs/neutral/{room}/{agent.key}", "base": ""},
        )

    async def turn_start(self, room: str, agent: RoomAgent) -> dict[str, Any] | None:
        """Snapshot the tree as a turn finds it, so its chip shows only what it changes.

        ``None`` when the agent's runner can't answer quickly; the chip then falls
        back to the agent's last snapshot.
        """
        try:
            return await asyncio.wait_for(self.snapshot(room, agent), _START_SNAPSHOT_S)
        except TimeoutError:
            _logger.warning("room turn-start snapshot timed out room=%s agent=%s", room, agent.key)
            return None

    async def _post_changes(
        self,
        room: str,
        agent: RoomAgent,
        start: dict[str, Any] | None = None,
        *,
        turn: str | None = None,
    ) -> dict[str, Any] | None:
        """Post the files this turn changed as a chip under the agent's reply.

        *start* is the snapshot taken as the turn began. Without one (a member whose
        runner wasn't up yet), the turn is diffed from the agent's last snapshot.
        """
        assert agent.session_id is not None
        snap = await self.snapshot(room, agent)
        if not snap or "commit" not in snap:
            return None
        labels = await asyncio.to_thread(
            self.store.get_labels, agent.session_id, (SNAPSHOT_LABEL,)
        )
        before = (
            start["commit"]
            if start and isinstance(start.get("commit"), str)
            else labels.get(SNAPSHOT_LABEL) or snap.get("base") or snap["head"]
        )
        await asyncio.to_thread(
            self.store.set_labels, agent.session_id, {SNAPSHOT_LABEL: snap["commit"]}
        )
        if before == snap["commit"]:
            return None
        result = await self._runner_call(
            agent.session_id, "diff", {"from": before, "to": snap["commit"]}
        )
        files = result.get("files") if result else None
        if not files:
            return snap
        if turn:
            # Under its own turn's reply, whatever else was posted since.
            response = _turn_response(turn)
            resource_id = _turn_id("reply", turn)
        else:
            reply = await asyncio.to_thread(self._latest_reply, room, agent)
            response = (
                reply.response_id
                if reply is not None
                else ROOM_AGENT_RESPONSE_PREFIX + uuid4().hex
            )
            resource_id = reply.id if reply is not None else response
        item = NewConversationItem(
            response_id=response,
            type="resource_event",
            stable_id=_turn_id("card", turn) if turn else None,
            data=ResourceEventData(
                event_type=CHANGES_EVENT,
                resource_type=CHANGES_RESOURCE,
                resource_id=resource_id,
                resource={"agent_key": agent.key, "agent_name": agent.name, "files": files},
            ),
        )
        (stored,) = await asyncio.to_thread(self.store.append, room, [item])
        if not stored.deduplicated:
            _publish_item(room, stored)
        return snap

    # -- sharing through the remote, and early conflict warnings -------------

    def after_turn(self, room: str, agent: RoomAgent, snap: dict[str, Any]) -> None:
        """Share *agent*'s turn and look for conflicts, without holding up the room."""
        task = asyncio.create_task(
            self._share(room, agent, snap), name=f"neutral-room-share-{room}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _share(self, room: str, agent: RoomAgent, snap: dict[str, Any]) -> None:
        try:
            async with self._share_locks.setdefault(room, asyncio.Lock()):
                await self._share_turn(room, agent, snap)
        except Exception:
            _logger.warning("room share failed room=%s agent=%s", room, agent.key, exc_info=True)

    async def _share_turn(self, room: str, agent: RoomAgent, snap: dict[str, Any]) -> None:
        assert agent.session_id is not None
        commit, base = snap.get("commit"), snap.get("base")
        if isinstance(commit, str) and isinstance(base, str):
            found = await self._runner_call(
                agent.session_id, "paths", {"from": base, "to": commit}
            )
            paths = found.get("paths") if found else None
            if isinstance(paths, list):
                self._paths.setdefault(room, {})[agent.key] = [
                    path for path in paths if isinstance(path, str)
                ]
        conv = await asyncio.to_thread(self.store.get_conversation, room)
        if conv is None or not isinstance(commit, str):
            return
        if not room_settings(conv.labels).push:
            if self.collaboration:
                await self._trial_merge(conv, local=True, session=agent.session_id)
            return
        commit, branch = share_target(room, agent, snap)
        pushed = await asyncio.to_thread(self.store.get_labels, agent.session_id, (PUSHED_LABEL,))
        lease = pushed.get(PUSHED_LABEL) or None
        if lease != commit:
            result = await self._runner_call(
                agent.session_id, "publish", {"commit": commit, "branch": branch, "lease": lease}
            )
            # The computer's own refusal (say, an origin that isn't a network remote) is said
            # as it is; only no answer at all is "didn't answer".
            refusal = (
                result.get("error")
                if result and result.get("refused") and isinstance(result.get("error"), str)
                else None
            )
            reason = (
                "refused"
                if refusal
                else "offline"
                if not result or result.get("error")
                else None
                if result.get("pushed") is True
                else str(result.get("reason") or "rejected")
            )
            if reason == "no_remote":
                await self._say_once(
                    room,
                    NO_REMOTE_LABEL,
                    "1",
                    "This folder has no remote, so only agents on this computer are "
                    "checked together.",
                )
                if self.collaboration:
                    await self._trial_merge(conv, local=True, session=agent.session_id)
                return
            await self._say_once(
                room,
                SHARE_STATE_PREFIX + agent.key,
                reason or "ok",
                None
                if reason is None
                else f"Couldn't share {agent.name}'s work. {refusal}"
                if refusal
                else f"Couldn't share {agent.name}'s work: "
                + (
                    "its computer didn't answer."
                    if reason == "offline"
                    else f"the branch {branch} on the remote holds someone else's commit, "
                    "so Zof didn't overwrite it. Delete that branch to let Zof share again."
                    if reason == "stale"
                    else SECRETS_NOT_PUSHED
                    if reason == "secrets"
                    else "the remote refused it."
                ),
            )
            if reason is None:
                await asyncio.to_thread(
                    self.store.set_labels, agent.session_id, {PUSHED_LABEL: commit}
                )
        await self._trial_merge(conv)

    async def _trial_merge(
        self, conv: Conversation, *, local: bool = False, session: str | None = None
    ) -> None:
        """Merge every agent's work in memory on the room's computer; say what changed.

        *local* merges the agents' refs on that computer, for rooms that don't share a remote.
        """
        room = conv.id
        # A handed-off agent shares its successor's branch, so only the successor counts.
        agents = [
            agent
            for agent in self.room_agents(conv)
            if agent.session_id is not None and not agent.idle
        ]
        if len(agents) < 2:
            return
        from zof_neutral.runner.neutral_room_git import MAX_TRIAL_AGENTS

        agents = agents[:MAX_TRIAL_AGENTS]
        default = next((agent for agent in agents if agent.default), None)
        keys = [agent.key for agent in agents]
        # Local refs share one repo, so the agent that just finished (awake) can check them all;
        # the default agent's main lane may be idle-stopped.
        target = session if local and session else None
        if target is None:
            target = default.session_id if default and default.session_id else room
        result = await self._runner_call(
            target,
            "trial_merge_local" if local else "trial_merge",
            {"room": room, "keys": keys} if local else {"prefix": share_space(room), "keys": keys},
        )
        pairs = result.get("pairs") if result and result.get("checked") is True else None
        checked: list[dict[str, Any]] | None = None
        without_files: str | None = None
        if not isinstance(pairs, list):
            why = _unchecked_reason(result, local=local)
            reason = (result or {}).get("reason")
            state = _digest({"unchecked": why if local else str(reason or "offline")})
            text = "Couldn't check the agents' work for conflicts: " + why
        elif pairs:
            checked = _bounded_pairs(pairs)
            state = _conflict_digest(checked)
            names = {agent.key: agent.name for agent in agents}
            text = conflict_notice(checked, names)
            without_files = conflict_notice_without_files(checked, names)
        elif (result or {}).get("missing"):
            # Some agents haven't shared yet, so "no conflicts" would be only half true.
            state, text = _digest({"partial": True}), None
        else:
            checked = []
            state = _conflict_digest(checked)
            last = await asyncio.to_thread(
                self._last_conflict_event,
                room,
                LOCAL_CONFLICTS_EVENT if local else CONFLICTS_EVENT,
                known_only=True,
            )
            text = "The agents' changes no longer conflict." if last and last["pairs"] else None
        if local:
            await self._set_local_conflicts(room, checked)
        # A sharing room whose folder has no remote still reads its conflicts from here.
        shared = not local or room_settings(conv.labels).push
        if shared:
            self._conflicts[room] = checked
        labels = await asyncio.to_thread(self.store.get_labels, room, (CONFLICTS_LABEL,))
        if labels.get(CONFLICTS_LABEL) == state:
            return
        if checked is not None and shared:
            await self._record_conflicts(conv, checked)
        await self._say_once(room, CONFLICTS_LABEL, state, text, without_files=without_files)

    async def _record_conflicts(self, conv: Conversation, pairs: list[dict[str, Any]]) -> None:
        """Keep a checked conflict state as a resource event and tell open rooms."""
        room = conv.id
        checked_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        item = NewConversationItem(
            response_id=DIRECT_RESPONSE_PREFIX + uuid4().hex,
            type="resource_event",
            data=ResourceEventData(
                event_type=CONFLICTS_EVENT,
                resource_type=CONFLICTS_RESOURCE,
                resource_id=room,
                resource={
                    "base": room_settings(conv.labels).base,
                    "pairs": pairs,
                    "checked_at": checked_at,
                },
            ),
        )
        await asyncio.to_thread(self.store.append, room, [item])
        publish_conflicts(room, pairs)

    async def _say_once(
        self,
        room: str,
        label: str,
        state: str,
        text: str | None,
        *,
        without_files: str | None = None,
    ) -> None:
        """Record *state* under *label*; post *text* only when the state changed."""
        labels = await asyncio.to_thread(self.store.get_labels, room, (label,))
        if labels.get(label) == state:
            return
        await asyncio.to_thread(self.store.set_labels, room, {label: state})
        if text and without_files is not None:
            await self.post_zof(room, text, without_files=without_files)
        elif text:
            await self.post_zof(room, text)

    def _latest_reply(self, room: str, agent: RoomAgent) -> ConversationItem | None:
        for item in self.store.list_items(room, order="desc", type="message", limit=20).data:
            data = item.data
            if (
                isinstance(data, MessageData)
                and data.role == "assistant"
                and data.agent == agent.agent_name
            ):
                return item
        return None

    # -- Zof ---------------------------------------------------------------

    async def post_zof(
        self, room: str, text: str, *, without_files: str | None = None
    ) -> ConversationItem:
        """Say *text* as Zof; *without_files* is what people who may not open the files read."""
        from zof_neutral.server.routes._sessions.helpers import _build_new_item

        response = DIRECT_RESPONSE_PREFIX + uuid4().hex
        block: dict[str, Any] = {"type": "output_text", "text": text}
        if without_files is not None:
            block[WITHOUT_FILES_KEY] = without_files
        output = SessionEventInput(
            type="message",
            data={"role": "assistant", "agent": "zof", "content": [block]},
        )
        (stored,) = await asyncio.to_thread(
            self.store.append, room, [_build_new_item(output, response)]
        )
        _publish_item(room, stored)
        return stored

    async def _zof_advice(self, room: str, actor: str, text: str, source: str) -> None:
        from zof_neutral.server.zof_speaker import zof_advice

        await self.post_zof(room, await zof_advice(self.store, room, actor, text, source))

    async def _awake_snapshot(
        self, app: Any, room: str, agent: RoomAgent
    ) -> dict[str, Any] | None:
        """Snapshot *agent*'s tree, first waking its runner if it stopped.

        ``None`` only when no runner answers and none could be started, as when its
        host is offline.
        """
        assert agent.session_id is not None
        snap = await self.snapshot(room, agent)
        if snap is not None:
            return snap
        woke = await self._wake(app, agent.session_id)
        if isinstance(woke, str):
            return {"error": f"{agent.name} didn't start: {woke}"}
        if not woke:
            return None
        deadline = time.monotonic() + _LAUNCH_TIMEOUT_S
        while (snap := await self.snapshot(room, agent)) is None:
            if time.monotonic() > deadline:
                return {"error": f"{agent.name} didn't start. Check that its computer is online."}
            await asyncio.sleep(1)
        if not agent.default or agent.main_lane:
            self._schedule_idle_stop(app, room, agent)
        return snap

    async def combined_check(
        self, app: Any, room: str, agents: Any, *, land_id: str | None = None
    ) -> CheckOutcome:
        """Combine every agent's change in a temporary worktree and verify that commit.

        *land_id* is the Land a person pressed; only then may a sandbox push the result.
        """

        lock = self._check_locks.setdefault(room, asyncio.Lock())
        async with lock:
            running: asyncio.Future[CheckOutcome] = asyncio.get_running_loop().create_future()
            self._checking[room] = running
            try:
                outcome = await self._combined_check(app, room, agents, land_id)
            except BaseException:
                running.cancel()
                raise
            finally:
                if self._checking.get(room) is running:
                    del self._checking[room]
            running.set_result(outcome)
            return outcome

    def running_check(self, room: str) -> asyncio.Future[CheckOutcome] | None:
        """The combined check running in *room* now, if any."""
        running = self._checking.get(room)
        return running if running is not None and not running.done() else None

    async def _session_host(self, session: str) -> str | None:
        """The host *session* runs on; ``None`` keeps a sandbox's push route closed."""
        try:
            conv = await asyncio.to_thread(self.store.get_conversation, session, label_keys=())
        except Exception:
            _logger.warning("room push: couldn't read session %s", session, exc_info=True)
            return None
        return conv.host_id if conv is not None else None

    async def _push_through_window(
        self,
        gate: GitWriteGate,
        room: str,
        combiner: str,
        land_id: str,
        commit: str,
        branch: str,
        lease: str | None,
    ) -> dict[str, Any] | str:
        """Push *commit* from a sandbox inside a window bound to it; a sentence if it can't."""
        from zof_neutral.server.neutral_room_push_window import open_land_push

        window = await open_land_push(gate, room, land_id, lease, commit)
        if isinstance(window, str):
            return window
        try:
            answer = await self._runner_call(
                combiner, "push_combined", {"commit": commit, "branch": branch, "lease": lease}
            )
        finally:
            window.close()
        if not answer or answer.get("error"):
            why = (answer or {}).get("error") or "The room's computer isn't connected."
            return f"Couldn't push the combined work for Zof's check: {why}"
        return {"pushed": answer.get("pushed") is True, "reason": answer.get("reason")}

    async def _push_repository(self, room: str) -> str | None:
        """The one GitHub repository the room's workspace came from, which Land pushes to."""
        from zof_neutral.server import zof_repository_binding

        conv = await asyncio.to_thread(self.store.get_conversation, room)
        return zof_repository_binding.session_repository(conv.labels) if conv else None

    async def _combined_check(
        self, app: Any, room: str, agents: Any, land_id: str | None = None
    ) -> CheckOutcome:
        # A new combine supersedes the last pass until its own check passes.
        await asyncio.to_thread(self.store.set_labels, room, {LANDABLE_LABEL: ""})
        not_run = CheckOutcome("not_run")
        started = [agent for agent in agents if agent.session_id is not None and not agent.idle]
        default = next((agent for agent in started if agent.default), None)
        if default is None or len(started) < 1:
            await self.post_zof(room, "There is no change in this room to test yet.")
            return not_run
        snaps = []
        for agent in [default, *[a for a in started if not a.default]]:
            snap = await self._awake_snapshot(app, room, agent)
            if not snap or "commit" not in snap:
                reason = (snap or {}).get("error") or f"{agent.name}'s computer isn't connected."
                await self._set_local_conflicts(room, None)
                await self.post_zof(room, f"Couldn't read {agent.name}'s change: {reason}")
                return not_run
            snaps.append((agent, snap["commit"]))
        branch = f"neutral/{room}/combined"
        leased = await asyncio.to_thread(self.store.get_labels, room, (COMBINED_LABEL,))
        lease = leased.get(COMBINED_LABEL) or None
        combiner = default.session_id or room
        gate: GitWriteGate | None = None
        if land_id is not None:
            from zof_neutral.server.neutral_room_push_window import land_push_gate

            # A sandbox's git route is read-only; Land opens it for one push of one commit.
            found = land_push_gate(
                await self._session_host(combiner), await self._push_repository(room)
            )
            if isinstance(found, str):
                await self.post_zof(room, found)
                return not_run
            gate = found
        combined = await self._runner_call(
            combiner,
            "combine",
            {
                "commits": [commit for _, commit in snaps],
                # Through a window the commit must be known first, so the push is its own step.
                "branch": None if gate is not None else branch,
                "lease": lease,
            },
        )
        if (
            gate is not None
            and land_id is not None
            and combined
            and not combined.get("error")
            and not combined.get("conflicts")
            and isinstance(combined.get("commit"), str)
        ):
            pushed = await self._push_through_window(
                gate, room, combiner, land_id, combined["commit"], branch, lease
            )
            if isinstance(pushed, str):
                await self.post_zof(room, pushed)
                return not_run
            combined = {**combined, **pushed}
        names = " and ".join(agent.name for agent, _ in snaps)
        if not combined or combined.get("error"):
            reason = (combined or {}).get("error") or "The room's computer isn't connected."
            await self._set_local_conflicts(room, None)
            await self.post_zof(room, f"Couldn't combine the changes from {names}: {reason}")
            return not_run
        if combined.get("conflicts"):
            culprit = next((a for a, c in snaps[1:] if c == combined.get("conflicting")), None)
            await self._set_local_conflicts(
                room,
                None
                if culprit is None
                else [
                    {
                        "a": snaps[0][0].key,
                        "b": culprit.key,
                        "paths": [
                            {"path": path, "lines": None}
                            for path in combined["conflicts"][:MAX_CONFLICT_PATHS]
                        ],
                    }
                ],
            )
            paths = ", ".join(combined["conflicts"][:5])
            await self.post_zof(
                room,
                f"The changes from {names} conflict in {paths}, "
                "so they can't be tested together yet.",
            )
            return not_run
        commit = combined["commit"]
        unpublished = CheckOutcome(
            "unpublished",
            commit,
            tuple(agent.name for agent, _ in snaps),
            tuple((agent.session_id or "", snap) for agent, snap in snaps),
        )
        await self._set_local_conflicts(room, [])
        if combined.get("pushed"):
            await asyncio.to_thread(self.store.set_labels, room, {COMBINED_LABEL: commit})
        elif combined.get("reason") == "stale":
            await self.post_zof(
                room,
                f"Combined the changes from {names} as {commit[:12]}, but the branch "
                f"{branch} on the remote holds someone else's commit, so Zof didn't "
                "overwrite it. Delete that branch to let Zof publish again.",
            )
            return not_run
        repo, why = await self._room_repository(room)
        if repo is None:
            await self.post_zof(room, f"Combined the changes from {names} as {commit[:12]}. {why}")
            return unpublished
        if not combined.get("pushed"):
            await self.post_zof(
                room,
                f"Combined the changes from {names} as {commit[:12]}, but couldn't publish it "
                + (
                    f"for verification: {SECRETS_NOT_PUSHED}"
                    if combined.get("reason") == "secrets"
                    else "for verification. Check that the repository has an origin "
                    "the room's computer can push to."
                ),
            )
            return unpublished
        source = await self.post_zof(
            room,
            f"Testing the combined change from {names}.\n\nhttps://github.com/{repo}/commit/{commit}",
        )
        status = await self._follow_check(room, source.id, repo, commit)
        return replace(unpublished, status=status)

    async def _room_repository(self, room: str) -> tuple[str | None, str]:
        """The room's one GitHub repository if the Control Plane allows checking it, or why not."""
        from zof_neutral.server import zof_repository_binding, zof_verification

        if self.start_posted_check is None or not zof_verification.verification_configured():
            return (
                None,
                "Commit verification isn't set up on this Neutral server, so Zof can't test it.",
            )
        answer = await self.room_binding(room)
        if answer is None:
            return None, NO_ROOM_REPOSITORY
        if isinstance(answer, zof_repository_binding.Allowed):
            return answer.repo, ""
        return None, answer.message

    async def room_binding(self, room: str) -> Any:
        """The Control Plane's answer for the room's repository; ``None`` when it names none."""
        from zof_neutral.server import zof_repository_binding

        conversation = await asyncio.to_thread(self.store.get_conversation, room)
        repo = (
            zof_repository_binding.session_repository(conversation.labels)
            if conversation is not None
            else None
        )
        if repo is None:
            return None
        return await zof_repository_binding.repository_binding(repo)

    async def _follow_check(self, room: str, source: str, repo: str, commit: str) -> str:
        assert self.start_posted_check is not None
        check = await self.start_posted_check(room, source, repo, commit, start=True)
        deadline = time.monotonic() + _CHECK_TIMEOUT_S
        while check.status == "running" and time.monotonic() < deadline:
            await asyncio.sleep(_CHECK_POLL_S)
            check = await self.start_posted_check(room, source, repo, commit, start=False)
        # The repository may have been disconnected while the check ran: ask again, fresh,
        # before saying anything about its result.
        from zof_neutral.server import zof_repository_binding

        answer = await zof_repository_binding.repository_binding(repo, fresh=True)
        if not isinstance(answer, zof_repository_binding.Allowed):
            await self.post_zof(room, f"Zof isn't sharing this check's result. {answer.message}")
            return "withheld"
        if check.status == "passed":
            await asyncio.to_thread(self.store.set_labels, room, {LANDABLE_LABEL: commit})
            await self.post_zof(room, f"Retest passed. {_ledger_sentence(check)}")
        elif check.status == "failed":
            await self.post_zof(
                room, f"The combined change failed the check. {_ledger_sentence(check)}"
            )
        elif check.status == "running":
            await self.post_zof(
                room, "The check is still running. Its result will show on the receipt above."
            )
        else:
            await self.post_zof(room, f"The check was inconclusive. {check.reason or ''}".strip())
            return "inconclusive"
        return str(check.status)

    # -- hand off -----------------------------------------------------------

    async def start_handoff(
        self,
        request: Any,
        conv: Conversation,
        source: str,
        target: Any,
        brief: str,
        started_by: str,
        *,
        stop_background: bool = False,
        stop_turn: bool = False,
    ) -> RoomAgent:
        """The one path that hands *source*'s work to a new agent; a person's Start calls it."""
        from zof_neutral.server.neutral_room_handoff import start_handoff

        handed = next((a for a in room_members(conv.labels) if a.key == source), None)
        created = await start_handoff(
            self,
            request,
            conv,
            source,
            target,
            brief,
            started_by,
            stop_background=stop_background,
            stop_turn=stop_turn,
        )
        try:
            await self.record(
                conv.id,
                HANDOFF_EVENT,
                HANDOFF_RESOURCE,
                {
                    "from_key": source,
                    "from_name": handed.name if handed else source,
                    "to_key": created.key,
                    "to_name": created.name,
                    "by": started_by,
                },
            )
        except Exception:
            # The hand-off is done and the room says so; only the activity entry is missing.
            _logger.exception("room hand-off event failed room=%s", conv.id)
        return created

    async def record(
        self, room: str, event: str, resource_type: str, resource: dict[str, Any]
    ) -> ConversationItem:
        """Keep something that happened in *room* as an event, and tell open rooms."""
        item = NewConversationItem(
            response_id=DIRECT_RESPONSE_PREFIX + uuid4().hex,
            type="resource_event",
            data=ResourceEventData(
                event_type=event,
                resource_type=resource_type,
                resource_id=room,
                resource=resource,
            ),
        )
        (stored,) = await asyncio.to_thread(self.store.append, room, [item])
        _publish_item(room, stored)
        return stored

    # -- idle agents --------------------------------------------------------

    def _cancel_idle(self, session: str) -> None:
        handle = self._idle.pop(session, None)
        if handle is not None:
            handle.cancel()

    def _schedule_idle_stop(self, app: Any, room: str, agent: RoomAgent) -> None:
        if agent.session_id is None:
            return
        session = agent.session_id
        self._cancel_idle(session)
        loop = asyncio.get_running_loop()

        def stop() -> None:
            self._idle.pop(session, None)
            task = loop.create_task(self._stop_if_idle(app, room, agent))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

        self._idle[session] = loop.call_later(IDLE_STOP_S, stop)

    async def _stop_if_idle(self, app: Any, room: str, agent: RoomAgent) -> None:
        # Read first: nothing may wait between the last check for a turn and the stop.
        running = False
        with contextlib.suppress(Exception):
            running = agent.session_id is not None and (
                await self._runner(agent.session_id) is not None
            )
        # Its person can use it in its own session, which never resets the room's timer.
        busy = await self._busy(room, agent)
        if busy:
            self._schedule_idle_stop(app, room, agent)
        # Stopping one that isn't running succeeds too, and there is nothing to tell then.
        elif busy is False and await self._stop(app, agent) and running:
            with contextlib.suppress(Exception):
                if await self._starts_again(room, agent):
                    await self.post_zof(
                        room,
                        f"{agent.name} was stopped because it was idle. "
                        "Message it to start it again.",
                    )

    async def _starts_again(self, room: str, agent: RoomAgent) -> bool:
        """Whether a message still starts *agent*: it is in the room and kept its work."""
        session = agent.session_id
        if session is None or not await self._member_of(room, agent.key, session):
            return False
        conv = await asyncio.to_thread(
            self.store.get_conversation, session, label_keys=(HANDED_OFF_LABEL,)
        )
        return conv is not None and HANDED_OFF_LABEL not in conv.labels

    async def follow_room_mode(self, app: Any, room: str, agent: RoomAgent) -> str | None:
        """Put *agent*'s session in the room's mode before its turn; why not, else ``None``.

        A changed mode needs a restart of its process, so one still working is never
        restarted under it: the turn waits for the person to send it again.
        """
        from zof_neutral.server.neutral_room_mode import member_start

        assert agent.session_id is not None
        conv = await asyncio.to_thread(self.store.get_conversation, room)
        member = await asyncio.to_thread(self.store.get_conversation, agent.session_id)
        if conv is None or member is None:
            return "Zof couldn't read the room's mode"
        try:
            args, labels = member_start(conv, agent.harness, exact=agent.main_lane)
        except ZofNeutralError as exc:
            return exc.message
        current = {key: member.labels.get(key) for key in labels}
        reported = _reported_looser(member, agent.harness, labels)
        if (
            list(member.terminal_launch_args or []) == list(args or [])
            and current == labels
            and reported is None
        ):
            return None
        if await self._runner(agent.session_id) is not None:
            busy = await asyncio.to_thread(self._agent_busy, agent.session_id)
            if busy is not None:
                return "the room's mode changed while it was working; send it again when it's done"
            if not await self._stop(app, agent):
                return "the room's mode changed and Zof couldn't restart it in the new one"
            deadline = time.monotonic() + _MODE_RESTART_S
            while await self._runner(agent.session_id) is not None:
                if time.monotonic() > deadline:
                    return "the room's mode changed and it didn't stop to take the new one"
                await asyncio.sleep(0.5)
        await asyncio.to_thread(
            self.store.update_conversation, agent.session_id, terminal_launch_args=args
        )
        if labels:
            await asyncio.to_thread(self.store.set_labels, agent.session_id, labels)
        if reported is not None:
            # Restarted in the room's mode, so the looser one its terminal reported is gone.
            await asyncio.to_thread(self.store.delete_label, agent.session_id, reported)
        return None

    async def _stop(self, app: Any, agent: RoomAgent) -> bool:
        """Stop a member's process; whether it was sent. The next tag starts it again."""
        from zof_neutral.server.startup_inputs import StartupInputContext

        # The app's own handler: a server without managed sandboxes has no startup queue.
        dispatch = getattr(app.state, "post_session_event", None)
        if dispatch is None or agent.session_id is None or agent.added_by is None:
            return False
        context = StartupInputContext(app, Headers({}), agent.added_by, uuid4().hex)
        try:
            await dispatch(context, agent.session_id, SessionEventInput(type="stop_session"))
        except Exception:
            _logger.info("could not stop room agent %s", agent.session_id, exc_info=True)
            return False
        return True

    async def _busy(self, room: str, agent: RoomAgent) -> bool | None:
        """Whether stopping *agent* would lose something; ``None`` once its session is gone.

        An unreadable state counts as busy. Background work and open questions are read
        too: both outlive a turn, and the session reads as idle then.
        """
        session = agent.session_id
        if session is None:
            return None
        try:
            conv = await asyncio.to_thread(
                self.store.get_conversation, session, label_keys=(HANDED_OFF_LABEL,)
            )
            # The hand-off already stopped it, and no message starts it again.
            if conv is None or conv.archived or HANDED_OFF_LABEL in conv.labels:
                return None
            if (
                has_background_work(conv)
                or conv.pending_elicitation_count
                or await asyncio.to_thread(self.store.sessions_with_pending_inputs, [session])
                or await asyncio.to_thread(self.agent_status, room, agent) == "working"
            ):
                return True
        except Exception:
            _logger.info("could not read room agent %s", session, exc_info=True)
            return True
        # Last and without waiting: a turn may have started during the reads above.
        return bool(self._working.get((room, agent.key)))

    async def shutdown(self) -> None:
        for handle in self._idle.values():
            handle.cancel()
        self._idle.clear()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


def _replied(items: list[ConversationItem]) -> bool:
    return any(
        isinstance(item.data, MessageData) and item.data.role == "assistant" and _item_text(item)
        for item in items
    )


def _step_name(turn: Turn, agents: dict[str, RoomAgent]) -> str:
    if turn.kind == "agent" and turn.target in agents:
        return f"{agents[turn.target].name}'s turn"
    if turn.kind == "zof":
        if not wants_check(turn):
            return "Zof's reply"
        return "Zof's retest" if _RETEST.search(turn.text) else "Zof's check"
    return f"the message to {turn.target}"


def _handed_off_notice(agent: RoomAgent, agents: dict[str, RoomAgent]) -> str:
    successor = agents.get(agent.handed_to or "")
    if successor is None:
        return f"{agent.name} handed its work to another agent. Tag that agent instead."
    return f"{agent.name} handed its work to {successor.name}. Tag {successor.name} instead."


def skipped_notice(rest: list[Turn], agents: dict[str, RoomAgent], reason: str) -> str:
    """Say which later steps of a message didn't run, and why."""
    names = list(dict.fromkeys(_step_name(turn, agents) for turn in rest))
    listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return f"{listed[0].upper()}{listed[1:]} didn't run because {reason}."


def encode_landed(branch: str, commit: str) -> str:
    """The landed label's value; refused, not cut, when invalid or 256 characters or more."""
    value = f"{branch}@{commit}"
    if not (_BASE_BRANCH.fullmatch(branch) and _COMMIT.fullmatch(commit)) or len(value) >= 256:
        raise ValueError("landed label refused")
    return value


def _catch_up_refusal(
    name: str, branch: str, answer: dict[str, Any] | None
) -> tuple[str, str | None]:
    """Why *name* wasn't moved onto the landed work on *branch*, and what to do.

    The second sentence is for people who may not open the room's files, when the first names any.
    """
    if answer is None:
        return (
            f"{name} didn't start: its computer isn't connected, so it can't pick up the "
            "landed work. Start it, then send the message again."
        ), None
    if answer.get("missing_step"):
        return (
            f"{name} didn't start: its computer needs an update to pick up the landed work. "
            "Update it, then send the message again."
        ), None
    conflicts = answer.get("conflicts")
    if isinstance(conflicts, list) and conflicts:
        paths = [str(path) for path in conflicts]
        shown = ", ".join(paths[:5]) + (f" and {len(paths) - 5} more" if len(paths) > 5 else "")
        count = "1 file" if len(paths) == 1 else f"{len(paths)} files"
        after = (
            f"Nothing was changed and its work is saved. In its copy, merge {branch}, fix "
            "those files and commit, then send the message again."
        )
        return (
            f"{name} stopped: its work conflicts with the landed work in {shown}. {after}",
            f"{name} stopped: its work conflicts with the landed work in {count}. {after}",
        )
    if isinstance(answer.get("error"), str) and answer.get("refused"):
        # Git's own words can name files.
        return (
            f"{name} didn't pick up the landed work: {answer['error']}",
            f"{name} didn't pick up the landed work. Send the message again.",
        )
    return f"{name} couldn't pick up the landed work. Send the message again.", None


def _ledger_sentence(check: Any) -> str:
    charges = getattr(check, "ledger_charges", None)
    if charges == 1:
        return "One debit for one payment after the retry."
    if isinstance(charges, int) and charges > 1:
        return f"The retry charged the customer {charges} times for one payment."
    return ""


def _verification_configured() -> bool:
    from zof_neutral.server import zof_verification

    return zof_verification.verification_configured()
