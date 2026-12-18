"""What every agent in a room has changed, by file and by the agent and person behind it."""

from __future__ import annotations

import asyncio
import contextlib
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF, MAX_TRIAL_AGENTS
from zof_neutral.server.neutral_room_folder import stored_folder
from zof_neutral.server.neutral_rooms import (
    SNAPSHOT_LABEL,
    RoomAgent,
    _display_names,
    room_settings,
)

if TYPE_CHECKING:
    from zof_neutral.stores.entities import Conversation
    from zof_neutral.server.neutral_rooms import RoomService

# Open tabs re-read together after a turn; they share one read of the agents' copies.
_FRESH_S = 2.0
# Last reads kept for sleeping rooms; the oldest go first.
_KEPT_ROOMS = 200
NEEDS_UPDATE = "Update Neutral on the room's computer to see this agent's changes."
NOT_READABLE = "The room's computer isn't connected."
NO_AUTHOR = "That agent has no changes in this room."

Change = Literal["added", "modified", "deleted"]


class ChangeAuthor(BaseModel):
    """An agent with work in the room, and the person who added it."""

    key: str
    name: str
    harness: str
    added_by: str | None
    added_by_name: str | None
    # The work listed here; an undo names it, so it never puts back files nobody was shown.
    commit: str
    # Whether the viewer may put this agent's files back now, and if not, why.
    can_undo: bool = False
    undo_blocked: str | None = None
    files: int
    # Files past the listing's limit.
    more: int = 0


class FileAuthor(BaseModel):
    """One agent's change to a file; counts are ``None`` for a binary file."""

    key: str
    change: Change
    additions: int | None
    deletions: int | None
    # Differs whenever the agent's version of the file does.
    version: str


class ChangedFile(BaseModel):
    path: str
    authors: list[FileAuthor]


class UnavailableAuthor(BaseModel):
    """An agent whose work couldn't be read, and why; never shown as "no changes"."""

    key: str
    name: str
    reason: str


class RoomChanges(BaseModel):
    """Work not landed yet, read at ``as_of``."""

    authors: list[ChangeAuthor]
    files: list[ChangedFile]
    unavailable: list[UnavailableAuthor]
    as_of: str | None


class RevisionText(BaseModel):
    """A file's text at one commit; ``text`` is ``None`` when it is missing or binary."""

    text: str | None
    binary: bool
    missing: bool


class RoomFileChange(BaseModel):
    """One agent's version of a file beside the version its work started from."""

    path: str
    author: str
    before: RevisionText
    after: RevisionText


@dataclass(frozen=True)
class AgentWork:
    """What one agent's copy changes: its last commit, where it started, and its files."""

    commit: str
    base: str
    files: list[dict[str, Any]]
    more: int = 0


@dataclass(frozen=True)
class RoomWork:
    """Every agent's work as last read, and why some couldn't be."""

    work: dict[str, AgentWork]
    unavailable: dict[str, str]
    as_of: str | None
    read_at: float = 0.0


def merge_changes(work: dict[str, AgentWork]) -> list[ChangedFile]:
    """One entry per path, naming every agent that changed it, in path order."""
    files: dict[str, list[FileAuthor]] = {}
    for key, agent in work.items():
        for file in agent.files:
            files.setdefault(file["path"], []).append(
                FileAuthor(
                    key=key,
                    change=file["change"],
                    additions=file["additions"],
                    deletions=file["deletions"],
                    version=file["version"],
                )
            )
    return [ChangedFile(path=path, authors=files[path]) for path in sorted(files)]


def _agent_work(answer: object) -> AgentWork | None:
    """The runner's answer for one agent, or ``None`` when it isn't one we can trust."""
    if not isinstance(answer, dict):
        return None
    commit, base, listed = answer.get("commit"), answer.get("base"), answer.get("files")
    if not (isinstance(commit, str) and isinstance(base, str) and isinstance(listed, list)):
        return None
    files = []
    for file in listed:
        if not isinstance(file, dict) or not isinstance(file.get("path"), str):
            return None
        if file.get("change") not in ("added", "modified", "deleted"):
            return None
        files.append(
            {
                "path": file["path"],
                "change": file["change"],
                "additions": _count(file.get("additions")),
                "deletions": _count(file.get("deletions")),
                "version": str(file.get("version") or ""),
            }
        )
    return AgentWork(commit, base, files, _count(answer.get("more")) or 0)


