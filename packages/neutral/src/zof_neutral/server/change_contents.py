"""A room's file names, lines and diffs in its chat follow the workspace-files rule."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from zof_neutral.server.neutral_rooms import (
    CHANGES_EVENT,
    CONFLICTS_EVENT,
    CONFLICTS_STREAM,
    LOCAL_CONFLICTS_EVENT,
    UNDONE_EVENT,
    WITHOUT_FILES_KEY,
)
from zof_neutral.stores.entities.conversation import (
    ConversationItem,
    MessageData,
    ResourceEventData,
)

if TYPE_CHECKING:
    from zof_neutral.stores import ConversationStore

_CONFLICT_EVENTS = (CONFLICTS_EVENT, LOCAL_CONFLICTS_EVENT)
_FILE_EVENTS = (CHANGES_EVENT, UNDONE_EVENT, *_CONFLICT_EVENTS)


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _dicts(value: object) -> list[dict[str, Any]]:
    return [each for each in value if isinstance(each, dict)] if isinstance(value, list) else []


def _pair(pair: dict[str, Any]) -> dict[str, Any]:
    return {
        "a": pair.get("a"),
        "b": pair.get("b"),
        "paths": [],
        "file_count": len(_dicts(pair.get("paths"))),
    }


def withheld_resource(event_type: str, resource: dict[str, Any]) -> dict[str, Any]:
    """*resource* with counts in place of file names, lines and diffs.

    Built from an allow-list, so a field added to these events later stays hidden by default.
    """
    if event_type in _CONFLICT_EVENTS:
        return {
            "base": resource.get("base"),
            "checked_at": resource.get("checked_at"),
            "pairs": [_pair(pair) for pair in _dicts(resource.get("pairs"))],
        }
    files = _dicts(resource.get("files"))
    kept: dict[str, Any] = {
        "agent_key": resource.get("agent_key"),
        "agent_name": resource.get("agent_name"),
        "files": [],
        "file_count": len(files),
    }
    if event_type == UNDONE_EVENT:
        return {**kept, "by": resource.get("by")}
    return {
        **kept,
        "added": sum(_count(each.get("added")) for each in files),
        "removed": sum(_count(each.get("removed")) for each in files),
        "contents_withheld": True,
    }


def _content(content: list[dict[str, Any]], *, files: bool) -> list[dict[str, Any]]:
    """Text blocks as the reader may see them, never carrying the other version."""
    shown = []
    for block in content:
        if WITHOUT_FILES_KEY in block:
            other = block[WITHOUT_FILES_KEY]
            block = {key: value for key, value in block.items() if key != WITHOUT_FILES_KEY}
            if not files and isinstance(other, str):
                block["text"] = other
        shown.append(block)
    return shown


def _names_files(data: object) -> bool:
    if isinstance(data, ResourceEventData):
        return data.event_type in _FILE_EVENTS
    return isinstance(data, MessageData) and any(WITHOUT_FILES_KEY in b for b in data.content)


def names_files(items: Iterable[ConversationItem]) -> bool:
    """Whether any of *items* shows file names or contents only some readers may see."""
    return any(_names_files(item.data) for item in items)


def for_reader(items: list[ConversationItem], *, files: bool) -> list[ConversationItem]:
    """*items* as a reader sees them: everything with *files*, else counts and plain sentences."""
    shown: list[ConversationItem] = []
    for item in items:
        data = item.data
        if isinstance(data, MessageData) and _names_files(data):
            data = data.model_copy(update={"content": _content(data.content, files=files)})
            item = item.model_copy(update={"data": data})
        elif not files and isinstance(data, ResourceEventData) and _names_files(data):
            raw = data.resource if isinstance(data.resource, dict) else {}
            resource = withheld_resource(data.event_type, raw)
            item = item.model_copy(update={"data": data.model_copy(update={"resource": resource})})
        shown.append(item)
    return shown


def event_names_files(data: dict[str, Any]) -> bool:
    """Whether a live stream event shows file names or contents only some readers may see."""
    if data.get("type") == CONFLICTS_STREAM:
        return True
    item = data.get("item")
    if not isinstance(item, dict):
        return False
    content = item.get("content")
    return item.get("event_type") in _FILE_EVENTS or (
        isinstance(content, list)
        and any(isinstance(b, dict) and WITHOUT_FILES_KEY in b for b in content)
    )


def event_for_reader(data: dict[str, Any], *, files: bool) -> dict[str, Any]:
    """A live stream event as :func:`for_reader` would show its item."""
    if data.get("type") == CONFLICTS_STREAM:
        if files:
            return data
        return {**data, "pairs": [_pair(pair) for pair in _dicts(data.get("pairs"))]}
    item = data["item"]
    content = item.get("content")
    if isinstance(content, list):
        return {**data, "item": {**item, "content": _content(_dicts(content), files=files)}}
    if files:
        return data
    resource = item.get("resource")
    raw = resource if isinstance(resource, dict) else {}
    return {**data, "item": {**item, "resource": withheld_resource(item["event_type"], raw)}}


def history_names_files(store: ConversationStore, session_id: str) -> bool:
    """Whether *session_id*'s saved items show file details only some readers may see; blocking."""
    after: str | None = None
    while True:
        page = store.list_items(session_id, limit=1000, after=after, order="asc")
        if names_files(page.data):
            return True
        if not page.has_more or page.last_id is None:
            return False
        after = page.last_id
