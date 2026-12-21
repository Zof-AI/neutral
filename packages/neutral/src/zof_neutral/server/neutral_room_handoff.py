"""Hand an agent's work to another agent on the same branch, once a person presses Start."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import re
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF
from zof_neutral.server.neutral_room_brief import (
    BRIEF_CAP,
    BriefLine,
    FileDiff,
    FileStat,
    brief_line,
    build_brief,
    estimate_tokens,
    render_brief,
)
from zof_neutral.server.neutral_room_folder import RetryLater
from zof_neutral.server.neutral_room_requests import approved_text
from zof_neutral.server.neutral_rooms import (
    HANDED_OFF_LABEL,
    MAIN_HANDED_LABEL,
    REPORTS_BACKGROUND_WORK,
    SNAPSHOT_LABEL,
    RoomAgent,
    Turn,
    _display_names,
    _item_text,
    default_agent,
    encode_member,
    has_background_work,
    publish_members_changed,
    room_agent_title,
    room_members,
    room_settings,
    split_turns,
)
from zof_neutral.server.room_direct_writes import (
    mark_handed_off,
    room_joining,
    unmark_handed_off,
)
from zof_neutral.server.routes._host_model_options import request_host_model_options
from zof_neutral.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from zof_neutral.stores.entities.conversation import MessageData
from zof_neutral.zof import ROOM_REQUEST_RESPONSE_PREFIX

if TYPE_CHECKING:
    from zof_neutral.server.neutral_rooms import RoomService
    from zof_neutral.stores.entities import Conversation
    from zof_neutral.stores.entities.conversation import ConversationItem

_logger = logging.getLogger(__name__)

HANDOFF_NEEDS_REMOTE = (
    "Hand off to another computer needs a remote. Turn on sharing through the remote, "
    "or pick this computer."
)
# Another computer has no copy of the room's folder to check the pushed branch out into yet.
OTHER_HOST_NOT_READY = (
    "Hand off to another computer isn't ready yet: that computer has no copy of this "
    "room's folder. The work is saved on the remote; pick this computer to continue."
)
# A program or subcommand, e.g. "npm" or "test:unit"; no option, variable or address.
_SEVERAL_COMMANDS = re.compile(r"[;&|\n`(]")
_COMMAND_WORD = re.compile(r"[a-z][a-z0-9._:-]{0,23}")
CHECKPOINT_MESSAGE = "handoff checkpoint"
SWITCH_SAME_COMPUTER = "A chat's agent can be switched only on the chat's own computer."
SWITCH_UNDER_WAY = "A switch is already under way in this chat."
# Chats this process is switching, so a second press never adds and starts a second agent.
# custom-lint: disable-next=workspace-scoped-cache -- conversation ids are globally unique
_switching: set[str] = set()
_ROOM_MESSAGES = 200
_MODEL_CHECK_S = 10.0
_AGENT_MESSAGES = 50
# How long a stopped turn may take to end before the hand-off gives up.
_TURN_STOP_S = 20.0
_TURN_POLL_S = 0.25
# Zof's own sentences that report a combined check's result.
_CHECK_RESULTS = (
    "Retest passed.",
    "The combined change failed the check.",
    "The check was inconclusive.",
    "The check is still running.",
)


@dataclass(frozen=True)
class HandoffTarget:
    """The agent that takes over: its kind, optional name and model, and computer."""

    harness: str
    name: str | None = None
    model: str | None = None
    host_id: str | None = None


async def handoff_draft(
    rooms: RoomService,
    app: Any,
    conv: Conversation,
    key: str,
    viewer: str,
    *,
    with_diff: bool = False,
) -> dict[str, Any]:
    """The brief a person reviews before Start, with its size; built from data, never a model."""
    _require_collaboration(rooms)
    source = await _member(rooms, conv, key, viewer)
    _ready(source, conv)
    brief = await _draft_text(rooms, app, conv, source, with_diff=with_diff)
    return {"brief": brief, "chars": len(brief), "tokens": estimate_tokens(brief)}


async def start_handoff(
    rooms: RoomService,
    request: Any,
    conv: Conversation,
    source_key: str,
    target: HandoffTarget,
    brief: str,
    started_by: str,
    *,
    stop_background: bool = False,
    stop_turn: bool = False,
) -> RoomAgent:
    """Checkpoint *source_key*'s work, start *target* on its branch, and send it *brief*.

    Every refusal comes before anything is saved, except the checkpoint commit and the
    source's closed terminals.
    """
    from zof_neutral.server.schemas import SessionGitOptions

    _require_collaboration(rooms)
    app = request.app
    room = conv.id
    own = default_agent(conv, None)
    if own is not None and source_key == own.key:
        source = await _own_agent(rooms, conv, started_by)
        if not source.main_lane:
            # Unlocked: joining takes the member lock itself.
            return await _switch_chat(
                rooms,
                request,
                conv,
                source,
                target,
                brief,
                stop_background=stop_background,
                stop_turn=stop_turn,
            )
    async with rooms._member_locks.setdefault(room, asyncio.Lock()):
        fresh = await asyncio.to_thread(rooms.store.get_conversation, room) or conv
        source = await _member(rooms, fresh, source_key, started_by)
        _check_brief(brief)
        _ready(source, fresh)
        assert source.session_id is not None
        if target.host_id not in (None, fresh.host_id):
            # First, so nothing about another person's computer is asked or told.
            _check_host(app, target.host_id, started_by)
        if target.model is not None:
            # On the computer the next agent will run on.
            host = target.host_id or fresh.host_id
            await _check_model(app, host, target.harness, target.model)
        await _settled(
            rooms, app, room, source, stop_background=stop_background, stop_turn=stop_turn
        )
        # The successor runs and spends as the person who added the source agent.
        agent = await asyncio.to_thread(
            rooms._new_agent,
            fresh,
            source.added_by or started_by,
            target.harness,
            target.model,
            name=target.name,
            agent_store=getattr(app.state, "agent_store", None),
        )
        handed = replace(source, idle=True, handed_to=agent.key)
        encode_member(handed)
        own = await asyncio.to_thread(
            rooms.store.get_conversation, source.session_id, label_keys=()
        )
        if own is None or own.archived or not own.workspace:
            raise ZofNeutralError(
                f"{source.name}'s copy is gone, so its work can't be handed off.",
                code=ErrorCode.CONFLICT,
            )
        other_host = target.host_id is not None and target.host_id != own.host_id
        if other_host:
            _check_host(app, target.host_id, started_by)
        branch = own.git_branch or f"neutral/{room}/{source.key}"
        saved = await _step(
            rooms,
            app,
            source,
            "checkpoint",
            {"message": CHECKPOINT_MESSAGE},
            f"Couldn't save {source.name}'s work, so nothing was handed off.",
        )
        if not isinstance(saved.get("commit"), str):
            raise ZofNeutralError(
                f"Couldn't save {source.name}'s work, so nothing was handed off. Try again.",
                code=ErrorCode.CONFLICT,
            )
        if other_host:
            await _push(rooms, app, source, branch)
        # Closed first: if the start fails the labels go back, and two agents never share a turn.
        try:
            mark_handed_off(source.session_id, agent.name)
            await asyncio.to_thread(
                rooms.store.set_labels, source.session_id, {HANDED_OFF_LABEL: agent.name}
            )
            await asyncio.to_thread(_save_source, rooms, room, handed)
            # A message sent during the checkpoint would run after the hand-off; refuse it.
            await _settled(
                rooms, app, room, source, stop_background=stop_background, stop_turn=False
            )
            # Terminals first, while the agent's pane is still listed; then stop its process.
            if not await _close_terminals(rooms, source):
                raise ZofNeutralError(
                    f"Couldn't close {source.name}'s terminals, so nothing was handed off. "
                    "Try again.",
                    code=ErrorCode.CONFLICT,
                )
            if not await _stop_source(app, source):
                raise ZofNeutralError(
                    f"Couldn't stop {source.name}, so nothing was handed off. Try again.",
                    code=ErrorCode.CONFLICT,
                )
            created = await rooms._create_member(
                request,
                fresh,
                agent,
                git=SessionGitOptions(branch_name=branch, existing_worktree=True),
                workspace=own.workspace,
            )
        except BaseException:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(_save_source, rooms, room, source)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    rooms.store.delete_label, source.session_id, HANDED_OFF_LABEL
                )
            unmark_handed_off(source.session_id)
            raise
        await _starts_from(rooms, created, saved["commit"])
        notice = await _announce(rooms, room, source, created, started_by)
    _first_turn(rooms, app, room, created, brief, started_by, notice)
    return created


async def _starts_from(rooms: RoomService, created: RoomAgent, commit: str) -> None:
    """Diff the successor's first turn from the work it took over, never crediting it that work."""
    if created.session_id is not None:
        await asyncio.to_thread(
            rooms.store.set_labels, created.session_id, {SNAPSHOT_LABEL: commit}
        )


