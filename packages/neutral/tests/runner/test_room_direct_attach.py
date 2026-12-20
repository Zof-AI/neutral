"""The runner's loopback listener takes no typing into a room's sessions; only the relay checks."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from zof_neutral.runner.direct_attach import create_direct_attach_app
from zof_neutral.runner.room_typing import DIRECT_TYPING_REFUSED, RoomTyping
from zof_neutral.terminals.ws_common import WS_CLOSE_TERMINAL_DETACHED

_URL = "/v1/sessions/conv_agent/resources/terminals/terminal_claude_main/attach?token=t"


def _app(refusal: str | None, attached: list[bool]) -> Any:
    async def handler(websocket: Any, session_id: str, terminal_id: str, **kw: Any) -> None:
        del session_id, terminal_id
        attached.append(kw["read_only"])
        await websocket.accept()
        await websocket.send_bytes(b"output")
        await websocket.close()

    return create_direct_attach_app(
        handler, token="t", allowed_origins=frozenset(), typing_refused=lambda _sid: refusal
    )


def test_a_room_sessions_terminal_refuses_typing_on_the_loopback_listener() -> None:
    attached: list[bool] = []
    with TestClient(_app(DIRECT_TYPING_REFUSED, attached)).websocket_connect(_URL) as ws:
        assert DIRECT_TYPING_REFUSED in ws.receive_bytes().decode()
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_bytes()
    assert closed.value.code == WS_CLOSE_TERMINAL_DETACHED
    assert attached == []


def test_a_room_sessions_terminal_can_still_be_watched_on_the_loopback_listener() -> None:
    attached: list[bool] = []
    with TestClient(_app(DIRECT_TYPING_REFUSED, attached)).websocket_connect(
        f"{_URL}&read_only=true"
    ) as ws:
        assert ws.receive_bytes() == b"output"
    assert attached == [True]


def test_other_sessions_type_on_the_loopback_listener() -> None:
    attached: list[bool] = []
    with TestClient(_app(None, attached)).websocket_connect(_URL) as ws:
        assert ws.receive_bytes() == b"output"
    assert attached == [False]


class _Resources:
    terminal_registry = None


@pytest.mark.parametrize(
    "labels",
    [
        {"neutral.room": "r", "neutral.room_agent": "claude"},
        {"neutral.room.sub_agent": "r"},
        {"neutral.agent.codex": "{}"},
    ],
)
async def test_a_runner_hosting_a_room_session_sends_typing_through_the_relay(
    labels: dict[str, str],
) -> None:
    typing = RoomTyping(_Resources(), None)  # type: ignore[arg-type]
    assert typing.direct_typing_refusal("conv_agent") is None

    await typing.starting("conv_agent", labels)

    assert typing.direct_typing_refusal("conv_agent") == DIRECT_TYPING_REFUSED
    assert typing.direct_typing_refusal("conv_its_sub_agent") == DIRECT_TYPING_REFUSED


async def test_a_runner_with_no_room_session_keeps_the_loopback_listener() -> None:
    typing = RoomTyping(_Resources(), None)  # type: ignore[arg-type]
    await typing.starting("conv_mine", {"zof_neutral.claude_native.permission_mode": "default"})
    assert typing.direct_typing_refusal("conv_mine") is None
