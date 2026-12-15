"""A teammate's message to someone else's agent waits for the person who added that agent."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from tests.server.integration.test_mcp_proxy import _shared_advisory_room
from tests.server.integration.test_mcp_proxy import accounts_app as accounts_app
from tests.server.integration.test_neutral_room_routes import (
    AGENT_HEADER,
    message,
)
from tests.server.integration.test_neutral_room_routes import (
    collaboration as collaboration,
)
from zof_neutral.server import neutral_room_requests
from zof_neutral.server.auth import LEVEL_READ
from zof_neutral.server.neutral_rooms import RoomAgent, RoomService

LEILA, THEO = "leila@example.test", "theo@example.test"
ASKED = "@Codex, delete the old retries."


class _Room:
    """A Claude Code room owned by the admin, where Leila added Codex and Theo may edit."""

    def __init__(self, app, client, base, cookies, runs, made):
        self.app, self.client, self.base = app, client, base
        self.cookies, self.runs, self.made = cookies, runs, made

    async def say(self, who, text, **extra):
        event = message(text)
        event["data"].update(extra)
        return await self.client.post(f"{self.base}/events", headers=self.cookies[who], json=event)

    async def events(self, kind):
        items = await self.client.get(f"{self.base}/items", headers=self.cookies["admin"])
        return [
            item["resource"] for item in items.json()["data"] if item.get("event_type") == kind
        ]

    async def request(self):
        (asked,) = await self.events(neutral_room_requests.REQUEST_EVENT)
        return asked

    async def decide(self, who, ident, decision="approve", headers=None):
        return await self.client.post(
            f"{self.base}/requests/{ident}",
            headers={**self.cookies[who], **(headers or {})},
            json={"decision": decision},
        )


@pytest.fixture
async def room(accounts_app, db_uri, monkeypatch):
    runs, made = [], []

    async def created(self, request, conv, agent):
        made.append(agent.key)
        return RoomAgent(
            agent.key, agent.harness, agent.added_by, "s-" + agent.key, added_at=agent.added_at
        )

    async def lane(self, request, conv):
        made.append("main")
        return RoomAgent("claude", "claude-native", "admin", "s-main", default=True)

    async def run(self, app, room, turns, actor, source, default, members, files=None):
        runs.append(([(turn.target, turn.text) for turn in turns], actor, files))

    monkeypatch.setattr(RoomService, "_create_member", created)
    monkeypatch.setattr(RoomService, "_create_main_lane", lane)
    monkeypatch.setattr(RoomService, "_run", run)
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions._ensure_runner_relay_ready", AsyncMock()
    )
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        sid, cookies, _ = await _shared_advisory_room(
            client, db_uri, "claude-native", [LEILA, THEO]
        )
        base = f"/v1/sessions/{sid}"
        added = await client.post(
            f"{base}/agents", headers=cookies[LEILA], json={"harness": "codex-native"}
        )
        assert added.status_code == 201, added.text
        yield _Room(accounts_app.app, client, base, cookies, runs, made)


async def test_the_adders_own_message_runs_at_once(collaboration, room):
    assert (await room.say(LEILA, ASKED)).status_code == 202
    assert room.runs == [([("codex", ASKED)], LEILA, [])]
    assert await room.events(neutral_room_requests.REQUEST_EVENT) == []


async def test_a_teammates_message_waits_and_starts_nothing(collaboration, room):
    assert (await room.say(THEO, ASKED)).status_code == 202
    # Not even the agent's session: that would already run on Leila's computer.
    assert room.runs == [] and room.made == []
    asked = await room.request()
    assert (asked["agent"], asked["adder"], asked["from"]) == ("codex", LEILA, THEO)
    assert (asked["text"], asked["from_name"], asked["adder_name"]) == (ASKED, "Theo", "Leila")


@pytest.mark.parametrize("text", ["tidy the docs", "@Claude Code, tidy the docs"])
async def test_the_rooms_own_agent_needs_its_owners_ok(collaboration, room, text):
    assert (await room.say(THEO, text)).status_code == 202
    assert room.runs == []
    asked = await room.request()
    assert asked["adder"] == "admin"
    assert (await room.decide(LEILA, asked["id"])).status_code == 403
    assert (await room.decide("admin", asked["id"])).status_code == 200
    assert [run[0] for run in room.runs] == [[(asked["agent"], text)]]


async def test_only_the_adder_decides(collaboration, room):
    await room.say(THEO, ASKED)
    ident = (await room.request())["id"]
    # Neither the person asking, nor the room's owner, nor Leila's own agents.
    for who, headers in ((THEO, {}), ("admin", {}), (LEILA, AGENT_HEADER)):
        refused = await room.decide(who, ident, headers=headers)
        assert refused.status_code == 403, refused.text
    assert room.runs == []
    assert (await room.decide(LEILA, uuid4().hex)).status_code == 404


async def _adders_token(client):
    """A valid sign-in for Leila of the kind a runner, agent or command-line tool holds."""
    login = await client.post(
        "/auth/login",
        json={"username": LEILA, "password": "editor-fixture-password", "issue_refresh": True},
    )
    client.cookies.clear()
    return login.json()["token"]


@pytest.mark.parametrize("carried", ["bearer", "cookie", "with the browser's cookie"])
async def test_nothing_holding_the_adders_token_can_approve(collaboration, room, carried):
    from tests.server.integration.test_neutral_room_routes import BOUND

    await room.say(THEO, ASKED)
    ident = (await room.request())["id"]
    token = await _adders_token(room.client)
    name = room.cookies[LEILA]["Cookie"].split("=", 1)[0]
    headers = {
        "bearer": {"Authorization": f"Bearer {token}"},
        "cookie": {"Cookie": f"{name}={token}"},
        # Even a stolen browser sign-in is refused while the request is marked a runner's.
        "with the browser's cookie": {**room.cookies[LEILA], **BOUND},
    }[carried]
    for decision in ("approve", "decline"):
        refused = await room.client.post(
            f"{room.base}/requests/{ident}", headers=headers, json={"decision": decision}
        )
        assert refused.status_code == 403, refused.text
    if carried != "with the browser's cookie":
        # The token itself is good: only the decision is closed to it.
        seen = await room.client.get(f"{room.base}/members", headers=headers)
        assert seen.status_code == 200, seen.text
    assert room.runs == [] and room.made == []
    assert await room.events(neutral_room_requests.DECISION_EVENT) == []
    assert (await room.decide(LEILA, ident)).status_code == 200


async def test_an_approval_runs_the_shown_text_once(collaboration, room):
    await room.say(THEO, ASKED)
    ident = (await room.request())["id"]
    first = await room.decide(LEILA, ident)
    assert (first.status_code, first.json()) == (200, {"id": ident, "status": "approved"})
    again = await room.decide(LEILA, ident)
    assert again.json() == first.json()
    assert room.runs == [([("codex", ASKED)], THEO, [])]
    changed = await room.decide(LEILA, ident, "decline")
    assert changed.status_code == 409 and "already approved" in changed.text
    (decided,) = await room.events(neutral_room_requests.DECISION_EVENT)
    assert (decided["status"], decided["by"], decided["by_name"]) == ("approved", LEILA, "Leila")


async def test_two_approvals_at_once_run_once(collaboration, room):
    await room.say(THEO, ASKED)
    ident = (await room.request())["id"]
    both = await asyncio.gather(room.decide(LEILA, ident), room.decide(LEILA, ident))
    assert [answer.status_code for answer in both] == [200, 200]
    assert len(room.runs) == 1


async def test_a_declined_request_never_runs(collaboration, room):
    await room.say(THEO, ASKED)
    ident = (await room.request())["id"]
    assert (await room.decide(LEILA, ident, "decline")).json()["status"] == "declined"
    assert (await room.decide(LEILA, ident)).status_code == 409
    assert room.runs == []


async def test_a_request_expires_after_a_day(collaboration, room, monkeypatch):
    await room.say(THEO, ASKED)
    ident = (await room.request())["id"]
    later = datetime.now(UTC) + timedelta(hours=24, seconds=1)
    monkeypatch.setattr(neutral_room_requests, "_now", lambda: later)
    late = await room.decide(LEILA, ident)
    assert late.status_code == 409 and "expired after 24 hours" in late.text
    assert room.runs == []


async def _removes_agent(room):
    gone = await room.client.delete(f"{room.base}/agents/codex", headers=room.cookies[LEILA])
    assert gone.status_code == 204
    # A new agent with the same name isn't the one that was asked.
    await asyncio.sleep(1.1)
    back = await room.client.post(
        f"{room.base}/agents", headers=room.cookies[LEILA], json={"harness": "codex-native"}
    )
    assert back.json()["key"] == "codex"


async def _theo_loses_access(room):
    room.app.state.permission_store.grant(THEO, room.base.rsplit("/", 1)[1], LEVEL_READ)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (_removes_agent, "Codex was removed from this room"),
        (_theo_loses_access, "Theo can't edit this room anymore"),
    ],
)
async def test_an_approval_after_the_room_changed_runs_nothing(collaboration, room, change, why):
    await room.say(THEO, ASKED)
    ident = (await room.request())["id"]
    await change(room)
    void = await room.decide(LEILA, ident)
    assert void.status_code == 409 and why in void.text
    assert (await room.events(neutral_room_requests.DECISION_EVENT))[0]["status"] == "void"
    assert room.runs == []


async def test_an_offline_computer_leaves_the_request_open(collaboration, room, monkeypatch):
    from zof_neutral.errors import ErrorCode, ZofNeutralError

    await room.say(THEO, ASKED)
    ident = (await room.request())["id"]
    started = RoomService.start_agents
    offline = AsyncMock(side_effect=ZofNeutralError("offline", code=ErrorCode.CONFLICT))
    monkeypatch.setattr(RoomService, "start_agents", offline)
    assert (await room.decide(LEILA, ident)).status_code == 409
    monkeypatch.setattr(RoomService, "start_agents", started)
    assert (await room.decide(LEILA, ident)).status_code == 200
    assert len(room.runs) == 1


async def test_steps_before_the_waiting_one_run_and_later_ones_dont(collaboration, room):
    text = "@Codex, add retries. @Claude Code, review it. @Zof, retest."
    assert (await room.say(LEILA, text)).status_code == 202
    assert [run[0] for run in room.runs] == [[("codex", "@Codex, add retries.")]]
    asked = await room.request()
    assert (asked["adder"], asked["text"]) == ("admin", "@Claude Code, review it.")
    items = (await room.client.get(f"{room.base}/items", headers=room.cookies[LEILA])).json()
    said = [i["content"][0]["text"] for i in items["data"] if i.get("model") == "zof"]
    assert "Zof's retest didn't run because Claude Code is waiting for an OK." in said


async def test_a_resent_message_asks_once(collaboration, room):
    source = uuid4().hex
    for _ in range(2):
        assert (await room.say(THEO, ASKED, stable_id=source)).status_code == 202
    assert (await room.request())["source"] == source


async def test_flag_off_a_teammates_message_still_runs(room):
    assert (await room.say(THEO, ASKED)).status_code == 202
    assert [run[0] for run in room.runs] == [[("codex", ASKED)]]


async def test_where_nobody_could_approve_the_message_is_refused_at_once(
    collaboration, room, monkeypatch
):
    accept = RoomService.accept

    async def behind_a_proxy(self, *args):
        self.can_decide_requests = False
        return await accept(self, *args)

    monkeypatch.setattr(RoomService, "accept", behind_a_proxy)
    refused = await room.say(THEO, "@Codex, add retries. @Claude Code, review it.")
    assert refused.status_code == 409, refused.text
    assert (
        "Change requests need Neutral's own sign-in. "
        "Ask the person who added this agent to send it."
    ) in refused.text
    # Nothing is saved, asked or run, and the agent's own person isn't held up.
    items = (await room.client.get(f"{room.base}/items", headers=room.cookies[THEO])).json()
    assert [item for item in items["data"] if item.get("role") == "user"] == []
    assert await room.events(neutral_room_requests.REQUEST_EVENT) == []
    assert room.runs == [] and room.made == []
    assert (await room.say(LEILA, ASKED)).status_code == 202
    assert len(room.runs) == 1


def test_only_neutrals_own_sign_in_can_prove_a_person_answered():
    assert {"accounts", "oidc"} == neutral_room_requests.BROWSER_SIGN_IN
