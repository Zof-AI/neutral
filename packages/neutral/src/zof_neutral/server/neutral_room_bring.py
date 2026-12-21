"""Bring a person's own Claude Code or Codex session into a room as a new room agent.

The local session is read through the existing import path into memory only; its folder is
copied by the room's runner into the room's repository, and both stay as they were.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.neutral_room_brief import (
    BriefLine,
    FileStat,
    build_brief,
    estimate_tokens,
    render_brief,
)
from zof_neutral.server.neutral_room_folder import RetryLater
from zof_neutral.server.neutral_room_handoff import (
    HandoffTarget,
    _check_brief,
    _check_host,
    _check_model,
    _first_turn,
    _require_collaboration,
    _starts_from,
)
from zof_neutral.server.neutral_rooms import RoomAgent, _display_names, room_members
from zof_neutral.stores.entities.conversation import MessageData, parse_item_data
from zof_neutral.telemetry.process_logging import redact_log_text

_logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from zof_neutral.server.neutral_rooms import RoomService
    from zof_neutral.stores.entities import Conversation

BRING_IN_HEADER = (
    "Brought-in work\n"
    "You are continuing work a person started in their own coding agent, outside this room. "
    "This brief comes from that session's messages."
)
OTHER_REPO = "This session's folder isn't in the room's repository. Send the brief alone instead?"
NO_FOLDER = "This session didn't record its folder, so only its brief can come in."
OTHER_COMPUTER = (
    "This session is on another computer than the room's folder, so only its brief can come in."
)
OLDER_COMPUTER = "Update Neutral on the room's computer to bring work in."
NOT_FOUND = "Neutral couldn't find that session on this computer."
_SOURCES = {"claude": "Claude Code", "codex": "Codex"}
CHANGED = "The folder changed since you reviewed it. Review it again, then press Start."
NOT_REVIEWED = "Review the session's work first, then press Start."
MASKED = "[REDACTED]"
_PEM = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY"
    r"(?: BLOCK)?-----|\Z)",
    re.DOTALL,
)
_AWS_KEY = re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA|AIPA)[0-9A-Z]{16}\b")
# Long runs mixing upper case, lower case and digits; commit ids (hex), words and paths stay.
_HIGH_ENTROPY = re.compile(
    r"(?<![A-Za-z0-9_\-])(?=[A-Za-z0-9_\-+=]*[A-Z])(?=[A-Za-z0-9_\-+=]*[a-z])"
    r"(?=[A-Za-z0-9_\-+=]*[0-9])[A-Za-z0-9_\-+=]{32,}"
)
_SHA = re.compile(r"[0-9a-f]{40}")
_LOCAL = "local"
_GOAL_LATEST = 4


@dataclass(frozen=True)
class LocalSession:
    """One session read from the person's own computer; nothing of it is stored."""

    source: str
    session_id: str
    host_id: str
    workspace: str | None
    items: tuple[dict[str, Any], ...]


async def read_local_session(app: Any, host_id: str, source: str, session_id: str) -> LocalSession:
    """Read one session from *host_id* through the import path, without saving it."""
    from zof_neutral.server.routes.imports import _stream_local_sessions_from_host
    from zof_neutral.session_import.models import MAX_IMPORT_ITEMS

    registry = getattr(app.state, "host_registry", None)
    connection = registry.get(host_id) if registry is not None else None
    if registry is None or connection is None:
        raise ZofNeutralError(
            "That computer isn't connected, so its session can't be read.",
            code=ErrorCode.CONFLICT,
        )
    async for found in _stream_local_sessions_from_host(
        host_registry=registry,
        host_conn=connection,
        source=source,
        limit=1,
        session_id=session_id,
    ):
        items = found.get("items")
        if found.get("external_session_id") != session_id or not isinstance(items, list):
            continue
        if len(items) > MAX_IMPORT_ITEMS:
            raise ZofNeutralError(
                "This session is too large to bring in.", code=ErrorCode.INVALID_INPUT
            )
        workspace = found.get("workspace")
        return LocalSession(
            source,
            session_id,
            host_id,
            workspace if isinstance(workspace, str) and workspace else None,
            tuple(item for item in items if isinstance(item, dict)),
        )
    raise ZofNeutralError(NOT_FOUND, code=ErrorCode.NOT_FOUND)