async def _announce(
    rooms: RoomService, room: str, source: RoomAgent, created: RoomAgent, started_by: str
) -> Any:
    person = _display_names(rooms.permissions, [started_by]).get(started_by, started_by)
    said = (
        f"{person} switched this room's agent from {source.name} to {created.name}."
        if source.default
        else f"{person} handed {source.name}'s work to {created.name}."
    )
    return await rooms.post_zof(room, said)


def _first_turn(
    rooms: RoomService,
    app: Any,
    room: str,
    created: RoomAgent,
    brief: str,
    started_by: str,
    notice: Any,
) -> None:
    """The brief is the successor's first turn, run after the room's earlier turns."""
    task = asyncio.create_task(
        rooms._run(
            app, room, [Turn("agent", created.key, brief)], started_by, notice.id, None, [created]
        ),
        name=f"neutral-room-handoff-{room}",
    )
    rooms._tasks.add(task)
    task.add_done_callback(rooms._tasks.discard)


async def _switch_chat(
    rooms: RoomService,
    request: Any,
    conv: Conversation,
    source: RoomAgent,
    target: HandoffTarget,
    brief: str,
    *,
    stop_background: bool,
    stop_turn: bool,
) -> RoomAgent:
    """Switch a chat's own agent that works in the chat's folder, with no copy of its own.

    The new agent joins as a room agent would, on a branch made from a snapshot of the folder,
    unsaved files included; the folder itself is not touched.
    """

    app = request.app
    room = conv.id
    adder = source.added_by
    assert adder is not None
    if room in _switching:
        raise ZofNeutralError(SWITCH_UNDER_WAY, code=ErrorCode.CONFLICT)
    _switching.add(room)
    try:
        # New input waits ("try again") until the new agent has started on the chat's work.
        with room_joining(room):
            created = await _switch_chat_held(
                rooms,
                request,
                conv,
                source,
                target,
                brief,
                stop_background=stop_background,
                stop_turn=stop_turn,
            )
    finally:
        _switching.discard(room)
    notice = await _announce(rooms, room, source, created, adder)
    _first_turn(rooms, app, room, created, brief, adder, notice)
    return created


