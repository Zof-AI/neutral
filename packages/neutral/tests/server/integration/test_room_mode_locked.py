"""A room agent's mode is the room's: no route or keystroke sets it looser."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from zof_neutral.server.auth import LEVEL_OWNER

_ADDER = "adder@example.test"


def _session(db_uri: str, labels: dict[str, str]) -> str:
    from zof_neutral.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    store = SqlAlchemyConversationStore(db_uri)
    session = store.create_conversation(terminal_launch_args=["--permission-mode", "default"])
    if labels:
        store.set_labels(session.id, labels)
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(_ADDER)
    permissions.grant(_ADDER, session.id, LEVEL_OWNER)
    return session.id


@pytest.mark.parametrize(
    "labels",
    [
        {"neutral.room": "a" * 32, "neutral.room_agent": "claude"},
        {"neutral.room.sub_agent": "a" * 32},
    ],
    ids=["member", "sub-agent"],
)
@pytest.mark.parametrize(
    "edit",
    [
        {"permission_mode": "auto"},
        {"permission_mode": "bypassPermissions"},
        {"terminal_launch_args": ["--permission-mode", "auto"]},
        {"terminal_launch_args": ["--dangerously-skip-permissions"]},
        {"approval_mode": "full-access"},
        {"labels": {"zof_neutral.claude_native.permission_mode": "auto"}},
    ],
)
async def test_the_adder_cant_set_a_room_agent_looser_by_patch(
    auth_client: httpx.AsyncClient, db_uri: str, labels: dict[str, str], edit: dict[str, Any]
) -> None:
    session_id = await asyncio.to_thread(_session, db_uri, labels)
    response = await auth_client.patch(
        f"/v1/sessions/{session_id}", headers={"X-Forwarded-Email": _ADDER}, json=edit
    )
    assert response.status_code == 403, response.text
    assert "room's mode" in response.json()["error"]["message"]


async def test_a_session_outside_a_room_is_not_refused_for_the_room(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    session_id = await asyncio.to_thread(_session, db_uri, {})
    response = await auth_client.patch(
        f"/v1/sessions/{session_id}",
        headers={"X-Forwarded-Email": _ADDER},
        json={"terminal_launch_args": ["--permission-mode", "plan"]},
    )
    assert "room's mode" not in response.text


@pytest.mark.parametrize(
    ("typed", "sent"),
    [
        (b"\x1b[Z", b""),
        (b"ab\x1b[Zcd", b"abcd"),
        (b"\x1b[9;2u", b""),
        (b"\x1b[9;2:1u", b""),
        (b"ls -la\r", b"ls -la\r"),
        (b"\x1b[A", b"\x1b[A"),
    ],
)
def test_shift_tab_never_reaches_a_room_agents_terminal(typed: bytes, sent: bytes) -> None:
    from zof_neutral.server.routes.terminal_attach import without_mode_cycle

    assert without_mode_cycle(typed) == sent


async def test_the_terminal_proxy_drops_shift_tab_when_asked() -> None:
    from zof_neutral.server.routes.terminal_attach import _shuttle_ws_frames, without_mode_cycle

    frames = [
        {"type": "websocket.receive", "bytes": b"x\x1b[Zy"},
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
    await _shuttle_ws_frames(_Browser(), runner, keystrokes=without_mode_cycle)  # type: ignore[arg-type]
    assert runner.sent == [b"xy"]