def source_name(source: str) -> str:
    return _SOURCES.get(source, source.capitalize())


def _message(raw: dict[str, Any]) -> MessageData | None:
    data = raw.get("data")
    if raw.get("type") != "message" or not isinstance(data, dict):
        return None
    try:
        parsed = parse_item_data("message", data)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, MessageData) or parsed.is_meta or parsed.phase == "commentary":
        return None
    return parsed


def _text(message: MessageData) -> str:
    return "\n".join(
        block["text"]
        for block in message.content
        if isinstance(block, dict)
        and block.get("type") in {"text", "input_text", "output_text"}
        and isinstance(block.get("text"), str)
    ).strip()


def bring_in_lines(items: Sequence[dict[str, Any]], person: str, kind: str) -> list[BriefLine]:
    """The goal (first and latest requests) and the agent's replies, oldest first."""
    asked: list[str] = []
    replies: list[str] = []
    for raw in items:
        message = _message(raw)
        text = _text(message) if message is not None else ""
        if not text or message is None:
            continue
        (asked if message.role == "user" else replies).append(text)
    goal = asked[:1] + asked[1:][-_GOAL_LATEST:]
    return [
        *(BriefLine(person, text, to=_LOCAL) for text in goal),
        *(BriefLine(kind, text, by=_LOCAL) for text in replies),
    ]


def bring_in_brief(
    items: Sequence[dict[str, Any]],
    person: str,
    kind: str,
    files: Sequence[dict[str, Any]],
    *,
    files_come: bool = True,
) -> str:
    """The brief from the session's own messages; secrets in them are masked.

    Without *files_come* only the brief comes in, so it neither lists files nor points to them.
    """
    stats = [
        FileStat(
            str(item["path"]),
            item.get("added") if type(item.get("added")) is int else None,
            item.get("removed") if type(item.get("removed")) is int else None,
        )
        for item in files
        if isinstance(item, dict) and isinstance(item.get("path"), str)
    ]
    brief = build_brief(
        bring_in_lines(items, person, kind), agent=_LOCAL, files=stats, last_check=None
    )
    return mask_secrets(render_brief(brief, header=BRING_IN_HEADER, files_came=files_come))


def mask_secrets(text: str) -> str:
    """Mask keys and tokens a transcript may hold, on top of the log redaction rules."""
    text = _PEM.sub(MASKED, text)
    text = _AWS_KEY.sub(MASKED, text)
    text = _HIGH_ENTROPY.sub(MASKED, text)
    return redact_log_text(text)


def _brief_only_reason(conv: Conversation, session: LocalSession) -> str | None:
    if session.host_id != conv.host_id:
        return OTHER_COMPUTER
    if session.workspace is None:
        return NO_FOLDER
    return None