async def _switch_chat_held(
    rooms: RoomService,
    request: Any,
    conv: Conversation,
    source: RoomAgent,
    target: HandoffTarget,
    brief: str,
    *,
    stop_background: bool,
    stop_turn: bool,
) -> RoomAgent:
    from zof_neutral.server.schemas import SessionGitOptions

    app = request.app
    room = conv.id
    adder = source.added_by
    assert adder is not None
    _check_brief(brief)
    _ready(source, conv)
    if target.host_id is not None and target.host_id != conv.host_id:
        raise ZofNeutralError(SWITCH_SAME_COMPUTER, code=ErrorCode.CONFLICT)
    if target.model is not None:
        await _check_model(app, conv.host_id, target.harness, target.model)
    await _settled(rooms, app, room, source, stop_background=stop_background, stop_turn=stop_turn)
    # Refused before anything runs: the kind and name are checked before the join.
    await asyncio.to_thread(
        rooms._new_agent,
        conv,
        adder,
        target.harness,
        target.model,
        name=target.name,
        agent_store=getattr(app.state, "agent_store", None),
    )
    agent = await rooms.add(
        conv,
        adder,
        target.harness,
        target.model,
        name=target.name,
        agent_store=getattr(app.state, "agent_store", None),
        app=app,
    )
    failed = f"Couldn't save {source.name}'s work, so nothing was switched."
    try:
        snap = await _step(
            rooms,
            app,
            source,
            "snapshot",
            {"ref": f"refs/neutral/{room}/{source.key}", "base": ""},
            failed,
        )
        commit = snap.get("commit")
        if not isinstance(commit, str):
            raise ZofNeutralError(f"{failed} Try again.", code=ErrorCode.CONFLICT)
        # Named by the snapshot, so a retry after a failed switch never meets its old branch.
        branch = f"neutral/{room}/{agent.key}-{commit[:12]}"
        made = await _step(
            rooms, app, source, "branch_from", {"commit": commit, "branch": branch}, failed
        )
        if made.get("commit") != commit:
            raise ZofNeutralError(f"{failed} Try again.", code=ErrorCode.CONFLICT)
        async with rooms._member_locks.setdefault(room, asyncio.Lock()):
            fresh = await asyncio.to_thread(rooms.store.get_conversation, room) or conv
            joined = next((a for a in room_members(fresh.labels) if a.key == agent.key), None)
            if joined is None or joined.added_at != agent.added_at or joined.session_id:
                raise ZofNeutralError(
                    f"{agent.name} changed while the switch ran, so nothing was switched. "
                    "Try again.",
                    code=ErrorCode.CONFLICT,
                )
            created = await rooms._create_member(
                request,
                fresh,
                joined,
                git=SessionGitOptions(branch_name=branch, existing_branch=True),
                # The snapshot's repository, where the branch was made.
                workspace=fresh.workspace,
            )
            await _starts_from(rooms, created, commit)
            # Only now do untagged messages go to it: it runs on the chat's work.
            await asyncio.to_thread(
                _save_source, rooms, room, replace(source, idle=True, handed_to=created.key)
            )
    except BaseException:
        with contextlib.suppress(Exception):
            await asyncio.to_thread(_save_source, rooms, room, source)
        with contextlib.suppress(Exception):
            await rooms.remove(app, conv, adder, agent.key)
        raise
    return created