def _count(value: object) -> int | None:
    return value if type(value) is int else None


class RoomChangesReader:
    """Reads the agents' copies through any awake one; they all share the room's repository."""

    def __init__(self, rooms: RoomService) -> None:
        self.rooms = rooms
        self._last: dict[str, RoomWork] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def changes(
        self, conv: Conversation, viewer: str | None = None, *, refusal: str | None = None
    ) -> RoomChanges:
        """The listing for *viewer*; *refusal* turns undo off for a request no person made."""
        from zof_neutral.server.neutral_room_undo import undo_blocked

        everyone = self.rooms.room_agents(conv)
        agents = self._writers(conv)
        read = await self.read(conv)

        def blocked(agent: RoomAgent) -> str | None:
            if self.rooms._working.get((conv.id, agent.key)):
                why: str | None = f"{agent.name} is working. Undo when its turn ends."
            else:
                why = undo_blocked(everyone, agent, viewer)
            return why if why is not None or refusal is None else refusal

        names = await asyncio.to_thread(
            _display_names,
            self.rooms.permissions,
            sorted({agent.added_by for agent in agents if agent.added_by}),
        )
        return RoomChanges(
            authors=[
                ChangeAuthor(
                    key=agent.key,
                    name=agent.name,
                    harness=agent.harness,
                    added_by=agent.added_by,
                    added_by_name=names.get(agent.added_by or "", agent.added_by),
                    commit=read.work[agent.key].commit,
                    can_undo=blocked(agent) is None,
                    undo_blocked=blocked(agent),
                    files=len(read.work[agent.key].files) + read.work[agent.key].more,
                    more=read.work[agent.key].more,
                )
                for agent in agents
                if agent.key in read.work
            ],
            files=merge_changes(read.work),
            unavailable=[
                UnavailableAuthor(key=agent.key, name=agent.name, reason=reason)
                for agent in agents
                if (reason := read.unavailable.get(agent.key)) is not None
            ],
            as_of=read.as_of,
        )

    async def file(self, conv: Conversation, path: str, key: str) -> RoomFileChange:
        """Both sides of *key*'s change to *path*."""
        read = await self.read(conv)
        work = read.work.get(key)
        if work is None:
            reason = read.unavailable.get(key)
            if reason is not None:
                raise ZofNeutralError(reason, code=ErrorCode.CONFLICT)
            raise ZofNeutralError(NO_AUTHOR, code=ErrorCode.NOT_FOUND)
        if not any(file["path"] == path for file in work.files):
            raise ZofNeutralError("That agent hasn't changed this file.", code=ErrorCode.NOT_FOUND)
        agents = self._writers(conv)
        before, after = await asyncio.gather(
            self._text(conv.id, agents, key, work.base, path),
            self._text(conv.id, agents, key, work.commit, path),
        )
        return RoomFileChange(path=path, author=key, before=before, after=after)

    def forget(self, room: str) -> None:
        """Read again next time, e.g. once an undo changed a copy."""
        last = self._last.get(room)
        if last is not None:
            self._last[room] = RoomWork(last.work, last.unavailable, last.as_of)

    async def read(self, conv: Conversation) -> RoomWork:
        if not self.rooms.collaboration:
            raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)
        room = conv.id
        async with self._locks.setdefault(room, asyncio.Lock()):
            agents = self._writers(conv)
            last = self._last.get(room)
            if (
                last is not None
                and time.monotonic() - last.read_at < _FRESH_S
                and {a.key for a in agents} == set(last.work) | set(last.unavailable)
            ):
                return last
            read = await self._read(conv, agents, last)
            self._last.pop(room, None)
            self._last[room] = read
            while len(self._last) > _KEPT_ROOMS:
                self._last.pop(next(iter(self._last)))
            return read

    def _writers(self, conv: Conversation) -> list[RoomAgent]:
        """Agents with a copy of their own; one that handed off shares its successor's."""
        return [
            agent
            for agent in self.rooms.room_agents(conv)
            if agent.session_id is not None and agent.session_id != conv.id and not agent.idle
        ][:MAX_TRIAL_AGENTS]

    async def _read(
        self, conv: Conversation, agents: list[RoomAgent], last: RoomWork | None
    ) -> RoomWork:
        room = conv.id
        now = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        if not agents:
            return RoomWork({}, {}, now, time.monotonic())
        snaps = await asyncio.gather(*(self._commit(room, agent) for agent in agents))
        commits = {a.key: commit for a, (commit, _) in zip(agents, snaps, strict=True) if commit}
        awake = [a.session_id for a, (_, live) in zip(agents, snaps, strict=True) if live]
        unavailable = {
            a.key: "This agent hasn't finished a turn yet." for a in agents if a.key not in commits
        }
        if not commits:
            return RoomWork({}, unavailable, now, time.monotonic())
        payload = {
            "room": room,
            "commits": commits,
            "folder": stored_folder(conv.labels) or conv.workspace or "",
            "base": room_settings(conv.labels).base or "",
        }
        answer = None
        for session in [*awake, room]:
            found = await self.rooms._runner_call(session or room, "room_work", payload)
            answer = found or answer
            if found is not None and "work" in found:
                break
        listed = answer.get("work") if answer is not None else None
        if not awake and listed is None and last is not None and last.work:
            # Everyone is asleep, so nothing has changed since the last read; its time says so.
            kept = {key: work for key, work in last.work.items() if key in commits}
            missing = {key: NOT_READABLE for key in commits if key not in kept}
            return RoomWork(kept, unavailable | missing, last.as_of, time.monotonic())
        work: dict[str, AgentWork] = {}
        for key in commits:
            one = listed.get(key) if isinstance(listed, dict) else None
            read = _agent_work(one)
            if read is not None:
                work[key] = read
            else:
                unavailable[key] = _reason(answer, one)
        return RoomWork(work, unavailable, now, time.monotonic())

    async def _commit(self, room: str, agent: RoomAgent) -> tuple[str | None, bool]:
        """The agent's copy as it is now, else as its last turn left it; and if it is awake."""
        assert agent.session_id is not None
        # Its own ref: the turn's snapshot ref is what conflict checks and Land read.
        snap = await self.rooms._runner_call(
            agent.session_id, "snapshot", {"ref": f"refs/neutral/view/{room}/{agent.key}"}
        )
        commit = snap.get("commit") if snap else None
        if isinstance(commit, str):
            return commit, True
        labels = await asyncio.to_thread(
            self.rooms.store.get_labels, agent.session_id, (SNAPSHOT_LABEL,)
        )
        return labels.get(SNAPSHOT_LABEL) or None, snap is not None

    async def _text(
        self, room: str, agents: list[RoomAgent], key: str, commit: str, path: str
    ) -> RevisionText:
        sessions = sorted([(agent.key != key, agent.session_id or room) for agent in agents])
        answer = None
        for session in [*(session for _, session in sessions), room]:
            found = await self.rooms._runner_call(
                session, "file_at", {"commit": commit, "path": path}
            )
            answer = found or answer
            if found is not None and "error" not in found:
                break
        if answer is None:
            raise ZofNeutralError(NOT_READABLE, code=ErrorCode.CONFLICT)
        with contextlib.suppress(ValueError):
            return RevisionText.model_validate(answer)
        raise ZofNeutralError(_reason(answer, None), code=ErrorCode.CONFLICT)


def _reason(answer: dict[str, Any] | None, one: object) -> str:
    if answer is None:
        return NOT_READABLE
    if answer.get("missing_step"):
        return NEEDS_UPDATE
    for part in (one, answer):
        error = part.get("error") if isinstance(part, dict) else None
        if isinstance(error, str) and error:
            return error
    return "This agent's changes couldn't be read. Try again."