async def _import(
    rooms: RoomService,
    app: Any,
    conv: Conversation,
    folder: str,
    copy: tuple[str, str, str] | None = None,
) -> dict[str, Any]:
    """The room runner's answer to ``import_folder``; *copy* is the ref, branch and tree."""
    async with rooms._member_locks.setdefault(conv.id, asyncio.Lock()):
        room_folder = await rooms.room_folder(app, conv)
    ref, branch, tree = copy if copy is not None else (None, None, None)
    payload = {
        "folder": folder,
        "room_folder": room_folder,
        "ref": ref,
        "branch": branch,
        "tree": tree,
    }
    answer = await rooms._runner_call(conv.id, "import_folder", payload)
    if answer is None:
        if app is not None and await rooms._start_wake(app, conv.id):
            raise RetryLater("The room's computer is waking up. Try again in a moment.")
        raise ZofNeutralError(
            "The room's computer isn't connected, so the work can't be brought in.",
            code=ErrorCode.CONFLICT,
        )
    if answer.get("missing_step"):
        raise ZofNeutralError(OLDER_COMPUTER, code=ErrorCode.CONFLICT)
    error = answer.get("error")
    if error:
        raise ZofNeutralError(
            f"Couldn't copy the session's work, so nothing came in. {error}",
            code=ErrorCode.CONFLICT,
        )
    if not isinstance(answer.get("same_repo"), bool):
        raise ZofNeutralError(
            "Couldn't read the session's work. Try again.", code=ErrorCode.CONFLICT
        )
    return {**answer, "room_folder": room_folder}


async def _drop(rooms: RoomService, room: str, copied: dict[str, Any]) -> None:
    """Take back a copy's ref and branch after a Start that didn't finish; best effort."""
    try:
        await rooms._runner_call(room, "drop_import", copied)
    except Exception:
        _logger.warning("dropping a brought-in copy failed room=%s", room, exc_info=True)


async def _person(rooms: RoomService, viewer: str) -> str:
    names = await asyncio.to_thread(_display_names, rooms.permissions, [viewer])
    return names.get(viewer, viewer)


async def bring_in_preview(
    rooms: RoomService,
    app: Any,
    conv: Conversation,
    viewer: str,
    host_id: str,
    source: str,
    session_id: str,
    brief_only: bool = False,
) -> dict[str, Any]:
    """The brief a person reviews before Start, and whether the folder can come too.

    With *brief_only* the person sends the brief alone, so the folder isn't read at all.
    """
    _require_collaboration(rooms)
    # First, so nothing about another person's computer is asked or told.
    _check_host(app, host_id, viewer)
    session = await read_local_session(app, host_id, source, session_id)
    reason = _brief_only_reason(conv, session)
    files: list[dict[str, Any]] = []
    withheld: list[str] = []
    tree: str | None = None
    if reason is None and not brief_only:
        assert session.workspace is not None
        checked = await _import(rooms, app, conv, session.workspace)
        tree = checked.get("tree") if isinstance(checked.get("tree"), str) else None
        if checked["same_repo"] and tree is not None:
            listed = checked.get("files")
            files = listed if isinstance(listed, list) else []
            held = checked.get("withheld")
            withheld = [p for p in held if isinstance(p, str)] if isinstance(held, list) else []
        elif checked["same_repo"]:
            # An older runner can't name what it saw, so its copy can't be pinned to it.
            raise ZofNeutralError(OLDER_COMPUTER, code=ErrorCode.CONFLICT)
        else:
            reason = OTHER_REPO
    files_come = reason is None and not brief_only
    text = bring_in_brief(
        session.items,
        await _person(rooms, viewer),
        source_name(source),
        files,
        files_come=files_come,
    )
    return {
        "brief": text,
        "chars": len(text),
        "tokens": estimate_tokens(text),
        "workspace": session.workspace,
        "same_repo": files_come,
        "brief_only_reason": reason,
        "withheld": withheld,
        "tree": tree if files_come else None,
        "files": files,
    }


