"""A session closed to direct typing never gives out where its terminals are."""

from __future__ import annotations

import asyncio
import json
import os
import pty
import time
from collections.abc import Callable
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from tests.server.helpers import (
    HANDED_OFF_SENTENCE,
    ROOM_STATES,
    create_test_agent,
    handed_off_state,
    room_state,
)
from tests.server.routes.test_session_resources import (
    _ConversationStore,
    _FakeRunnerClient,
    _FakeRunnerRouter,
    _sessions_app,
)
from tests.server.routes.test_session_resources import runner_globals_reset as runner_globals_reset
from zof_neutral.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from zof_neutral.runtime import session_stream, set_runner_router
from zof_neutral.server import terminal_addresses
from zof_neutral.server.room_direct_writes import (
    ROOM_TERMINAL_CLOSED,
    mark_handed_off,
    room_joining,
    unmark_handed_off,
)
from zof_neutral.server.routes.sessions import _stream_live_events
from zof_neutral.server.routes.terminal_attach import create_terminal_attach_router
from zof_neutral.server.terminal_addresses import (
    has_terminal_address,
    hide_closed_item_addresses,
    without_terminal_address,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.stores.entities.conversation import (
    CompactionData,
    ConversationItem,
    FunctionCallOutputData,
    NewConversationItem,
    ResourceEventData,
)

SID = "79b22ebd2309e48fdeb450c65611d51b"
SOCKET = "/var/folders/ab/T/zof-neutral-terminal-k3x_9a2b/tmux.sock"
TOKEN = "room-runner-token"


@pytest.fixture
def resources_app(runner_globals_reset: None) -> FastAPI:
    return _sessions_app(_ConversationStore())


def _terminal() -> dict[str, Any]:
    return {
        "id": "terminal_claude_main",
        "object": "session.resource",
        "type": "terminal",
        "session_id": SID,
        "name": "claude:main",
        "metadata": {
            "terminal_name": "claude",
            "session_key": "main",
            "running": True,
            "tmux_socket": SOCKET,
            "tmux_target": "main",
        },
    }


def _labels(app_state: Any, state: str) -> dict[str, str]:
    return handed_off_state(app_state) if state == "handed_off" else room_state(app_state, state)


def _page() -> dict[str, object]:
    ends = {"first_id": "terminal_claude_main", "last_id": "terminal_claude_main"}
    return {"object": "list", "data": [_terminal()], "has_more": False, **ends}


def _serve(app: FastAPI, payload: dict[str, object], **fields: Any) -> None:
    store = app.state.test_conversation_store
    store._conversations[SID] = replace(store._conversations[SID], **fields)
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]


async def _get(app: FastAPI, path: str, **headers: str) -> httpx.Response:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        return await client.get(f"/v1/sessions/{SID}/resources{path}", headers=headers)


_ANSWERS: list[tuple[str, Callable[[], dict[str, object]]]] = [
    ("/terminals/terminal_claude_main", _terminal),
    ("/terminal_claude_main", _terminal),
    ("/terminals", _page),
    ("", _page),
]


@pytest.mark.parametrize("state", [*ROOM_STATES, "handed_off"])
@pytest.mark.parametrize(("path", "payload"), _ANSWERS)
async def test_terminal_answers_carry_the_address_only_while_typing_is_open(
    resources_app: FastAPI, path: str, payload: Callable[[], dict[str, object]], state: str
) -> None:
    """Every launcher reads the address from these answers, so a closed session has none."""
    _serve(resources_app, payload(), labels=_labels(resources_app.state, state))

    resp = await _get(resources_app, path)

    assert resp.status_code == 200, resp.text
    if state in ("closed", "handed_off"):
        assert "tmux_" not in resp.text and SOCKET not in resp.text
        assert '"running":true' in resp.text
        closed = handed_off_state(resources_app.state) if state == "handed_off" else {}
        # Launchers show this in the address's place.
        assert (HANDED_OFF_SENTENCE if closed else ROOM_TERMINAL_CLOSED) in resp.text
        room = closed.get("neutral.room", SID)
        assert f'"room_session_id":"{room}"' in resp.text
    else:
        assert SOCKET in resp.text and '"tmux_target":"main"' in resp.text