async def _stop_source(app: Any, source: RoomAgent) -> bool:
    """Stop the source's process, so nothing typed into it runs; whether the stop was sent."""
    from starlette.datastructures import Headers

    from zof_neutral.server.schemas import SessionEventInput
    from zof_neutral.server.startup_inputs import StartupInputContext

    dispatch = getattr(app.state, "post_session_event", None)
    if dispatch is None or source.session_id is None or source.added_by is None:
        return False
    context = StartupInputContext(app, Headers({}), source.added_by, uuid4().hex)
    try:
        await dispatch(context, source.session_id, SessionEventInput(type="stop_session"))
    except Exception:
        _logger.warning("could not stop handed-off agent %s", source.session_id, exc_info=True)
        return False
    return True


async def _close_terminals(rooms: RoomService, source: RoomAgent) -> bool:
    """Close every terminal of the source on its runner; whether all of them closed.

    Uses the runner's terminal list and close routes, so an older runner works too.
    """
    from zof_neutral.server.routes._sessions.helpers import (
        _publish_and_persist_resource_event,
    )

    session = source.session_id
    if session is None:
        return False
    path = f"/v1/sessions/{session}/resources/terminals"
    try:
        client = await rooms._runner(session)
        if client is None:
            return False
        listed = await client.get(path, params={"limit": "1000"}, timeout=10.0)
        page = listed.json() if listed.status_code == 200 else None
        items = page.get("data") if isinstance(page, dict) else None
        if not isinstance(items, list) or (isinstance(page, dict) and page.get("has_more")):
            return False
        ids = [item.get("id") for item in items if isinstance(item, dict)]
        closed = True
        for terminal in ids:
            if not isinstance(terminal, str) or not terminal:
                closed = False
                continue
            answer = await client.delete(f"{path}/{terminal}", timeout=10.0)
            if answer.status_code == 404:
                continue
            if answer.status_code >= 400:
                closed = False
                continue
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    _publish_and_persist_resource_event,
                    session,
                    "session.resource.deleted",
                    terminal,
                    "terminal",
                    rooms.store,
                )
        return closed
    except Exception:
        _logger.warning("could not close handed-off agent's terminals %s", session, exc_info=True)
        return False


def _require_collaboration(rooms: RoomService) -> None:
    if not rooms.collaboration:
        raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)


