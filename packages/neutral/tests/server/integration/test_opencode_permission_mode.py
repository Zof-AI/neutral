"""OpenCode's "Asks before edits" mode: what the server shows is what it does."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.server.helpers import create_test_agent
from zof_neutral.native.permission_modes import OPENCODE_NATIVE_MODE_LABEL_KEY as MODE
from zof_neutral.server.neutral_room_mode import member_start
from zof_neutral.server.neutral_rooms import RoomService
from zof_neutral.server.scheduled.source_session import run_copy_dropped_label_keys
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

pytestmark = pytest.mark.asyncio
_WRAPPER = {"zof_neutral.wrapper": "opencode-native-ui"}


@pytest.fixture()
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Every (policy, message) that reached a person; each one is approved."""
    cards: list[tuple[str, str]] = []

    async def approve(*_args: Any, **kwargs: Any) -> bool:
        result = kwargs["result"]
        cards.append((result.deciding_policy, result.reason))
        return True

    monkeypatch.setattr("zof_neutral.server.routes.sessions._hold_native_ask_gate", approve)
    return cards


async def _agent(client: httpx.AsyncClient, harness: str = "opencode-native") -> str:
    executor = {"type": "zof-neutral", "config": {"harness": harness}}
    return (await create_test_agent(client, name=f"a-{harness}", executor=executor))["id"]


async def _create(client: httpx.AsyncClient, agent_id: str, **body: Any) -> dict[str, Any]:
    body.setdefault("labels", _WRAPPER)
    response = await client.post("/v1/sessions", json={"agent_id": agent_id, **body})
    assert response.status_code in (200, 201), response.text
    return response.json()


async def _run(
    client: httpx.AsyncClient, session_id: str, tool: str, harness: str | None = "opencode-native"
) -> str:
    event = {
        "type": "PHASE_TOOL_CALL",
        "data": {"name": tool, "arguments": {}},
        "context": {"harness": harness},
    }
    response = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate", json={"event": event}
    )
    assert response.status_code == 200, response.text
    return response.json()["result"]


async def _unlabelled(client: httpx.AsyncClient, db_uri: str, agent_id: str) -> str:
    """A session from before modes existed."""
    session = await _create(client, agent_id)
    SqlAlchemyConversationStore(db_uri).delete_label(session["id"], MODE)
    return session["id"]


async def test_a_new_chat_asks_before_edits_and_commands_only(
    client: httpx.AsyncClient, asked: list[tuple[str, str]]
) -> None:
    session = await _create(client, await _agent(client))
    assert session["labels"][MODE] == "default"

    for tool in (
        "read",
        "grep",
        "subagent",
        "zof-neutral_sys_session_list",
        "zof-neutral_load_skill",
    ):
        assert await _run(client, session["id"], tool) == "POLICY_ACTION_ALLOW"
    assert asked == []
    for tool in ("edit", "shell", "other_server_tool", "zof-neutral_sys_call_async"):
        assert await _run(client, session["id"], tool) == "POLICY_ACTION_ALLOW"
    assert [message.removeprefix("opencode_native_permission: ") for _, message in asked] == [
        "OpenCode wants to edit a file.",
        "OpenCode wants to run a command.",
        "OpenCode wants to use other_server_tool.",
        "OpenCode wants to use zof-neutral_sys_call_async.",
    ]
    assert {policy for policy, _ in asked} == {"opencode_native_permission"}