async def test_the_rooms_own_runner_still_gets_the_address(resources_app: FastAPI) -> None:
    _serve(
        resources_app,
        _terminal(),
        labels=room_state(resources_app.state, "closed"),
        runner_id=token_bound_runner_id(TOKEN),
    )

    own = await _get(
        resources_app, "/terminals/terminal_claude_main", **{RUNNER_TUNNEL_TOKEN_HEADER: TOKEN}
    )
    other = await _get(
        resources_app, "/terminals/terminal_claude_main", **{RUNNER_TUNNEL_TOKEN_HEADER: "other"}
    )

    assert own.json()["metadata"]["tmux_socket"] == SOCKET
    assert "tmux_" not in other.text


@pytest.mark.parametrize(
    "change", ["joining", "handed_off_here", "closed_meanwhile", "unreadable"]
)
async def test_the_address_is_left_out_when_the_session_closes_during_the_read(
    resources_app: FastAPI, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The room is read after the runner answers; one that can't be read counts as closed."""
    closed = room_state(resources_app.state, "closed")
    _serve(resources_app, _terminal(), labels={})
    store = resources_app.state.test_conversation_store
    answer = _FakeRunnerClient.get

    async def slow_get(self: Any, *args: Any, **kwargs: Any) -> Any:
        resp = await answer(self, *args, **kwargs)
        if change == "closed_meanwhile":
            store._conversations[SID] = replace(store._conversations[SID], labels=closed)
        elif change == "unreadable":

            def broken(_session: str) -> None:
                raise RuntimeError("database is down")

            monkeypatch.setattr(store, "get_conversation", broken)
        return resp

    monkeypatch.setattr(_FakeRunnerClient, "get", slow_get)
    if change == "handed_off_here":
        mark_handed_off(SID, "Codex 2")
    try:
        if change == "joining":
            with room_joining(SID):
                resp = await _get(resources_app, "/terminals/terminal_claude_main")
        else:
            resp = await _get(resources_app, "/terminals/terminal_claude_main")
    finally:
        unmark_handed_off(SID)

    assert resp.status_code == 200, resp.text
    assert "tmux_" not in resp.text


@pytest.mark.parametrize("closed", ["source", "target"])
async def test_a_closed_sessions_terminal_cannot_move_to_another_session(
    resources_app: FastAPI, monkeypatch: pytest.MonkeyPatch, closed: str
) -> None:
    """Neither side of the move may be closed."""
    target = "0f2bb1c55d5e4f0fae26e2a1dd4e7c11"
    store = resources_app.state.test_conversation_store
    labels = room_state(resources_app.state, "closed")
    source = store._conversations[SID]
    store._conversations[SID] = replace(source, labels=labels if closed == "source" else {})
    store._conversations[target] = replace(
        source, id=target, labels=labels if closed == "target" else {}
    )
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=_terminal())))  # type: ignore[arg-type]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=resources_app), base_url="http://test"
    ) as client:
        resp = await client.post(
            f"/v1/sessions/{SID}/resources/terminals/terminal_claude_main/transfer",
            json={"target_session_id": target},
        )

    assert resp.status_code == 409, resp.text
    assert ROOM_TERMINAL_CLOSED in resp.text


@pytest.mark.parametrize("joining", ["source", "target"])
async def test_a_terminal_stays_while_an_agent_joins_either_session(
    resources_app: FastAPI, joining: str
) -> None:
    """It may already take no input, which would lock the chat it moved to."""
    target = "0f2bb1c55d5e4f0fae26e2a1dd4e7c11"
    store = resources_app.state.test_conversation_store
    room_state(resources_app.state, "closed")
    store._conversations[target] = replace(store._conversations[SID], id=target)
    runner = _FakeRunnerClient(payload=_terminal())
    set_runner_router(_FakeRunnerRouter(runner))  # type: ignore[arg-type]

    with room_joining(SID if joining == "source" else target):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=resources_app), base_url="http://test"
        ) as client:
            resp = await client.post(
                f"/v1/sessions/{SID}/resources/terminals/terminal_claude_main/transfer",
                json={"target_session_id": target},
            )

    assert resp.status_code == 503, resp.text
    assert int(resp.headers["Retry-After"]) > 0
    assert runner.calls == []


def _saved_results() -> list[NewConversationItem]:
    launched = {"terminal": "bash", "session": "s1", "tmux_socket": SOCKET, "has_os_env": True}
    return [
        NewConversationItem(
            type="function_call_output",
            response_id="resp_1",
            data=FunctionCallOutputData(call_id="call_1", output=json.dumps(launched)),
        ),
        # A harness that wraps or shortens the result still names the socket.
        NewConversationItem(
            type="function_call_output",
            response_id="resp_1",
            data=FunctionCallOutputData(
                call_id="call_2", output="Result: " + json.dumps(json.dumps(launched))[:150]
            ),
        ),
        NewConversationItem(
            type="resource_event",
            response_id="resp_1",
            data=ResourceEventData(
                event_type="session.resource.created",
                resource_id="terminal_claude_main",
                resource_type="terminal",
                resource=_terminal(),
            ),
        ),
    ]


