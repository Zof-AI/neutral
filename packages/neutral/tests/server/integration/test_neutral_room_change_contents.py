"""A room's change cards show their files and diffs only to people who may open its files."""

import asyncio

import httpx
import pytest

from tests.server.integration.test_mcp_proxy import accounts_app as accounts_app
from tests.server.integration.test_neutral_room_approvals import LEILA, RHEA, _room
from tests.server.integration.test_neutral_room_approvals import _rooms_on as _rooms_on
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
        room, _, _, store = await _room(client, db_uri)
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
                while True:
                    frame = await asyncio.wait_for(stream.__anext__(), timeout=5)
                    if CHANGES_EVENT in frame:
                        return frame
            finally:
                await stream.aclose()

        for viewer, shown in ((LEILA, True), (RHEA, False)):
            subscribed = asyncio.Event()
            watching = asyncio.create_task(watch(viewer))
            await asyncio.wait_for(subscribed.wait(), timeout=5)
            _publish_item(room, _card(store, room))
            frame = await watching
            assert (SECRET_LINE in frame) is shown, viewer
            assert ("menu.py" in frame) is shown, viewer
            assert ("contents_withheld" in frame) is not shown, viewer