def _save_source(rooms: RoomService, room: str, agent: RoomAgent) -> None:
    """Record whether *agent* handed its work on; the room's own agent keeps it on the room."""
    if not agent.default:
        rooms._save_agent(room, agent)
        return
    if agent.idle:
        rooms.store.set_labels(room, {MAIN_HANDED_LABEL: agent.handed_to or ""})
    else:
        rooms.store.delete_label(room, MAIN_HANDED_LABEL)
    publish_members_changed(room)


async def _own_agent(rooms: RoomService, conv: Conversation, viewer: str) -> RoomAgent:
    """The room's own agent in its own copy, for the room's owner only, who added it."""
    owner = await asyncio.to_thread(rooms.owner, conv.id)
    # Without accounts there is one person, who owns every room.
    adder = owner if rooms.permissions is not None or owner is not None else viewer
    agent = default_agent(conv, adder, main_lane=True)
    assert agent is not None
    if adder is None or viewer != adder:
        name = "the room's owner"
        if adder is not None:
            name = (await asyncio.to_thread(_display_names, rooms.permissions, [adder]))[adder]
        raise ZofNeutralError(
            f"Only {name}, who owns this room, can switch its agent.", code=ErrorCode.FORBIDDEN
        )
    return agent


async def _member(rooms: RoomService, conv: Conversation, key: str, viewer: str) -> RoomAgent:
    """*key*'s agent, for its adder only: the successor runs and spends as that person."""
    own = default_agent(conv, None)
    if own is not None and key == own.key:
        return await _own_agent(rooms, conv, viewer)
    agent = next((a for a in room_members(conv.labels) if a.key == key), None)
    if agent is None:
        raise ZofNeutralError("That agent isn't in this room.", code=ErrorCode.NOT_FOUND)
    adder = agent.added_by
    if adder is None:
        raise ZofNeutralError(
            "Only the person who added this agent can hand off its work.",
            code=ErrorCode.FORBIDDEN,
        )
    if viewer != adder:
        names = await asyncio.to_thread(_display_names, rooms.permissions, [adder])
        raise ZofNeutralError(
            f"Only {names.get(adder, adder)}, who added this agent, can hand off its work.",
            code=ErrorCode.FORBIDDEN,
        )
    return agent


async def _settled(
    rooms: RoomService,
    app: Any,
    room: str,
    agent: RoomAgent,
    *,
    stop_background: bool,
    stop_turn: bool,
) -> None:
    """Refuse while *agent* works or has a message waiting, or its state can't be read.

    Also while it runs a turn or something in the background, unless the person chose to stop it.
    """
    assert agent.session_id is not None
    if stop_turn:
        await _stop_turn(rooms, app, room, agent)
    try:
        status = await asyncio.to_thread(rooms.agent_status, room, agent)
        waiting = await asyncio.to_thread(
            rooms.store.sessions_with_pending_inputs, [agent.session_id]
        )
        own = await asyncio.to_thread(
            rooms.store.get_conversation, agent.session_id, label_keys=()
        )
    except Exception as exc:
        raise ZofNeutralError(
            f"Couldn't read {agent.name}'s status, so nothing was handed off. Try again.",
            code=ErrorCode.CONFLICT,
        ) from exc
    if status == "working":
        raise ZofNeutralError(
            f"{agent.name} is working on a turn. Handing off would stop it.",
            code=ErrorCode.AGENT_WORKING,
        )
    if waiting:
        raise ZofNeutralError(
            f"{agent.name} has a message waiting. Hand off once it has run, "
            "or press Stop to clear it.",
            code=ErrorCode.CONFLICT,
        )
    if stop_background or own is None:
        return
    running = _still_running(agent, own)
    if running is not None:
        raise ZofNeutralError(
            f"{running} Handing off would stop it.", code=ErrorCode.BACKGROUND_WORK_RUNNING
        )


