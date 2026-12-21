"""A room's change cards show their files and diffs only to people who may open its files."""

import asyncio

import httpx
import pytest

from tests.server.integration.test_mcp_proxy import accounts_app as accounts_app
from tests.server.integration.test_neutral_room_approvals import LEILA, RHEA, _room
from tests.server.integration.test_neutral_room_approvals import _rooms_on as _rooms_on
from zof_neutral.runtime import session_stream
from zof_neutral.server.neutral_rooms import CHANGES_EVENT, CHANGES_RESOURCE, _publish_item
from zof_neutral.stores.entities.conversation import NewConversationItem, ResourceEventData

pytestmark = pytest.mark.asyncio

SECRET_LINE = "SCONE_PRICE = 275"
FILES = [
    {
        "path": "app/menu.py",
        "status": "modified",
        "added": 1,
        "removed": 1,
        "patch": f"@@ -1 +1 @@\n-SCONE_PRICE = 0\n+{SECRET_LINE}\n",
        "truncated": False,
    }
]


def _card(store, room):
    item = NewConversationItem(
        response_id="resp_room_turn",
        type="resource_event",
        data=ResourceEventData(
            event_type=CHANGES_EVENT,
            resource_type=CHANGES_RESOURCE,
            resource_id="resp_room_turn",
            resource={"agent_key": "codex", "agent_name": "Codex", "files": FILES},
        ),
    )
    (stored,) = store.append(room, [item])
    return stored


def _cards(items):
    # The item list is flat; a session snapshot nests each item's fields under ``data``.
    flat = [item.get("data", item) for item in items]
    return [item["resource"] for item in flat if item.get("event_type") == CHANGES_EVENT]


async def _read(client, room, cookies, who):
    listed = await client.get(f"/v1/sessions/{room}/items", headers=cookies[who])
    assert listed.status_code == 200, listed.text
    shown = await client.get(f"/v1/sessions/{room}", headers=cookies[who])
    assert shown.status_code == 200, shown.text
    return _cards(listed.json()["data"]), _cards(shown.json()["items"])


def _withheld(card):
    return card == {
        "agent_key": "codex",
        "agent_name": "Codex",
        "files": [],
        "file_count": 1,
        "added": 1,
        "removed": 1,
        "contents_withheld": True,
    }


async def test_a_viewer_gets_no_diff_until_the_owner_shares_the_files(accounts_app, db_uri):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, _, cookies, store = await _room(client, db_uri)
        _card(store, room)

        for cards in await _read(client, room, cookies, LEILA):
            assert [card["files"] for card in cards] == [FILES]
        for cards in await _read(client, room, cookies, RHEA):
            assert len(cards) == 1 and _withheld(cards[0]), cards
            assert SECRET_LINE not in str(cards) and "menu.py" not in str(cards)

        store.update_conversation(room, share_workspace_files=True)
        for cards in await _read(client, room, cookies, RHEA):
            assert [card["files"] for card in cards] == [FILES]


async def test_the_live_stream_sends_a_viewer_no_diff(accounts_app, db_uri):
    from zof_neutral.server.routes.sessions import _stream_live_events

    class Connected:
        async def is_disconnected(self):
            return False

    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, _, store = await _room(client, db_uri)
        state = accounts_app.app.state

        async def watch(viewer):
            stream = _stream_live_events(
                Connected(),  # type: ignore[arg-type]
                room,
                conversation_store=store,
                viewer_id=viewer,
                permission_store=state.permission_store,
            )
            try:
                await asyncio.wait_for(stream.__anext__(), timeout=5)
                subscribed.set()
                seen = []
                while not seen or "room.members_changed" not in seen[-1]:
                    seen.append(await asyncio.wait_for(stream.__anext__(), timeout=5))
                return "".join(seen)
            finally:
                await stream.aclose()

        for viewer, shown in ((LEILA, True), (RHEA, False)):
            subscribed = asyncio.Event()
            watching = asyncio.create_task(watch(viewer))
            await asyncio.wait_for(subscribed.wait(), timeout=5)
            _publish_item(room, _card(store, room))
            await _notices(state, store, room, session)
            session_stream.publish(room, {"type": "room.members_changed", "conversation_id": room})
            frame = await watching
            assert (SECRET_LINE in frame) is shown, viewer
            assert ("menu.py" in frame) is shown, viewer
            assert ("contents_withheld" in frame) is not shown, viewer
            assert ("changed the same file." in frame) is not shown, viewer
            assert "without_files" not in frame


PAIRS = [{"a": "claude", "b": "codex", "paths": [{"path": "app/menu.py", "lines": [13, 14]}]}]
NAMES = {"claude": "Claude Code", "codex": "Codex"}


async def _notices(state, store, room, session):
    """Post an undo and a conflict the way the room does."""
    from zof_neutral.server.neutral_room_undo import _tell
    from zof_neutral.server.neutral_rooms import (
        RoomAgent,
        RoomService,
        conflict_notice,
        conflict_notice_without_files,
    )

    rooms = RoomService(store, state.permission_store)
    await _tell(
        rooms, room, RoomAgent("codex", "codex-native", LEILA, session), LEILA, ["app/menu.py"]
    )
    await rooms._record_conflicts(store.get_conversation(room), PAIRS)
    await rooms.post_zof(
        room,
        conflict_notice(PAIRS, NAMES),
        without_files=conflict_notice_without_files(PAIRS, NAMES),
    )


async def test_undo_and_conflict_notices_name_no_file_to_a_viewer(accounts_app, db_uri):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, session, cookies, store = await _room(client, db_uri)
        await _notices(accounts_app.app.state, store, room, session)
        for path in (f"/v1/sessions/{room}/items", f"/v1/sessions/{room}"):
            owner = await client.get(path, headers=cookies[LEILA])
            assert owner.status_code == 200, owner.text
            assert "app/menu.py lines 13–14" in owner.text
            assert "undid Codex's changes to app/menu.py" in owner.text
            viewer = await client.get(path, headers=cookies[RHEA])
            assert viewer.status_code == 200, viewer.text
            assert "menu.py" not in viewer.text
            assert "Claude Code and Codex changed the same file." in viewer.text
            assert "undid Codex's changes to 1 file." in viewer.text
            for answer in (owner, viewer):
                assert "without_files" not in answer.text


async def test_a_viewer_cannot_copy_a_rooms_file_history_by_forking(accounts_app, db_uri):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        room, _, cookies, store = await _room(client, db_uri)
        _card(store, room)
        forked = await client.post(f"/v1/sessions/{room}/fork", headers=cookies[RHEA], json={})
        assert forked.status_code == 403, forked.text
        assert "copy this session's history" in forked.text
        assert SECRET_LINE not in forked.text


async def test_a_viewer_cannot_open_a_room_agents_own_session(accounts_app, db_uri):
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        _, session, cookies, _ = await _room(client, db_uri)
        for path in (f"/v1/sessions/{session}", f"/v1/sessions/{session}/items"):
            read = await client.get(path, headers=cookies[RHEA])
            assert read.status_code in {403, 404}, read.text
