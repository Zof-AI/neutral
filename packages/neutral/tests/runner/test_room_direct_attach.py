"""The loopback listener types only into sessions the server says are outside rooms."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from zof_neutral.runner import direct_attach
from zof_neutral.runner.direct_attach import create_direct_attach_app
from zof_neutral.runner.room_typing import DIRECT_TYPING_REFUSED, RoomTyping
from zof_neutral.terminals.ws_common import WS_CLOSE_TERMINAL_DETACHED

_ROOM = "conv_agent"
_PLAIN = "conv_plain"


def _url(session_id: str, read_only: bool = False) -> str:
    query = "&read_only=true" if read_only else ""
    return (
        f"/v1/sessions/{session_id}/resources/terminals/terminal_claude_main/attach?token=t{query}"
    )


def _app(rooms: set[str], seen: list[Any]) -> Any:
    async def refused(session_id: str) -> str | None:
        return DIRECT_TYPING_REFUSED if session_id in rooms else None

    async def handler(websocket: Any, session_id: str, terminal_id: str, **kw: Any) -> None:
        del terminal_id
        seen.append((session_id, kw["read_only"]))
        await websocket.accept()
        ended = kw.get("typing_ended")
        await websocket.send_bytes(b"output")
        if ended is not None:
            # Stays open while typing is allowed, as the real bridge does.
            for _ in range(200):
                if ended() is not None:
                    await websocket.send_bytes(ended().encode())
                    break
                await asyncio.sleep(0.01)
        await websocket.close()

    return create_direct_attach_app(
        handler, token="t", allowed_origins=frozenset(), typing_refused=refused
    )


def test_a_room_sessions_terminal_refuses_typing_on_the_loopback_listener() -> None:
    seen: list[Any] = []
    with TestClient(_app({_ROOM}, seen)).websocket_connect(_url(_ROOM)) as ws:
        assert DIRECT_TYPING_REFUSED in ws.receive_bytes().decode()
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_bytes()
    assert closed.value.code == WS_CLOSE_TERMINAL_DETACHED
    assert seen == []


def test_a_room_sessions_terminal_can_still_be_watched_on_the_loopback_listener() -> None:
    seen: list[Any] = []
    with TestClient(_app({_ROOM}, seen)).websocket_connect(_url(_ROOM, read_only=True)) as ws:
        assert ws.receive_bytes() == b"output"
    assert seen == [(_ROOM, True)]


def test_a_plain_chat_on_a_runner_that_hosts_a_room_session_still_types() -> None:
    seen: list[Any] = []
    with TestClient(_app({_ROOM}, seen)).websocket_connect(_url(_PLAIN)) as ws:
        assert ws.receive_bytes() == b"output"
    assert seen == [(_PLAIN, False)]


def test_typing_ends_once_the_session_joins_a_room_while_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A member's room labels are saved after it starts, so an open attach asks again."""
    monkeypatch.setattr(direct_attach, "TYPING_RECHECK_S", 0.01)
    rooms: set[str] = set()
    seen: list[Any] = []
    with TestClient(_app(rooms, seen)).websocket_connect(_url(_PLAIN)) as ws:
        assert ws.receive_bytes() == b"output"
        rooms.add(_PLAIN)
        assert ws.receive_bytes().decode() == DIRECT_TYPING_REFUSED


class _Server:
    def __init__(self, answers: dict[str, httpx.Response | Exception]) -> None:
        self.answers = answers

    async def get(self, path: str, **_: Any) -> httpx.Response:
        answer = self.answers[path.split("/")[3]]
        if isinstance(answer, Exception):
            raise answer
        return answer


class _Resources:
    terminal_registry = None


def _typing(answers: dict[str, httpx.Response | Exception]) -> RoomTyping:
    return RoomTyping(_Resources(), _Server(answers))  # type: ignore[arg-type]


async def test_the_runner_asks_the_server_per_session() -> None:
    typing = _typing(
        {
            _PLAIN: httpx.Response(200, json={"typing_via_relay": False}),
            _ROOM: httpx.Response(200, json={"typing_via_relay": True}),
        }
    )
    assert await typing.direct_typing_refusal(_PLAIN) is None
    assert await typing.direct_typing_refusal(_ROOM) == DIRECT_TYPING_REFUSED


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json={"typing_closed": False}),
        httpx.Response(404, json={}),
        httpx.Response(503, json={}),
        httpx.ConnectError("server away"),
    ],
    ids=["older_server", "unknown_session", "server_busy", "server_away"],
)
async def test_an_answer_the_runner_cant_get_sends_typing_through_the_relay(
    answer: httpx.Response | Exception,
) -> None:
    typing = _typing({_PLAIN: answer})
    assert await typing.direct_typing_refusal(_PLAIN) == DIRECT_TYPING_REFUSED


async def test_an_open_attach_stops_asking_once_the_join_window_has_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Labels are saved within a join; later joins close typing through the runner instead."""
    monkeypatch.setattr(direct_attach, "TYPING_RECHECK_S", 0.01)
    monkeypatch.setattr(direct_attach, "TYPING_RECHECK_WINDOW_S", 0.05)
    asked: list[str] = []

    async def refused(session_id: str) -> str | None:
        asked.append(session_id)
        return None

    ended: list[str] = []
    await asyncio.wait_for(direct_attach._watch_typing(_PLAIN, refused, ended), timeout=1.0)
    asked_in_window = len(asked)
    await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- proves no later asks
    assert 0 < asked_in_window <= 6
    assert len(asked) == asked_in_window
    assert ended == []