async def _stop_turn(rooms: RoomService, app: Any, room: str, agent: RoomAgent) -> None:
    """End *agent*'s running turn, as the strip's Stop does, and wait until it has ended."""
    from zof_neutral.server.neutral_room_lanes import _interrupt

    if await asyncio.to_thread(rooms.agent_status, room, agent) != "working":
        return
    assert agent.added_by is not None
    refusal = await _interrupt(rooms, app, room, agent, agent.added_by)
    if refusal is not None:
        raise refusal
    deadline = time.monotonic() + _TURN_STOP_S
    while await asyncio.to_thread(rooms.agent_status, room, agent) == "working":
        if time.monotonic() >= deadline:
            raise ZofNeutralError(
                f"{agent.name} didn't stop its turn, so nothing was handed off. Try again.",
                code=ErrorCode.CONFLICT,
            )
        await asyncio.sleep(_TURN_POLL_S)


def _still_running(agent: RoomAgent, own: Conversation) -> str | None:
    """What *agent* runs in the background, in a sentence; ``None`` only when it is surely nothing.

    The flag alone can miss a command: some kinds never report one, an older Claude Code
    can't, and its status file may never be found. Its last turn's count then still hints at it.
    """
    from zof_neutral.server.routes._sessions.common import (
        _session_background_task_count_cache,
        _session_background_tasks_cache,
    )

    count = _session_background_task_count_cache.get(own.id, 0)
    if has_background_work(own):
        tasks = _session_background_tasks_cache.get(own.id) or []
        command = _command_words(tasks[0].command) if count == len(tasks) == 1 else None
        if command:
            return f"{agent.name} still has a command running: {command}."
        return f"{agent.name} still has something running in the background."
    reported = agent.harness in REPORTS_BACKGROUND_WORK and own.background_work_running is not None
    if reported and count == 0:
        return None
    return f"Neutral can't tell whether {agent.name} is still running something."


def _command_words(command: str | None) -> str | None:
    """The plain words a single command opens with, e.g. ``"npm run build"``.

    Options, variables and addresses are left out, as secrets usually sit there. Several
    commands in one line give ``None``: the first words could name one that has ended.
    """
    from zof_neutral.telemetry.process_logging import redact_log_text

    if not command or _SEVERAL_COMMANDS.search(command.strip()):
        return None
    words = list(itertools.takewhile(_COMMAND_WORD.fullmatch, command.split()))[:3]
    text = " ".join(words)
    if not text or redact_log_text(text, include_whitespace_credentials=True) != text:
        return None
    return text


def _ready(agent: RoomAgent, conv: Conversation) -> None:
    if agent.idle:
        successor = next(
            (a.name for a in room_members(conv.labels) if a.key == agent.handed_to),
            "another agent",
        )
        raise ZofNeutralError(
            f"{agent.name} already handed its work to {successor}.", code=ErrorCode.CONFLICT
        )
    if agent.session_id is None:
        raise ZofNeutralError(
            f"{agent.name} hasn't started work yet, so there's nothing to hand off.",
            code=ErrorCode.CONFLICT,
        )


def _check_brief(brief: str) -> None:
    if len(brief) > BRIEF_CAP:
        raise ZofNeutralError(
            f"This brief is {len(brief):,} characters; the limit is {BRIEF_CAP:,}. "
            "Shorten it, then press Start.",
            code=ErrorCode.INVALID_INPUT,
        )
    if not brief.strip():
        raise ZofNeutralError(
            "Write a brief for the next agent, then press Start.", code=ErrorCode.INVALID_INPUT
        )


def _check_host(app: Any, host_id: str | None, person: str) -> None:
    hosts = getattr(getattr(app, "state", None), "host_store", None)
    host = hosts.get_host(host_id) if hosts is not None and host_id else None
    if host is None or host.user_id != person:
        raise ZofNeutralError("That computer isn't one of yours.", code=ErrorCode.NOT_FOUND)


async def handoff_models(
    rooms: RoomService, app: Any, conv: Conversation, key: str, viewer: str, harness: str
) -> list[dict[str, str]]:
    """The models the room's computer confirms *harness* offers, for who may hand *key* off."""
    _require_collaboration(rooms)
    await _member(rooms, conv, key, viewer)
    choices, _ = await _offered_models(app, conv.host_id, harness)
    return choices


