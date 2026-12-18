"""The room's activity: who changed, landed or handed off what, newest first."""

import asyncio

import pytest

from zof_neutral.stores.entities.conversation import NewConversationItem, ResourceEventData
from zof_neutral.errors import ZofNeutralError
from zof_neutral.server import neutral_room_feed
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.neutral_room_feed import room_feed
from zof_neutral.server.neutral_room_land import LAND_ENDED_EVENT, LANDED_EVENT
from zof_neutral.server.neutral_rooms import (
    CHANGES_EVENT,
    CONFLICTS_EVENT,
    HANDOFF_EVENT,
    LOCAL_CONFLICTS_EVENT,
    RoomAgent,
    RoomService,
    encode_member,
    member_label,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
PAIR = {"a": "claude", "b": "frontend", "paths": [{"path": "apps/web/pay.ts", "lines": [3, 5]}]}


@pytest.fixture
def rooms(tmp_path, monkeypatch):
    names = {"u-leila": "Leila Arden", "u-theo": "Theo Vale"}
    monkeypatch.setattr(
        neutral_room_feed, "_display_names", lambda _, ids: {i: names[i] for i in ids}
    )
    service = RoomService(
        SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}"), None, features=ROOM_ON
    )
    service.room = service.store.create_conversation(title="Checkout").id
    agents = [
        RoomAgent("claude", "claude-native", "u-leila", "s1"),
        RoomAgent("frontend", "codex-native", "u-theo", "s2", label="frontend"),
    ]
    service.store.set_labels(
        service.room, {member_label(agent.key): encode_member(agent) for agent in agents}
    )
    return service


def _record(rooms, event, resource, room=None):
    item = NewConversationItem(
        response_id="r",
        type="resource_event",
        data=ResourceEventData(
            event_type=event, resource_type="x", resource_id="x", resource=resource
        ),
    )
    return rooms.store.append(room or rooms.room, [item])[0]


def _changed(rooms, key, name, *paths, room=None):
    files = [
        {"path": path, "status": "modified", "added": 2, "removed": 1, "patch": "@@ secret @@"}
        for path in paths
    ]
    resource = {"agent_key": key, "agent_name": name, "files": files}
    return _record(rooms, CHANGES_EVENT, resource, room)


def _feed(rooms, after=None):
    return room_feed(rooms, rooms.store.get_conversation(rooms.room), after)


def test_feed_names_every_change(rooms):
    _changed(rooms, "claude", "Claude Code", "api/pay.py", "api/new.py")
    _record(
        rooms,
        HANDOFF_EVENT,
        {
            "from_key": "claude",
            "from_name": "Claude Code",
            "to_key": "frontend",
            "to_name": "Codex · frontend",
            "by": "u-leila",
        },
    )
    _record(rooms, LAND_ENDED_EVENT, {"outcome": "refused", "sentence": "/home/x is missing"})
    _record(
        rooms,
        LANDED_EVENT,
        {"commit": "a" * 40, "branch": "main", "by": "u-theo", "agents": ["claude", "frontend"]},
    )
    _record(rooms, LAND_ENDED_EVENT, {"outcome": "landed", "sentence": "Landed."})

    feed = _feed(rooms)

    assert [
        (e.kind, e.person, [a.name for a in e.agents], [f.path for f in e.files])
        for e in feed.entries
    ] == [
        ("landed", "Theo Vale", ["Claude Code", "Codex · frontend"], []),
        ("land_stopped", None, [], []),
        ("handed_off", "Leila Arden", ["Claude Code", "Codex · frontend"], []),
        ("changed", "Leila Arden", ["Claude Code"], ["api/pay.py", "api/new.py"]),
    ]
    assert (feed.entries[0].commit, feed.entries[0].branch) == ("a" * 12, "main")
    assert feed.entries[0].at > 0
    assert (feed.entries[3].files[0].additions, feed.entries[3].files[0].deletions) == (2, 1)
    # Names only: no sign-in ids, folders or file contents.
    text = feed.model_dump_json()
    assert not any(hidden in text for hidden in ("u-leila", "/home", "secret"))


