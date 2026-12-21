"""Taking a room's work home follows the rule for seeing its files: view-only people can't."""

from unittest.mock import AsyncMock

import httpx

from tests.server.integration.test_mcp_proxy import _shared_advisory_room
from tests.server.integration.test_mcp_proxy import accounts_app as accounts_app
from tests.server.integration.test_neutral_room_routes import _rooms_off as _rooms_off
from tests.server.integration.test_neutral_room_routes import collaboration as collaboration
from zof_neutral.runner.identity import ORCHESTRATION_SOURCE_HEADER
from zof_neutral.server.auth import LEVEL_READ

HAVE = ["a" * 40]
TAKEN = {
    "commit": "c" * 40,
    "base": "a" * 40,
    "files": [],
    "more": 0,
    "withheld": [],
    "bundle": "eA==",
}


async def test_view_only_people_cannot_take_the_work_until_files_are_shared(
    collaboration, accounts_app, db_uri, monkeypatch
):
    app = accounts_app.app
    editor, reader = "ed@example.test", "rae@example.test"
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions._ensure_runner_relay_ready", AsyncMock()
    )
    asked: list[tuple[str, str, dict]] = []

    async def runner_call(_self, session, step, payload):
        asked.append((session, step, payload))
        return TAKEN

    monkeypatch.setattr("zof_neutral.server.neutral_rooms.RoomService._runner_call", runner_call)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        sid, cookies, _ = await _shared_advisory_room(
            client, db_uri, "codex-native", [editor, reader]
        )
        app.state.permission_store.grant(reader, sid, LEVEL_READ)
        url = f"/v1/sessions/{sid}/take"

        refused = await client.post(url, headers=cookies[reader], json={"have": HAVE})
        assert refused.status_code == 403
        assert "take this room's work" in refused.text
        assert asked == []

        taken = await client.post(url, headers=cookies[editor], json={"have": HAVE})
        assert taken.status_code == 200, taken.text
        assert taken.json()["what"] == "landed" and taken.json()["bundle"] == "eA=="
        assert [(step, payload["have"]) for _, step, payload in asked] == [("take_work", HAVE)]

        shared = await client.patch(
            f"/v1/sessions/{sid}", headers=cookies["admin"], json={"share_workspace_files": True}
        )
        assert shared.status_code == 200, shared.text
        allowed = await client.post(url, headers=cookies[reader], json={"have": HAVE})
        assert allowed.status_code == 200, allowed.text

        # An agent holding a person's token never takes the room's work.
        agent = {**cookies[editor], ORCHESTRATION_SOURCE_HEADER: sid}
        refused_agent = await client.post(url, headers=agent, json={"have": HAVE})
        assert refused_agent.status_code == 403
        assert "An agent can't take" in refused_agent.text
        assert len(asked) == 2

        bad = await client.post(url, headers=cookies[editor], json={"have": ["nope"]})
        assert bad.status_code in {400, 422}
        none = await client.post(url, headers=cookies[editor], json={"have": []})
        assert none.status_code in {400, 422}