async def _offered_models(
    app: Any, host_id: str | None, harness: str
) -> tuple[list[dict[str, str]], set[str]]:
    """One choice per model the room's computer lists for *harness*, and every id it accepts.

    A catalog row can name one model twice (an alias ``id`` and its full ``model``); it is
    listed once, and either name is accepted.
    """
    registry = getattr(getattr(app, "state", None), "host_registry", None)
    connection = registry.get(host_id) if registry is not None and host_id else None
    if registry is None or connection is None:
        raise ZofNeutralError(
            "This room's computer is offline, so Neutral can't check its models.",
            code=ErrorCode.CONFLICT,
        )
    try:
        answer = await request_host_model_options(
            host_registry=registry,
            host_conn=connection,
            harness=harness,
            timeout_s=_MODEL_CHECK_S,
        )
    except (ConnectionError, TimeoutError) as exc:
        raise ZofNeutralError(
            "Neutral couldn't check the models on this room's computer. Try again.",
            code=ErrorCode.CONFLICT,
        ) from exc
    rows = answer.get("models") if answer.get("status") == "ok" else None
    if not isinstance(rows, list):
        raise ZofNeutralError(
            "This room's computer couldn't list its models.", code=ErrorCode.CONFLICT
        )
    named: dict[str, str] = {}
    accepted: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        ids = [value for value in (row.get("id"), row.get("model")) if isinstance(value, str)]
        ids = [value for value in ids if value]
        if not ids or ids[0] in accepted:
            accepted.update(ids)
            continue
        name = row.get("displayName")
        named[ids[0]] = name if isinstance(name, str) and name else ids[0]
        accepted.update(ids)
    routable = answer.get("routable_models")
    for value in routable if isinstance(routable, list) else []:
        if isinstance(value, str) and value and value not in accepted:
            named[value] = value
            accepted.add(value)
    return [{"id": model, "name": name} for model, name in named.items()], accepted


async def _check_model(app: Any, host_id: str | None, harness: str, model: str) -> None:
    """Refuse *model* unless the computer *host_id* says *harness* offers it there."""
    try:
        _, accepted = await _offered_models(app, host_id, harness)
    except ZofNeutralError as exc:
        raise ZofNeutralError(
            f"Neutral can't confirm the model {model}: {exc.message}", code=exc.code
        ) from exc
    if model not in accepted:
        raise ZofNeutralError(
            f"{room_agent_title(harness)} can't use the model {model} on this room's computer. "
            "Pick another model.",
            code=ErrorCode.INVALID_INPUT,
        )


async def _step(
    rooms: RoomService,
    app: Any,
    agent: RoomAgent,
    step: str,
    payload: dict[str, Any],
    failed: str,
) -> dict[str, Any]:
    """The source runner's answer to *step*; any other outcome refuses with a sentence."""
    assert agent.session_id is not None
    answer = await rooms._runner_call(agent.session_id, step, payload)
    if answer is None:
        if app is not None and await rooms._start_wake(app, agent.session_id):
            raise RetryLater(f"{agent.name}'s computer is waking up. Try again in a moment.")
        raise ZofNeutralError(
            f"{agent.name}'s computer isn't connected, so its work can't be handed off. "
            "Start it, then try again.",
            code=ErrorCode.CONFLICT,
        )
    if answer.get("missing_step"):
        raise ZofNeutralError(
            f"{agent.name}'s computer couldn't hand off its work: it runs an older "
            "Neutral. Update it, then try again.",
            code=ErrorCode.CONFLICT,
        )
    error = answer.get("error")
    if error:
        raise ZofNeutralError(f"{failed} {error}", code=ErrorCode.CONFLICT)
    return answer


async def _push(rooms: RoomService, app: Any, source: RoomAgent, branch: str) -> None:
    failed = f"Couldn't push {source.name}'s work to the remote, so nothing was handed off."
    pushed = await _step(rooms, app, source, "push_branch", {"branch": branch}, failed)
    if pushed.get("reason") == "no_remote":
        raise ZofNeutralError(HANDOFF_NEEDS_REMOTE, code=ErrorCode.CONFLICT)
    if pushed.get("reason") == "secrets":
        raise ZofNeutralError(
            f"{failed} Its branch has a commit that changes a file that looks like a secret "
            "(such as .env). Take that commit off the branch, then try again.",
            code=ErrorCode.CONFLICT,
        )
    if pushed.get("pushed") is not True:
        raise ZofNeutralError(f"{failed} Try again.", code=ErrorCode.CONFLICT)
    raise ZofNeutralError(OTHER_HOST_NOT_READY, code=ErrorCode.CONFLICT)


