"""A room agent's terminal only shows its work: no route lets a person's keys reach it."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests.server.routes.test_session_resources import (
    _ConversationStore,
    _FakeRunnerClient,
    _FakeRunnerRouter,
    _sessions_app,
    _terminals_only_payload,
)
from tests.server.routes.test_session_resources import runner_globals_reset as runner_globals_reset
from tests.server.routes.test_terminal_attach import (
    _FakeRunnerWSConn,
    _FakeRunnerWSFactory,
    _make_running_instance,
    _seed_registry,
    _StubConversationStore,
    _StubPermissionStore,
)
from tests.server.routes.test_terminal_attach import (
    runner_client_reset as runner_client_reset,
)
from tests.server.routes.test_terminal_attach import (
    server_registry as server_registry,
)
from zof_neutral.runtime import (
    set_runner_direct_attach_resolver,
    set_runner_router,
    set_runner_ws_factory,
)
from zof_neutral.server._runner_ws_tunnel import DirectAttachEndpoint
from zof_neutral.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.room_direct_writes import ROOM_AGENT_TERMINAL_CLOSED
from zof_neutral.server.routes.terminal_attach import (
    ModeCycleFilter,
    _shuttle_ws_frames,
    create_terminal_attach_router,
)

SID = "79b22ebd2309e48fdeb450c65611d51b"
ROOM = "a" * 32
_ADDER = "adder@example.test"
_MEMBER = {"neutral.room": ROOM, "neutral.room_agent": "claude"}
# A room agent's own session, and a sub-agent that agent started.
_ROOM_AGENTS = pytest.mark.parametrize("agent", ["member", "child"])
_ROOMS = pytest.mark.parametrize("rooms", [True, False], ids=["rooms_on", "rooms_off"])


def _agent_session(app: FastAPI, agent: str) -> None:
    store = app.state.test_conversation_store
    own = store._conversations[SID]
    if agent == "member":
        store._conversations[SID] = replace(own, labels=_MEMBER)
    else:
        store._conversations["conv_member"] = replace(own, id="conv_member", labels=_MEMBER)
        store._conversations[SID] = replace(own, parent_conversation_id="conv_member")


def _rooms(app: FastAPI, on: bool) -> None:
    app.state.feature_flags = FeatureFlags(
        frozenset({Feature.ROOM_COLLABORATION}) if on else frozenset()
    )


_STORES: dict[FastAPI, _StubConversationStore] = {}


def _attach_app(agent: str | None, *, rooms: bool = True) -> FastAPI:
    conv_store = _StubConversationStore()
    if agent == "member":
        conv_store.add("conv_agent", labels=_MEMBER)
    elif agent == "child":
        conv_store.add("conv_member", labels=_MEMBER)
        conv_store.add("conv_agent", parent_conversation_id="conv_member")
    elif agent is not None:
        conv_store.add("conv_agent", labels={agent: "1"} if agent else {})
    perm_store = _StubPermissionStore()
    perm_store.add_grant(_ADDER, "conv_agent", LEVEL_OWNER)
    perm_store.add_grant(_ADDER, "conv_member", LEVEL_OWNER)
    app = FastAPI()
    _rooms(app, rooms)
    app.include_router(
        create_terminal_attach_router(
            auth_provider=UnifiedAuthProvider(source="header"),
            permission_store=perm_store,  # type: ignore[arg-type]
            conversation_store=conv_store,  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    _STORES[app] = conv_store
    return app


_URL = "/v1/sessions/conv_agent/resources/terminals/terminal_claude_main/attach"


# The live failure: the agent's owner opened its terminal, which attached straight to the
# runner's loopback listener, so no room check saw the Shift+Tab or the prompt typed after it.
@_ROOM_AGENTS
@_ROOMS
async def test_the_owner_of_a_room_agent_gets_no_direct_attach_url(
    runner_globals_reset: None, agent: str, rooms: bool
) -> None:
    app = _sessions_app(_ConversationStore())
    _rooms(app, rooms)
    _agent_session(app, agent)
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=_terminals_only_payload())))  # type: ignore[arg-type]
    set_runner_direct_attach_resolver(lambda _sid: DirectAttachEndpoint(port=54321, token="t"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(f"/v1/sessions/{SID}/resources/terminals")

    assert resp.status_code == 200, resp.text
    assert "direct_attach_url" not in resp.text


async def test_a_session_whose_room_cant_be_read_gets_no_direct_attach_url(
    runner_globals_reset: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.server import neutral_room_mode

    def unreadable(*_: object) -> bool:
        raise RuntimeError("database away")

    monkeypatch.setattr(neutral_room_mode, "in_room", unreadable)
    app = _sessions_app(_ConversationStore())
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=_terminals_only_payload())))  # type: ignore[arg-type]
    set_runner_direct_attach_resolver(lambda _sid: DirectAttachEndpoint(port=54321, token="t"))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(f"/v1/sessions/{SID}/resources/terminals")

    assert "direct_attach_url" not in resp.text


@_ROOM_AGENTS
@_ROOMS
async def test_typing_into_a_room_agents_terminal_through_the_relay_only_views_it(
    runner_client_reset: None, agent: str, rooms: bool
) -> None:
    """Shift+Tab, ``/permissions`` and a prompt would all skip the room's approvals."""
    app = _attach_app(agent, rooms=rooms)
    conn = _FakeRunnerWSConn(outgoing=[b"agent output"])
    factory = _FakeRunnerWSFactory(conn)
    set_runner_ws_factory(factory)

    with TestClient(app).websocket_connect(_URL, headers={"X-Forwarded-Email": _ADDER}) as ws:
        for typed in (b"\x1b[Z", b"/permissions\r", b"edit app/pricing.py\r", b"!rm -rf .\r"):
            ws.send_bytes(typed)
        assert ws.receive_bytes() == b"agent output"

    assert factory.calls == [f"{_URL}?read_only=true"]
    assert not [frame for frame in conn.received if isinstance(frame, bytes)]