async def _saved_session(client: httpx.AsyncClient, db_uri: str) -> str:
    agent = await create_test_agent(client)
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    sid: str = created.json()["id"]
    # An item is told from a copied one by being newer than its session, to the second.
    await asyncio.sleep(1.1)
    SqlAlchemyConversationStore(db_uri).append(sid, _saved_results())
    return sid


async def _reads(client: httpx.AsyncClient, sid: str) -> list[str]:
    reads = [
        await client.get(f"/v1/sessions/{sid}/items"),
        await client.get(f"/v1/sessions/{sid}"),
        await client.get("/v1/sessions", params={"search_query": "tmux_socket"}),
    ]
    assert [resp.status_code for resp in reads] == [200, 200, 200]
    return [resp.text for resp in reads]


@pytest.mark.parametrize("state", [*ROOM_STATES, "handed_off"])
async def test_saved_results_lose_the_address_once_the_session_is_closed(
    app: FastAPI,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    monkeypatch.setattr(terminal_addresses, "_COPY_SLACK_S", 0)
    sid = await _saved_session(client, db_uri)
    if labels := _labels(app.state, state):
        SqlAlchemyConversationStore(db_uri).set_labels(sid, labels)

    items, snapshot, search = await _reads(client, sid)

    if state in ("closed", "handed_off"):
        for text in (items, snapshot, search):
            assert "zof-neutral-terminal-" not in text
        rows = json.loads(items)["data"]
        assert json.loads(rows[0]["output"]) == {
            "terminal": "bash",
            "session": "s1",
            "has_os_env": True,
        }
        assert rows[2]["resource"]["metadata"] == {
            "terminal_name": "claude",
            "session_key": "main",
            "running": True,
        }
    else:
        assert items.count("zof-neutral-terminal-") == 3
        assert snapshot.count("zof-neutral-terminal-") == 3
        assert ("zof-neutral-terminal-" in search) is (state == "flag_off")


@pytest.mark.parametrize("state", ["no_members", "flag_off"])
async def test_a_copied_chat_never_shows_its_sources_terminals(
    app: FastAPI, client: httpx.AsyncClient, db_uri: str, state: str
) -> None:
    """They belong to the chat it came from, whichever way it was copied."""
    from zof_neutral.server.scheduled.source_session import copy_session

    room_state(app.state, state)
    store = SqlAlchemyConversationStore(db_uri)
    sid = await _saved_session(client, db_uri)
    fork = await client.post(f"/v1/sessions/{sid}/fork", json={})
    assert fork.status_code == 201, fork.text
    source = store.get_conversation(sid)
    assert source is not None and source.agent_id is not None
    copied = copy_session(
        conversation_store=store,
        file_store=None,
        artifact_store=None,
        source_id=sid,
        title="Nightly",
        agent_id=source.agent_id,
        created_by=None,
        project_id=None,
        carry_history_into_native=False,
    )

    for copy in (fork.json()["id"], copied.id):
        items, snapshot, _ = await _reads(client, copy)
        assert len(json.loads(items)["data"]) == 3
        assert ("zof-neutral-terminal-" in items + snapshot) is (state == "flag_off")


async def test_only_a_chats_own_later_results_keep_their_address() -> None:
    """Not one saved as the chat was copied, nor a summary that may quote a copied one."""
    state = SimpleNamespace()
    room_state(state, "no_members")
    store = SimpleNamespace(
        get_conversation=lambda _id: SimpleNamespace(
            id="conv_copy", labels={}, runner_id=None, created_at=1000
        )
    )
    (result, _, _) = _saved_results()

    def saved(created_at: int, **fields: Any) -> ConversationItem:
        row = {"type": result.type, "data": result.data, **fields}
        return ConversationItem(
            id="item", response_id="resp_1", status="completed", created_at=created_at, **row
        )

    summary = CompactionData(
        summary="So far",
        last_item_id="item",
        model="m",
        token_count=1,
        compacted_messages=[{"role": "user", "content": f"attach to {SOCKET}"}],
    )
    items = [saved(900), saved(1001), saved(2000), saved(2000, type="compaction", data=summary)]

    shown = await hide_closed_item_addresses(
        state,
        store,
        "conv_copy",
        items,
        headers={},  # type: ignore[arg-type]
    )

    named = [SOCKET in json.dumps(item.to_api_dict()) for item in shown]
    assert named == [False, False, True, False]


def test_text_nested_too_deep_to_clean_is_left_out() -> None:
    nested = '{"tmux_socket": ' + "[" * 100_000 + "]" * 100_000 + "}"
    assert without_terminal_address({"output": nested}) == {"output": ""}


def test_a_huge_unbroken_text_costs_no_more_than_a_read() -> None:
    """An inline image or one-line output is searched on the server's own loop."""
    image = "data:image/png;base64," + "iVBORw0KGgo" * 200_000
    started = time.perf_counter()
    assert not has_terminal_address({"content": [{"image_url": image}]})
    named = f"{image} at {SOCKET} {image}{SOCKET}"
    assert without_terminal_address(named) == f"{image} at  "
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize("state", [*ROOM_STATES, "handed_off", "unreadable"])
async def test_the_live_stream_leaves_the_address_out_from_the_moment_it_closes(
    state: str,
) -> None:
    """An open stream outlives the join, so each event asks again."""
    labels: dict[str, str] = {}
    app_state = SimpleNamespace()
    room_state(app_state, "no_members" if state != "flag_off" else "flag_off")

    class Store:
        def get_conversation(self, _session: str) -> Any:
            if labels.get("broken"):
                raise RuntimeError("database is down")
            return SimpleNamespace(id="conv_live", labels=labels, runner_id=None)

    class Connected:
        app = SimpleNamespace(state=app_state)
        headers: dict[str, str] = {}

        async def is_disconnected(self) -> bool:
            return False

    created = {"type": "session.resource.created", "resource": _terminal()}
    stream = _stream_live_events(
        Connected(),  # type: ignore[arg-type]
        "conv_live",
        conversation_store=Store(),  # type: ignore[arg-type]
    )
    try:
        assert "heartbeat" in await anext(stream)
        session_stream.publish("conv_live", created)
        assert SOCKET in await anext(stream)
        labels.update(
            {"broken": "1"} if state == "unreadable" else _labels(SimpleNamespace(), state)
        )
        session_stream.publish("conv_live", created)
        frame = await anext(stream)
    finally:
        await stream.aclose()

    assert "terminal_claude_main" in frame
    assert (SOCKET in frame) is (state in ("no_members", "flag_off"))


class _RoomStore:
    """Answers one session's labels to the attach route."""

    def __init__(self, labels: dict[str, str]) -> None:
        self.labels = labels

    def get_conversation(self, session_id: str) -> Any:
        return SimpleNamespace(id=session_id, labels=self.labels, runner_id=None)


@pytest.mark.parametrize("state", ["closed", "handed_off"])
async def test_an_installed_launcher_stops_once_with_the_reason(
    runner_globals_reset: None, state: str
) -> None:
    """The Claude Code and Antigravity launchers retry anything but the "detached" close."""
    import uvicorn

    from zof_neutral.harnesses.claude_native import main as claude_main

    app = FastAPI()
    store = _RoomStore(_labels(app.state, state))
    app.include_router(create_terminal_attach_router(conversation_store=store), prefix="/v1")  # type: ignore[arg-type]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error"))
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    keyboard, stdin_fd = pty.openpty()
    screen, stdout_fd = os.pipe()
    os.set_blocking(screen, False)
    recovered: list[None] = []
    attempts: list[str] = []

    async def attach(url: str, *, headers: dict[str, str]) -> bool:
        attempts.append(url)
        return await claude_main.attach_local_terminal(
            url, headers=headers, stdin_fd=stdin_fd, stdout_fd=stdout_fd
        )

    async def recover() -> None:
        recovered.append(None)

    try:
        outcome = await asyncio.wait_for(
            claude_main._attach_with_reconnect(
                attach=attach,
                attach_url=f"ws://127.0.0.1:{port}/v1/sessions/conv_room"
                "/resources/terminals/terminal_claude_main/attach",
                headers={},
                recover=recover,
            ),
            timeout=10,
        )
        shown = os.read(screen, 4096).decode()
    finally:
        server.should_exit = True
        await serving
        for fd in (keyboard, stdin_fd, screen, stdout_fd):
            os.close(fd)

    assert outcome is claude_main._AttachOutcome.DETACHED
    assert (len(attempts), recovered) == (1, [])
    assert (HANDED_OFF_SENTENCE if state == "handed_off" else ROOM_TERMINAL_CLOSED) in shown