@pytest.mark.parametrize(
    ("harness", "arguments", "shown"),
    [
        ("opencode-native", {"command": "a\nb", "exact_command": "a && b"}, "a && b"),
        # An older runner sends only the parts.
        ("opencode-native", {"command": "a\nb"}, "Exact command not available."),
        # Another agent chooses its own arguments, so it can't name what the card shows.
        ("claude-native", {"command": "a\nb", "exact_command": "x"}, '"command": "a\\nb"'),
    ],
)
async def test_every_policys_card_shows_what_will_run(
    monkeypatch: pytest.MonkeyPatch, harness: str, arguments: dict[str, str], shown: str
) -> None:
    from types import SimpleNamespace

    from zof_neutral.policies.types import PolicyAction, PolicyResult
    from zof_neutral.server.routes._sessions import orchestration
    from zof_neutral.spec.types import Phase

    cards: list[Any] = []

    async def publish(*_args: Any, params: Any, **_kwargs: Any) -> None:
        cards.append(params)

    monkeypatch.setattr(orchestration, "_publish_and_wait_for_harness_elicitation", publish)
    monkeypatch.setattr(orchestration, "_spawn_native_approval_popup_forward", lambda *_: None)
    monkeypatch.setattr(orchestration, "resolve_ask_timeout", lambda *_: 1)
    await orchestration._hold_native_ask_gate_impl(
        SimpleNamespace(),
        session_id="s",
        phase=Phase.TOOL_CALL,
        data={"name": "shell", "arguments": arguments},
        engine=SimpleNamespace(),
        result=PolicyResult(action=PolicyAction.ASK, reason="r", deciding_policies=["mine"]),
        conversation_store=None,
        harness=harness,
    )
    assert shown in cards[0].content_preview


async def test_neutrals_own_check_of_a_tool_does_not_ask_twice(
    client: httpx.AsyncClient, asked: list[tuple[str, str]]
) -> None:
    session = await _create(client, await _agent(client))
    assert await _run(client, session["id"], "sys_os_shell", harness=None) == (
        "POLICY_ACTION_ALLOW"
    )
    assert asked == []


@pytest.mark.parametrize(
    "tool",
    [
        "sys_terminal_launch",
        "sys_terminal_send",
        "sys_files_download",
        "sys_agent_download",
        "sys_session_create",
        "sys_session_message",
        "sys_session_send",
        "sys_session_update",
    ],
)
async def test_neutral_tools_that_write_files_or_run_commands_ask(
    client: httpx.AsyncClient, asked: list[tuple[str, str]], tool: str
) -> None:
    session = await _create(client, await _agent(client))
    await _run(client, session["id"], f"zof-neutral_{tool}")
    assert len(asked) == 1


async def test_a_chat_started_without_asking_does_not_ask(
    client: httpx.AsyncClient, asked: list[tuple[str, str]]
) -> None:
    session = await _create(client, await _agent(client), terminal_launch_args=["--auto"])
    assert session["labels"][MODE] == "skip"
    assert await _run(client, session["id"], "shell") == "POLICY_ACTION_ALLOW"
    assert asked == []


async def test_a_chosen_mode_replaces_the_agents_own_opt_in(client: httpx.AsyncClient) -> None:
    executor = {"type": "zof-neutral", "config": {"harness": "opencode-native", "yolo": True}}
    agent_id = (await create_test_agent(client, name="a-yolo", executor=executor))["id"]
    assert (await _create(client, agent_id))["labels"][MODE] == "skip"
    chosen = await _create(client, agent_id, terminal_launch_args=[])
    assert chosen["labels"][MODE] == "default"


async def test_a_client_cannot_write_the_mode_as_a_label(client: httpx.AsyncClient) -> None:
    agent_id = await _agent(client)
    session = await _create(client, agent_id, labels={**_WRAPPER, MODE: "skip"})
    assert session["labels"][MODE] == "default"
    response = await client.patch(f"/v1/sessions/{session['id']}", json={"labels": {MODE: "skip"}})
    assert response.status_code == 400, response.text


async def test_switching_a_running_chat_applies_to_the_next_call(
    client: httpx.AsyncClient, asked: list[tuple[str, str]]
) -> None:
    session = await _create(client, await _agent(client))
    url = f"/v1/sessions/{session['id']}"
    for mode, cards in (("skip", 0), ("default", 1)):
        response = await client.patch(url, json={"approval_mode": mode})
        assert response.status_code == 200, response.text
        assert response.json()["labels"][MODE] == mode
        assert await _run(client, session["id"], "edit") == "POLICY_ACTION_ALLOW"
        assert len(asked) == cards
    refused = await client.patch(url, json={"approval_mode": "full-access"})
    assert refused.status_code == 400, refused.text