async def test_a_room_agent_whose_session_cant_be_read_is_only_viewed(
    runner_client_reset: None,
) -> None:
    app = FastAPI()
    _rooms(app, False)
    store = _StubConversationStore()
    app.include_router(create_terminal_attach_router(conversation_store=store), prefix="/v1")  # type: ignore[arg-type]
    factory = _FakeRunnerWSFactory(_FakeRunnerWSConn(outgoing=[b"output"]))
    set_runner_ws_factory(factory)

    with TestClient(app).websocket_connect(_URL) as ws:
        assert ws.receive_bytes() == b"output"

    assert factory.calls == [f"{_URL}?read_only=true"]


async def test_the_owners_own_session_still_takes_typing(runner_client_reset: None) -> None:
    app = _attach_app("")
    conn = _FakeRunnerWSConn(wait_close_after=1)
    factory = _FakeRunnerWSFactory(conn)
    set_runner_ws_factory(factory)

    with TestClient(app).websocket_connect(_URL, headers={"X-Forwarded-Email": _ADDER}) as ws:
        ws.send_bytes(b"ls\r")
        with pytest.raises(WebSocketDisconnect):
            ws.receive_bytes()

    assert factory.calls == [f"{_URL}?read_only=false"]
    assert conn.received == [b"ls\r"]


@_ROOM_AGENTS
async def test_the_in_process_terminal_of_a_room_agent_is_only_viewed(
    runner_client_reset: None,
    server_registry: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
) -> None:
    app = _attach_app(agent)
    _seed_registry(
        server_registry, "conv_agent", [_make_running_instance("claude", "main", tmp_path)]
    )
    calls: list[dict[str, Any]] = []

    async def bridge(websocket: object, **kwargs: Any) -> None:
        del websocket
        calls.append(kwargs)

    monkeypatch.setattr(
        "zof_neutral.server.routes.terminal_attach.bridge_tmux_control_to_websocket", bridge
    )
    with TestClient(app).websocket_connect(_URL, headers={"X-Forwarded-Email": _ADDER}):
        pass

    assert [call["read_only"] for call in calls] == [True]