async def start_bring_in(
    rooms: RoomService,
    request: Any,
    conv: Conversation,
    viewer: str,
    picked: tuple[str, str, str],
    target: HandoffTarget,
    brief: str,
    *,
    tree: str | None,
    brief_only: bool = False,
) -> RoomAgent:
    """The person's Start: copy the session's folder to a branch, then start an agent on it.

    Every refusal comes before the room changes. The agent joins as any added agent does,
    in the room's mode, and runs and spends as *viewer*.
    """
    from zof_neutral.server.schemas import SessionGitOptions

    _require_collaboration(rooms)
    app = request.app
    room = conv.id
    _check_brief(brief)
    if not brief_only and tree is None:
        raise ZofNeutralError(NOT_REVIEWED, code=ErrorCode.INVALID_INPUT)
    if target.host_id not in (None, conv.host_id):
        raise ZofNeutralError(
            "Brought-in work runs on the room's computer.", code=ErrorCode.CONFLICT
        )
    host_id, source, session_id = picked
    _check_host(app, host_id, viewer)
    if target.model is not None:
        await _check_model(app, conv.host_id, target.harness, target.model)
    # Refused before anything is copied: the kind and name are checked first.
    planned = await asyncio.to_thread(
        rooms._new_agent,
        conv,
        viewer,
        target.harness,
        target.model,
        name=target.name,
        agent_store=getattr(app.state, "agent_store", None),
    )
    # Read again here: the folder is the one the session recorded, never one a client names.
    session = await read_local_session(app, host_id, source, session_id)
    git = None
    commit: str | None = None
    written: dict[str, Any] | None = None
    if not brief_only:
        reason = _brief_only_reason(conv, session)
        if reason is not None:
            raise ZofNeutralError(
                f"{reason} Send the brief alone instead?", code=ErrorCode.CONFLICT
            )
        assert session.workspace is not None
        # A fresh name each Start, so a retry never meets a branch an earlier try left.
        token = uuid4().hex[:12]
        ref, branch = (
            f"refs/neutral/{room}/import-{token}",
            f"neutral/{room}/{planned.key}-{token}",
        )
        assert tree is not None
        copied = await _import(rooms, app, conv, session.workspace, (ref, branch, tree))
        if not copied["same_repo"]:
            raise ZofNeutralError(OTHER_REPO, code=ErrorCode.CONFLICT)
        if copied.get("changed") is True:
            # Nothing was written; the person reviews the new listing before any copy.
            raise ZofNeutralError(CHANGED, code=ErrorCode.FOLDER_CHANGED)
        made = copied.get("commit")
        if not isinstance(made, str) or not _SHA.fullmatch(made):
            raise ZofNeutralError(
                "Couldn't copy the session's work. Try again.", code=ErrorCode.CONFLICT
            )
        commit = made
        written = {
            "room_folder": copied["room_folder"],
            "ref": ref,
            "branch": branch,
            "commit": commit,
        }
        git = SessionGitOptions(branch_name=branch, existing_branch=True)
    try:
        agent = await rooms.add(
            conv,
            viewer,
            target.harness,
            target.model,
            name=target.name,
            agent_store=getattr(app.state, "agent_store", None),
            app=app,
        )
    except BaseException:
        if written is not None:
            await _drop(rooms, room, written)
        raise
    try:
        async with rooms._member_locks.setdefault(room, asyncio.Lock()):
            fresh = await asyncio.to_thread(rooms.store.get_conversation, room) or conv
            joined = next((a for a in room_members(fresh.labels) if a.key == agent.key), None)
            if joined is None or joined.added_at != agent.added_at or joined.session_id:
                raise ZofNeutralError(
                    f"{agent.name} changed while it joined, so nothing came in. Try again.",
                    code=ErrorCode.CONFLICT,
                )
            created = await rooms._create_member(request, fresh, joined, git=git)
            if commit is not None:
                await _starts_from(rooms, created, commit)
    except BaseException:
        with contextlib.suppress(Exception):
            await rooms.remove(app, conv, viewer, agent.key)
        if written is not None:
            await _drop(rooms, room, written)
        raise
    person = await _person(rooms, viewer)
    kind = source_name(source)
    said = (
        f"{person} brought in the brief of their own {kind} session as {created.name}; "
        "its files stayed on their computer."
        if commit is None
        else f"{person} brought in work from their own {kind} session as {created.name}."
    )
    notice = await rooms.post_zof(room, said)
    _first_turn(rooms, app, room, created, brief, viewer, notice)
    return created