async def _draft_text(
    rooms: RoomService, app: Any, conv: Conversation, agent: RoomAgent, *, with_diff: bool
) -> str:
    unread = f"Couldn't read {agent.name}'s work for the brief."
    snap = await _step(
        rooms,
        app,
        agent,
        "snapshot",
        {
            "ref": f"refs/neutral/{conv.id}/{agent.key}",
            "base": room_settings(conv.labels).base or "",
        },
        unread,
    )
    commit, base = snap.get("commit"), snap.get("base")
    if not isinstance(commit, str) or not isinstance(base, str):
        raise ZofNeutralError(f"{unread} Try again.", code=ErrorCode.CONFLICT)
    files: list[Any] = []
    if base != commit:
        found = await _step(rooms, app, agent, "diff", {"from": base, "to": commit}, unread)
        listed = found.get("files")
        # Never a brief that says "no files changed" because the answer was unreadable.
        if not isinstance(listed, list):
            raise ZofNeutralError(f"{unread} Try again.", code=ErrorCode.CONFLICT)
        files = [f for f in listed if isinstance(f, dict) and isinstance(f.get("path"), str)]
    stats = [FileStat(f["path"], _count(f.get("added")), _count(f.get("removed"))) for f in files]
    diffs = [FileDiff(f["path"], str(f.get("patch") or "")) for f in files]
    lines = await asyncio.to_thread(_brief_lines, rooms, conv, agent)
    last_check = await asyncio.to_thread(_last_check, rooms, conv.id)
    brief = build_brief(lines, agent=agent.key, files=stats, last_check=last_check)
    return render_brief(brief, with_diff=with_diff, diff_files=diffs)


def _count(value: object) -> int | None:
    return value if type(value) is int else None


def _brief_lines(rooms: RoomService, conv: Conversation, agent: RoomAgent) -> list[BriefLine]:
    """The room messages that gave *agent* work, then its own replies, oldest first."""
    assert agent.session_id is not None
    agents = rooms.room_agents(conv)
    rows = rooms.store.list_items(conv.id, order="desc", type="message", limit=_ROOM_MESSAGES)
    asked = []
    for item in reversed(rows.data):
        if not _readable(item, "user"):
            continue
        text: str | None = _item_text(item)
        if item.response_id.startswith(ROOM_REQUEST_RESPONSE_PREFIX):
            # Only what was approved may become the next agent's goal, not the whole message.
            text = approved_text(rooms.store, conv.id, item.id, agent.key)
        turns = split_turns(text, agents) if text else []
        # The room's own agent took every untagged message.
        took = agent.default and not turns
        if text and (took or any(t.kind == "agent" and t.target == agent.key for t in turns)):
            asked.append((item, text))
    names = _display_names(
        rooms.permissions, sorted({item.created_by for item, _ in asked if item.created_by})
    )
    own = rooms.store.list_items(
        agent.session_id, order="desc", type="message", limit=_AGENT_MESSAGES
    )
    replies = [item for item in reversed(own.data) if _readable(item, "assistant")]
    return [
        *(
            BriefLine(names.get(item.created_by or "", "Someone"), text, to=agent.key)
            for item, text in asked
        ),
        *(brief_line(item, agent.name, by=agent.key) for item in replies),
    ]


def _readable(item: ConversationItem, role: str) -> bool:
    data = item.data
    return (
        isinstance(data, MessageData)
        and data.role == role
        and not data.is_meta
        and data.phase != "commentary"
        and item.response_id != PENDING_INPUT_RESPONSE_ID
    )


def _last_check(rooms: RoomService, room: str) -> str | None:
    rows = rooms.store.list_items(room, order="desc", type="message", limit=_ROOM_MESSAGES)
    for item in rows.data:
        data = item.data
        if isinstance(data, MessageData) and data.role == "assistant" and data.agent == "zof":
            text = _item_text(item)
            if text.startswith(_CHECK_RESULTS):
                return text
    return None
