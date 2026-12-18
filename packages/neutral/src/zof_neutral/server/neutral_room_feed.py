"""The room's activity, newest first: who changed, landed, handed off or undid what."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from zof_neutral.stores.entities.conversation import ConversationItem, ResourceEventData
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF
from zof_neutral.server.neutral_room_land import LAND_ENDED_EVENT, LANDED_EVENT
from zof_neutral.server.neutral_rooms import (
    CHANGES_EVENT,
    CONFLICTS_EVENT,
    HANDOFF_EVENT,
    LOCAL_CONFLICTS_EVENT,
    UNDONE_EVENT,
    RoomAgent,
    _display_names,
)
from zof_neutral.util.uuid import parse_uuid

if TYPE_CHECKING:
    from zof_neutral.stores.entities import Conversation
    from zof_neutral.server.neutral_rooms import RoomService

PAGE = 50
_READ = 100
# A chatty room has many other resource events; stop looking after this many reads.
_MAX_READS = 10
_MAX_FILES = 20
_CONFLICT_EVENTS = (CONFLICTS_EVENT, LOCAL_CONFLICTS_EVENT)

FeedKind = Literal[
    "changed", "conflict", "conflict_cleared", "landed", "land_stopped", "handed_off", "undone"
]


class FeedFile(BaseModel):
    path: str
    change: Literal["added", "modified", "deleted"] | None = None
    additions: int | None = None
    deletions: int | None = None


class FeedAgent(BaseModel):
    key: str
    name: str
    harness: str | None = None


class FeedEntry(BaseModel):
    """One thing that happened. ``person`` did it, or added the agent that did."""

    id: str
    at: int
    kind: FeedKind
    person: str | None = None
    agents: list[FeedAgent] = []
    files: list[FeedFile] = []
    more_files: int = 0
    commit: str | None = None
    branch: str | None = None


class RoomFeed(BaseModel):
    entries: list[FeedEntry]
    # Pass as ``after`` for older entries; ``None`` at the start of the room.
    next: str | None


class _Names:
    """Names for the agents and people in a page of events."""

    def __init__(self, agents: list[RoomAgent], people: dict[str, str]) -> None:
        self.agents = {agent.key: agent for agent in agents}
        self.people = people
        self.seen: dict[str, str] = {}

    def person(self, user_id: object) -> str | None:
        return self.people.get(user_id) if isinstance(user_id, str) else None

    def agent(self, key: object, name: object = None) -> FeedAgent | None:
        if not isinstance(key, str) or not key:
            return None
        now = self.agents.get(key)
        shown = name if isinstance(name, str) and name else None
        shown = shown or (now.name if now else self.seen.get(key, key))
        self.seen.setdefault(key, shown)
        return FeedAgent(key=key, name=shown, harness=now.harness if now else None)

    def adder(self, key: object, at: int) -> str | None:
        """Who added *key*; unknown when the agent under that key joined after *at*."""
        agent = self.agents.get(key) if isinstance(key, str) else None
        if agent is None or agent.added_at > at:
            return None
        return self.person(agent.added_by)


def _files(listed: object) -> tuple[list[FeedFile], int]:
    """The files named in an event; anything that isn't a path in the repository is dropped."""
    files = []
    for file in listed if isinstance(listed, list) else []:
        path = file.get("path") if isinstance(file, dict) else None
        if not isinstance(path, str) or not path or path.startswith(("/", "~")):
            continue
        change = file.get("status")
        files.append(
            FeedFile(
                path=path,
                change=change if change in ("added", "modified", "deleted") else None,
                additions=file["added"] if type(file.get("added")) is int else None,
                deletions=file["removed"] if type(file.get("removed")) is int else None,
            )
        )
    return files[:_MAX_FILES], max(0, len(files) - _MAX_FILES)


def _event(item: ConversationItem) -> tuple[str, dict[str, Any]] | None:
    data = item.data
    if not isinstance(data, ResourceEventData) or not isinstance(data.resource, dict):
        return None
    return data.event_type, data.resource


def _pairs(resource: dict[str, Any]) -> list[dict[str, Any]] | None:
    pairs = resource.get("pairs")
    return [p for p in pairs if isinstance(p, dict)] if isinstance(pairs, list) else None


def _conflict(pairs: list[dict[str, Any]], names: _Names) -> dict[str, Any]:
    keys = list(dict.fromkeys(key for pair in pairs for key in (pair.get("a"), pair.get("b"))))
    paths = {
        file["path"]: file
        for pair in pairs
        for file in pair.get("paths") or []
        if isinstance(file, dict) and isinstance(file.get("path"), str)
    }
    files, more = _files([{"path": path} for path in paths])
    agents = [agent for key in keys if (agent := names.agent(key)) is not None]
    return {"agents": agents, "files": files, "more_files": more}


