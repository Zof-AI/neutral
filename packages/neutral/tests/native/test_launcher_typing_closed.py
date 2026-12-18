"""Every launcher says why a room's terminal takes no typing, then ends, instead of attaching."""

from __future__ import annotations

import importlib
from typing import Any

import httpx
import pytest

from zof_neutral.native.native_terminal import RoomTypingClosed, end_if_typing_closed

REASON = "Type in the room; the agent works in its copy."
CLOSED = {"running": True, "typing_closed": REASON, "room_session_id": "conv_room"}
FROM_PAYLOAD = [
    "antigravity",
    "codex",
    "cursor",
    "devin",
    "goose",
    "hermes",
    "kimi",
    "kiro",
    "opencode",
    "pi",
    "qwen",
]


def _terminal(metadata: dict[str, object]) -> dict[str, object]:
    return {"id": "terminal_x_main", "type": "terminal", "metadata": metadata}


@pytest.mark.parametrize("agent", FROM_PAYLOAD)
def test_the_launcher_ends_with_the_rooms_reason(agent: str) -> None:
    launcher = importlib.import_module(f"zof_neutral.harnesses.{agent}_native.main")
    read: Any = getattr(launcher, f"_launched_{agent}_terminal_from_payload")
    with pytest.raises(RoomTypingClosed) as ended:
        read(_terminal(CLOSED))
    assert ended.value.message == f"{REASON}\nOpen the room: zof-neutral attach conv_room"
    open_one = read(_terminal({"tmux_socket": "/tmp/t/tmux.sock", "tmux_target": "main"}))
    assert (str(open_one.tmux_socket), open_one.tmux_target) == ("/tmp/t/tmux.sock", "main")


async def test_the_claude_launcher_ends_with_the_rooms_reason() -> None:
    from zof_neutral.harnesses.claude_native.main import _read_claude_terminal_tmux

    answers = [CLOSED, {"tmux_socket": "/tmp/t/tmux.sock", "tmux_target": "main"}]
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json=_terminal(answers.pop(0)))
    )
    async with httpx.AsyncClient(transport=transport, base_url="http://s") as client:
        with pytest.raises(RoomTypingClosed):
            await _read_claude_terminal_tmux(client, "conv_room")
        assert (await _read_claude_terminal_tmux(client, "conv_room")).target == "main"


def test_the_reason_prints_plainly_and_cannot_drive_the_terminal(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(RoomTypingClosed) as ended:
        end_if_typing_closed({"typing_closed": "Gone\x1b[2J", "room_session_id": "c\x07"})
    ended.value.show()
    shown = capsys.readouterr().err
    assert shown.startswith("Gone\\x1b[2J\n")
    assert "\x1b" not in shown and "\x07" not in shown
