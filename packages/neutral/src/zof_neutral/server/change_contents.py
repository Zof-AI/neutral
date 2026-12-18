"""A room's change cards carry file names and diffs, which follow the workspace-files rule."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from zof_neutral.server.neutral_rooms import CHANGES_EVENT
from zof_neutral.stores.entities.conversation import ConversationItem, ResourceEventData


def _count(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def withheld_resource(resource: dict[str, Any]) -> dict[str, Any]:
    """A change card that only counts its files, for someone who may not open them.

    Built from an allow-list, so a field added to the card later stays hidden by default.
    """
    raw = resource.get("files")
    files = [each for each in raw if isinstance(each, dict)] if isinstance(raw, list) else []
    return {
        "agent_key": resource.get("agent_key"),
        "agent_name": resource.get("agent_name"),
        "files": [],
        "file_count": len(files),
        "added": sum(_count(each.get("added")) for each in files),
        "removed": sum(_count(each.get("removed")) for each in files),
        "contents_withheld": True,
    }


def _is_card(data: object) -> bool:
    return isinstance(data, ResourceEventData) and data.event_type == CHANGES_EVENT


def has_change_card(items: Iterable[ConversationItem]) -> bool:
    return any(_is_card(item.data) for item in items)


def without_change_contents(items: list[ConversationItem]) -> list[ConversationItem]:
    """*items* with every change card reduced to its counts."""
    kept: list[ConversationItem] = []
    for item in items:
        data = item.data
        if isinstance(data, ResourceEventData) and _is_card(data):
            resource = withheld_resource(data.resource if isinstance(data.resource, dict) else {})
            item = item.model_copy(update={"data": data.model_copy(update={"resource": resource})})
        kept.append(item)
    return kept


def is_change_card_event(data: dict[str, Any]) -> bool:
    """Whether a live stream event carries a change card."""
    item = data.get("item")
    return isinstance(item, dict) and item.get("event_type") == CHANGES_EVENT


def event_without_change_contents(data: dict[str, Any]) -> dict[str, Any]:
    item = data["item"]
    resource = item.get("resource")
    withheld = withheld_resource(resource if isinstance(resource, dict) else {})
    return {**data, "item": {**item, "resource": withheld}}