def test_feed_says_when_a_conflict_starts_and_ends_once(rooms):
    _record(rooms, LOCAL_CONFLICTS_EVENT, {"pairs": []})
    _record(rooms, LOCAL_CONFLICTS_EVENT, {"pairs": [PAIR]})
    _record(rooms, CONFLICTS_EVENT, {"pairs": [PAIR]})
    # An unreadable check says nothing about the conflict.
    _record(rooms, LOCAL_CONFLICTS_EVENT, {"pairs": None})
    _record(rooms, LOCAL_CONFLICTS_EVENT, {"pairs": []})

    entries = _feed(rooms).entries

    assert [e.kind for e in entries] == ["conflict_cleared", "conflict"]
    assert [a.name for a in entries[1].agents] == ["Claude Code", "Codex · frontend"]
    assert [f.path for f in entries[1].files] == ["apps/web/pay.ts"]


def test_feed_orders_newest_first_and_pages(rooms, monkeypatch):
    monkeypatch.setattr(neutral_room_feed, "PAGE", 2)
    monkeypatch.setattr(neutral_room_feed, "_READ", 2)
    for number in range(5):
        _changed(rooms, "claude", "Claude Code", f"file-{number}.py")

    seen, cursor = [], None
    for _ in range(4):
        page = _feed(rooms, cursor)
        seen += [entry.files[0].path for entry in page.entries]
        cursor = page.next
        if cursor is None:
            break

    assert seen == [f"file-{number}.py" for number in (4, 3, 2, 1, 0)]
    for gone in ("missing", "0" * 32):
        with pytest.raises(ZofNeutralError):
            _feed(rooms, gone)


def test_feed_hides_member_session_content_from_non_adders(rooms):
    other = rooms.store.create_conversation(title="Claude Code in Checkout").id
    _changed(rooms, "claude", "Claude Code", "private.py", room=other)
    assert _feed(rooms).entries == []


def test_a_reused_agent_name_never_credits_the_person_who_added_it_later(rooms):
    later = RoomAgent("claude", "claude-native", "u-theo", "s3", added_at=2**40)
    _changed(rooms, "claude", "Claude Code", "pay.py")
    rooms.store.set_labels(rooms.room, {member_label("claude"): encode_member(later)})
    (entry,) = _feed(rooms).entries
    assert (entry.person, entry.agents[0].name) == (None, "Claude Code")


def test_a_path_outside_the_repository_is_dropped(rooms):
    _changed(rooms, "claude", "Claude Code", "/somewhere/else.py", "ok.py")
    (entry,) = _feed(rooms).entries
    assert [file.path for file in entry.files] == ["ok.py"]


def test_feed_is_refused_while_collaboration_is_off(rooms, monkeypatch):
    monkeypatch.setattr(RoomService, "collaboration", property(lambda _self: False))
    with pytest.raises(ZofNeutralError):
        _feed(rooms)


def test_a_handoff_is_recorded_once_it_is_done(rooms, monkeypatch):
    created = RoomAgent("codex", "codex-native", "u-leila", "s9")

    async def start(*_args, **_kwargs):
        return created

    monkeypatch.setattr("zof_neutral.server.neutral_room_handoff.start_handoff", start)
    conv = rooms.store.get_conversation(rooms.room)
    assert asyncio.run(rooms.start_handoff(None, conv, "claude", None, "go", "u-leila")) is created
    (entry,) = _feed(rooms).entries
    assert (entry.kind, entry.person) == ("handed_off", "Leila Arden")
    assert [agent.name for agent in entry.agents] == ["Claude Code", "Codex"]


def test_feed_names_no_file_to_a_viewer_who_cant_open_them(rooms):
    _changed(rooms, "claude", "Claude Code", "api/pay.py", "api/new.py")
    conv = rooms.store.get_conversation(rooms.room)
    (entry,) = room_feed(rooms, conv, None, files=False).entries
    assert (entry.files, entry.more_files) == ([], 2)
    assert "pay.py" not in entry.model_dump_json()
