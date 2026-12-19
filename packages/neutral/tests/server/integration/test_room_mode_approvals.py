"""In a room an approval answers one request; it never widens the agent's mode."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from tests.server.helpers import create_session_for_agent as _create_session
from tests.server.helpers import create_test_agent
from zof_neutral.runtime import session_stream

_WIDER = ("allow_auto_mode", "allow_all_edits", "remember_scope", "permission_directories")


async def _next_prompt(session_id: str) -> dict[str, Any]:
    async with asyncio.timeout(5.0):
        async for event in session_stream.subscribe(session_id):
            if event.get("type") == "response.elicitation_request":
                return event
    raise AssertionError("no prompt was published")


def _payload(tool_name: str, tool_input: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_id": "claude_sess_room",
        "transcript_path": "/tmp/transcript.jsonl",
        "cwd": "/tmp/cwd",
        "permission_mode": "default",
        "hook_event_name": "PermissionRequest",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "permission_suggestions": [
            {"type": "addDirectories", "directories": ["/tmp/other"], "destination": "session"}
        ],
    }


async def _answer(
    client: httpx.AsyncClient,
    route: str,
    session_id: str,
    elicitation_id: str,
    action: str,
    content: dict[str, Any] | None = None,
) -> httpx.Response:
    if route == "resolve":
        body: dict[str, Any] = {"action": action}
        if content is not None:
            body["content"] = content
        return await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve", json=body
        )
    data: dict[str, Any] = {"elicitation_id": elicitation_id, "action": action}
    if content is not None:
        data["content"] = content
    return await client.post(
        f"/v1/sessions/{session_id}/events", json={"type": "approval", "data": data}
    )


async def _room_session(client: httpx.AsyncClient, db_uri: str, labels: dict[str, str]) -> str:
    from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    agent = await create_test_agent(
        client,
        "test-room-mode",
        executor={"type": "zof-neutral", "config": {"harness": "claude-native"}},
    )
    session_id = await _create_session(client, agent["id"])
    if labels:
        store = SqlAlchemyConversationStore(db_uri)
        await asyncio.to_thread(store.set_labels, session_id, labels)
    return session_id


_MEMBER = {"neutral.room": "a" * 32, "neutral.room_agent": "claude"}
_ROOM = {"neutral.room.folder": "/tmp/project"}


@pytest.mark.parametrize("route", ["resolve", "events"])
@pytest.mark.parametrize("labels", [_MEMBER, _ROOM], ids=["member", "room"])
async def test_manual_room_edit_is_approved_once_never_switched_to_auto(
    client: httpx.AsyncClient, db_uri: str, route: str, labels: dict[str, str]
) -> None:
    """The live path: a Manual room's Claude asks to Edit; the browser sends auto mode."""
    session_id = await _room_session(client, db_uri, labels)
    prompt = asyncio.create_task(_next_prompt(session_id))
    await asyncio.sleep(0.05)
    hook = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=_payload("Edit", {"file_path": "/tmp/cwd/app/menu.py", "old_string": "a"}),
        )
    )
    event = await prompt
    assert not set(_WIDER) & event["params"].keys()

    for wider in (
        {"allow_auto_mode": True},
        {"allow_all_edits": True},
        {"remember": True},
        {"allow_directories": True},
    ):
        refused = await _answer(
            client, route, session_id, event["elicitation_id"], "accept", wider
        )
        assert refused.status_code == 403, refused.text
        assert "room" in refused.json()["error"]["message"].lower()
    assert not hook.done()

    once = await _answer(client, route, session_id, event["elicitation_id"], "accept")
    assert once.status_code == 202, once.text
    response = await hook
    assert response.status_code == 200, response.text
    assert response.json()["hookSpecificOutput"]["decision"] == {"behavior": "allow"}


@pytest.mark.parametrize(
    ("tool_name", "tool_input", "content", "expected"),
    [
        ("Edit", {"file_path": "/tmp/cwd/a.py"}, {"allow_auto_mode": True}, None),
        ("Edit", {"file_path": "/tmp/cwd/a.py"}, {"allow_all_edits": True}, None),
        ("Bash", {"command": "ls"}, {"remember": True}, None),
        ("Bash", {"command": "ls"}, {"allow_directories": True}, None),
        (
            "ExitPlanMode",
            {"plan": "Add a cookie."},
            {"allow_all_edits": True},
            [{"type": "setMode", "mode": "default", "destination": "session"}],
        ),
    ],
)
async def test_room_hook_never_widens_mode_even_if_answer_gate_is_skipped(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    tool_input: dict[str, Any],
    content: dict[str, Any],
    expected: list[dict[str, Any]] | None,
) -> None:
    """Second line: the hook itself turns a widening answer into this one request only."""
    from zof_neutral.server.routes._sessions import helpers

    async def _skip(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(helpers, "_refuse_standing_grant_in_room", _skip)
    session_id = await _room_session(client, db_uri, _MEMBER)
    prompt = asyncio.create_task(_next_prompt(session_id))
    await asyncio.sleep(0.05)
    hook = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json=_payload(tool_name, tool_input),
        )
    )
    event = await prompt
    answered = await _answer(
        client, "resolve", session_id, event["elicitation_id"], "accept", content
    )
    assert answered.status_code == 202, answered.text
    response = await hook
    decision = response.json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    assert decision.get("updatedPermissions") == expected


async def test_session_outside_a_room_still_offers_auto_mode(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await _room_session(client, db_uri, {})
    prompt = asyncio.create_task(_next_prompt(session_id))
    await asyncio.sleep(0.05)
    hook = asyncio.create_task(
        client.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json={**_payload("Bash", {"command": "ls"}), "permission_suggestions": []},
        )
    )
    event = await prompt
    assert event["params"]["allow_auto_mode"] is True
    answered = await _answer(
        client, "resolve", session_id, event["elicitation_id"], "accept", {"allow_auto_mode": True}
    )
    assert answered.status_code == 202, answered.text
    decision = (await hook).json()["hookSpecificOutput"]["decision"]
    assert decision["updatedPermissions"] == [
        {"type": "setMode", "mode": "auto", "destination": "session"}
    ]


class _Labels:
    def __init__(self, labels: dict[str, dict[str, str]], fail: bool = False) -> None:
        self.labels = labels
        self.fail = fail

    def get_labels(self, session_id: str, keys: tuple[str, ...]) -> dict[str, str]:
        if self.fail:
            raise RuntimeError("database is gone")
        return {k: v for k, v in self.labels.get(session_id, {}).items() if k in keys}


@pytest.mark.parametrize(
    ("stored", "fail", "expected"),
    [
        ({}, False, False),
        ({"root": {"neutral.room": "r"}}, False, True),
        ({"parent": {"neutral.room.folder": "/x"}}, False, True),
        ({"root": {"neutral.room_agent": "claude"}}, False, False),
        ({}, True, True),
    ],
)
def test_in_room_reads_the_session_its_parent_and_root(
    stored: dict[str, dict[str, str]], fail: bool, expected: bool
) -> None:
    from types import SimpleNamespace

    from zof_neutral.server.neutral_room_mode import in_room

    conv: Any = SimpleNamespace(
        id="child", labels={}, root_conversation_id="root", parent_conversation_id="parent"
    )
    store: Any = _Labels(stored, fail)
    assert in_room(store, conv) is expected