async def test_the_in_process_terminal_of_a_room_drops_shift_tab(
    runner_client_reset: None,
    server_registry: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The room's own session before agents join: typing stays, mode keys don't."""
    app = _attach_app("neutral.room.shared")
    _seed_registry(
        server_registry, "conv_agent", [_make_running_instance("claude", "main", tmp_path)]
    )
    calls: list[dict[str, Any]] = []

    async def bridge(websocket: object, **kwargs: Any) -> None:
        del websocket
        calls.append(kwargs)

    monkeypatch.setattr(
        "zof_neutral.server.routes.terminal_attach.bridge_tmux_control_to_websocket", bridge
    )
    with TestClient(app).websocket_connect(_URL, headers={"X-Forwarded-Email": _ADDER}):
        pass

    (call,) = calls
    assert call["read_only"] is False
    assert call["keystrokes"](b"a\x1b[Zb") == b"ab"


@pytest.mark.parametrize(
    ("frames", "sent"),
    [
        ([b"\x1b[", b"Z"], [b"\x1b[", b""]),
        ([b"\x1b", b"[Z"], [b"\x1b", b""]),
        ([b"\x1b", b"[", b"Z"], [b"\x1b", b"[", b""]),
        ([b"\x1b[9;", b"2u"], [b"\x1b[9;", b""]),
        ([b"\x1b[9;2:1", b"u"], [b"\x1b[9;2:1", b""]),
        ([b"x\x1b[", b"Zy"], [b"x\x1b[", b"y"]),
        ([b"\x1b", b"m"], [b"\x1b", b""]),
        ([b"\x1b[27;2;", b"9~"], [b"\x1b[27;2;", b""]),
        # Esc alone is never held back: it stops the agent.
        ([b"\x1b"], [b"\x1b"]),
        ([b"\x1b[", b"A"], [b"\x1b[", b"A"]),
        ([b"ls -la\r", b"pwd\r"], [b"ls -la\r", b"pwd\r"]),
    ],
)
def test_a_mode_key_split_across_frames_never_completes(
    frames: list[bytes], sent: list[bytes]
) -> None:
    keys = ModeCycleFilter()
    assert [keys(frame) for frame in frames] == sent


@pytest.mark.parametrize(
    "typed", [b"\x1b[Z", b"\x1bm", b"\x1bM", b"\x1b[109;3u", b"\x1b[27;2;9~", b"\x1b[9;2u"]
)
def test_every_mode_key_is_dropped_whole(typed: bytes) -> None:
    assert ModeCycleFilter()(b"a" + typed + b"b") == b"ab"


async def test_the_relay_drops_shift_tab_split_across_frames() -> None:
    frames: list[dict[str, Any]] = [
        {"type": "websocket.receive", "bytes": b"\x1b["},
        {"type": "websocket.receive", "bytes": b"Z"},
        {"type": "websocket.receive", "bytes": b"ok"},
        {"type": "websocket.disconnect"},
    ]

    class _Browser:
        async def receive(self) -> dict[str, Any]:
            return frames.pop(0)

        async def send_bytes(self, data: bytes) -> None:
            pass

        async def send_text(self, data: str) -> None:
            pass

    class _Runner:
        def __init__(self) -> None:
            self.sent: list[Any] = []

        async def send(self, data: Any) -> None:
            self.sent.append(data)

        async def recv(self) -> Any:
            await asyncio.sleep(3600)

    runner = _Runner()
    await _shuttle_ws_frames(_Browser(), runner, keystrokes=ModeCycleFilter())  # type: ignore[arg-type]
    assert runner.sent == [b"\x1b[", b"ok"]


@_ROOM_AGENTS
async def test_launchers_open_a_room_agents_terminal_without_its_address(
    runner_globals_reset: None, agent: str
) -> None:
    """``zof-neutral claude`` and ``/terminal`` read the address; a room agent has none."""
    app = _sessions_app(_ConversationStore())
    _rooms(app, True)
    _agent_session(app, agent)
    payload = _terminals_only_payload()
    payload["data"][0]["metadata"]["tmux_socket"] = "/tmp/zof-neutral-terminal-x/tmux.sock"  # type: ignore[index]
    set_runner_router(_FakeRunnerRouter(_FakeRunnerClient(payload=payload)))  # type: ignore[arg-type]

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        resp = await client.get(f"/v1/sessions/{SID}/resources/terminals")

    assert resp.status_code == 200, resp.text
    assert "tmux_socket" not in resp.text
    assert ROOM_AGENT_TERMINAL_CLOSED in resp.text


async def test_a_relay_attach_opened_before_the_room_labels_stops_typing_once_they_land(
    runner_client_reset: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A member's room labels are saved after its session is created."""
    import time

    from zof_neutral.server.routes import terminal_attach

    monkeypatch.setattr(terminal_attach, "_ROOM_RECHECK_SECONDS", 0.0)
    app = _attach_app("")
    conn = _FakeRunnerWSConn(wait_close_after=2)
    set_runner_ws_factory(_FakeRunnerWSFactory(conn))
    with TestClient(app).websocket_connect(_URL, headers={"X-Forwarded-Email": _ADDER}) as ws:
        ws.send_bytes(b"ls\r")
        deadline = time.monotonic() + 5
        while not conn.received and time.monotonic() < deadline:
            time.sleep(0.01)
        _STORES[app].add("conv_agent", labels=_MEMBER)
        ws.send_bytes(b"\x1b[Z")
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_bytes()
    assert (closed.value.code, closed.value.reason) == (4405, ROOM_AGENT_TERMINAL_CLOSED)
    assert conn.received == [b"ls\r"]