def _entry(
    item: ConversationItem, event: str, resource: dict[str, Any], names: _Names
) -> FeedEntry | None:
    base: dict[str, Any] = {"id": item.id, "at": item.created_at}
    if event == CHANGES_EVENT:
        agent = names.agent(resource.get("agent_key"), resource.get("agent_name"))
        files, more = _files(resource.get("files"))
        if agent is None or not files:
            return None
        person = names.adder(agent.key, item.created_at)
        return FeedEntry(
            **base, kind="changed", person=person, agents=[agent], files=files, more_files=more
        )
    if event == LANDED_EVENT:
        keys = resource.get("agents")
        agents = [names.agent(key) for key in keys] if isinstance(keys, list) else []
        commit, branch = resource.get("commit"), resource.get("branch")
        return FeedEntry(
            **base,
            kind="landed",
            person=names.person(resource.get("by")),
            agents=[agent for agent in agents if agent is not None],
            commit=commit[:12] if isinstance(commit, str) else None,
            branch=branch if isinstance(branch, str) and branch else None,
        )
    if event == LAND_ENDED_EVENT and resource.get("outcome") != "landed":
        # The reason stays in the room's chat, where Zof said it.
        return FeedEntry(**base, kind="land_stopped")
    if event == UNDONE_EVENT:
        agent = names.agent(resource.get("agent_key"), resource.get("agent_name"))
        files, more = _files(resource.get("files"))
        return FeedEntry(
            **base,
            kind="undone",
            person=names.person(resource.get("by")),
            agents=[agent] if agent is not None else [],
            files=files,
            more_files=more,
        )
    if event == HANDOFF_EVENT:
        moved = [
            names.agent(resource.get(f"{side}_key"), resource.get(f"{side}_name"))
            for side in ("from", "to")
        ]
        if None in moved:
            return None
        return FeedEntry(
            **base,
            kind="handed_off",
            person=names.person(resource.get("by")),
            agents=[agent for agent in moved if agent is not None],
        )
    return None


def _conflict_shape(pairs: list[dict[str, Any]]) -> str:
    return json.dumps(
        sorted(
            [
                str(pair.get("a")),
                str(pair.get("b")),
                sorted(str(f.get("path")) for f in pair.get("paths") or [] if isinstance(f, dict)),
            ]
            for pair in pairs
        )
    )


def build_entries(items: list[ConversationItem], names: _Names) -> list[FeedEntry]:
    """Entries for *items*, which are newest first; a conflict shows when it starts and ends."""
    entries: list[FeedEntry] = []
    shape: str | None = None
    for item in reversed(items):
        found = _event(item)
        if found is None:
            continue
        event, resource = found
        if event not in _CONFLICT_EVENTS:
            entry = _entry(item, event, resource, names)
            if entry is not None:
                entries.append(entry)
            continue
        pairs = _pairs(resource)
        if pairs is None:
            continue
        now = _conflict_shape(pairs) if pairs else ""
        # Both checks can record one state, and a first "none" says nothing happened.
        if now == shape or (not pairs and not shape):
            shape = now
            continue
        shape = now
        kind: FeedKind = "conflict" if pairs else "conflict_cleared"
        entries.append(
            FeedEntry(id=item.id, at=item.created_at, kind=kind, **_conflict(pairs, names))
        )
    entries.reverse()
    return entries


def room_feed(
    rooms: RoomService, conv: Conversation, after: str | None = None, *, files: bool = True
) -> RoomFeed:
    """A page of the room's activity, from its own events only, never an agent's session.

    Without *files*, for a viewer who may not open the room's files, entries only count them.
    """
    if not rooms.collaboration:
        raise ZofNeutralError(COLLABORATION_OFF, code=ErrorCode.CONFLICT)
    if after is not None and (
        parse_uuid(after) is None or rooms.store.get_item(conv.id, after) is None
    ):
        raise ZofNeutralError("That page is no longer here. Reload.", code=ErrorCode.NOT_FOUND)
    agents = rooms.room_agents(conv)
    items: list[ConversationItem] = []
    cursor, more = after, True
    names = _Names(agents, {})
    for _ in range(_MAX_READS):
        page = rooms.store.list_items(
            conv.id, order="desc", type="resource_event", limit=_READ, after=cursor
        ).data
        items += page
        more = len(page) == _READ
        cursor = page[-1].id if page else cursor
        if not more or len(build_entries(items, names)) >= PAGE:
            break
    by = [found[1].get("by") for item in items if (found := _event(item)) is not None]
    ids = {agent.added_by for agent in agents} | set(by)
    people = _display_names(rooms.permissions, sorted(i for i in ids if isinstance(i, str) and i))
    entries = build_entries(items, _Names(agents, people))
    if not files:
        entries = [
            entry.model_copy(
                update={"files": [], "more_files": len(entry.files) + entry.more_files}
            )
            for entry in entries
        ]
    return RoomFeed(entries=entries, next=cursor if more else None)