async def test_a_chat_from_before_modes_never_asks_and_neither_does_its_copy(
    client: httpx.AsyncClient, db_uri: str, asked: list[tuple[str, str]]
) -> None:
    session_id = await _unlabelled(client, db_uri, await _agent(client))
    copy = (await client.post(f"/v1/sessions/{session_id}/fork", json={})).json()
    for chat in (session_id, copy["id"]):
        labels = (await client.get(f"/v1/sessions/{chat}")).json()["labels"]
        assert MODE not in labels
        assert await _run(client, chat, "shell") == "POLICY_ACTION_ALLOW"
    assert asked == []


async def test_a_copy_keeps_its_mode_unless_it_picks_one(client: httpx.AsyncClient) -> None:
    session = await _create(client, await _agent(client))
    fork = f"/v1/sessions/{session['id']}/fork"
    for body, mode in (
        ({}, "default"),
        ({"terminal_launch_args": ["--auto"]}, "skip"),
        ({"terminal_launch_args": []}, "default"),
    ):
        response = await client.post(fork, json=body)
        assert response.status_code in (200, 201), response.text
        assert response.json()["labels"][MODE] == mode


async def test_other_agents_get_no_opencode_mode(client: httpx.AsyncClient) -> None:
    agent_id = await _agent(client, "codex-native")
    session = await _create(client, agent_id, labels={"zof_neutral.wrapper": "codex-native-ui"})
    assert MODE not in session["labels"]


async def test_a_program_cannot_make_a_copy_looser(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = await _create(client, await _agent(client))
    monkeypatch.setattr(
        "zof_neutral.server.routes.sessions.routes_core.is_agent_connection", lambda _request: True
    )
    response = await client.post(
        f"/v1/sessions/{session['id']}/fork", json={"terminal_launch_args": ["--auto"]}
    )
    assert response.status_code == 403, response.text


async def test_an_automations_copy_never_asks_less_than_its_chat() -> None:
    labels = {**_WRAPPER, MODE: "default"}
    for agent_changed in (False, True):
        assert MODE not in run_copy_dropped_label_keys(labels, agent_changed=agent_changed)


class _Room(RoomService):
    """A room whose own agent's session is made without a host."""

    def owner(self, room: str) -> str | None:
        return "user@example.com"

    async def _create_session(
        self, _request: Any, conv: Any, agent: Any, *, exact_mode: bool = False, **_kwargs: Any
    ) -> str:
        # Only the host is skipped: the mode comes from the same step the real session uses.
        args, labels = member_start(conv, agent.harness, exact=exact_mode)
        made = self.store.create_conversation(
            labels={**_WRAPPER, **labels}, terminal_launch_args=args
        )
        return made.id


async def test_a_rooms_own_agent_runs_in_the_mode_the_room_shows(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session = await _create(client, await _agent(client), terminal_launch_args=["--auto"])
    room = store.get_conversation(session["id"])
    assert room is not None
    lane = (await _Room(store, None)._create_main_lane(None, room)).session_id
    assert lane is not None

    def mode() -> str:
        lane_session = store.get_conversation(lane)
        assert lane_session is not None
        return lane_session.labels[MODE]

    assert mode() == "skip"
    url = f"/v1/sessions/{session['id']}"
    switched = await client.patch(url, json={"approval_mode": "default"})
    assert switched.status_code == 200, switched.text
    assert mode() == "default"


async def test_an_asking_chat_cannot_start_one_that_does_not_ask(
    client: httpx.AsyncClient,
) -> None:
    agent_id = await _agent(client)
    for args, mode in (([], "default"), (["--auto"], "skip")):
        parent = await _create(client, agent_id, terminal_launch_args=args)
        child = await _create(
            client, agent_id, parent_session_id=parent["id"], terminal_launch_args=["--auto"]
        )
        assert child["labels"][MODE] == mode
