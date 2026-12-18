"""Ctrl+O never opens a writable terminal of a session that takes input only from its room."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from zof_neutral_ui_sdk import OverlayTarget

from zof_neutral.repl import _repl

REASON = "Type in the room; the agent works in its copy."
OPEN = {"metadata": {"tmux_socket": "/tmp/s/tmux.sock", "tmux_target": "main"}}


def _client(answer: Any) -> Any:
    async def get(url: str, timeout: float) -> httpx.Response:
        assert url == "http://s/v1/sessions/conv_1/resources/terminals/terminal_bash_s1"
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body)

    return SimpleNamespace(_http=SimpleNamespace(get=get), _base_url="http://s")


async def _press(
    monkeypatch: pytest.MonkeyPatch,
    answer: Any,
    *,
    read_only: bool = False,
    listed: bool = True,
    label: str = "bash:s1",
) -> list[str]:
    """Press O (or R) on a terminal; return the tmux commands it ran."""
    ran: list[str] = []
    info = _repl._TerminalInfo(
        name="bash", session="s1", socket="/tmp/s/tmux.sock", target="main", conv_id="conv_1"
    )

    async def items(*_args: Any) -> list[Any]:
        return []

    monkeypatch.setenv("TMUX", "/tmp/mine,1,0")
    monkeypatch.setattr(_repl, "_list_all_conversation_items", items)
    monkeypatch.setattr(
        _repl,
        "_reconstruct_terminals_from_items",
        lambda _items, conv_id: [info] if listed else [],
    )
    monkeypatch.setattr(_repl, "_tmux_session_alive", lambda *_args: True)
    monkeypatch.setattr(subprocess, "run", lambda argv, **_kwargs: ran.append(argv[-1]))
    target = OverlayTarget(key=_repl._terminal_target_key(info), label=label)
    await _repl._open_terminal_in_tmux(target, client=_client(answer), read_only=read_only)
    return ran


async def test_an_ordinary_chats_terminal_opens_for_typing(monkeypatch, capsys) -> None:
    assert await _press(monkeypatch, (200, OPEN)) == ["tmux -S /tmp/s/tmux.sock attach -t main"]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    "answer",
    [
        (200, {"metadata": {"typing_closed": REASON}}),
        (502, {"detail": "runner resource endpoint unavailable"}),
        (200, ["not a terminal"]),
        httpx.ConnectError("down"),
    ],
    ids=["closed", "runner error", "garbled", "server down"],
)
async def test_a_closed_or_unreadable_one_opens_read_only(monkeypatch, capsys, answer) -> None:
    assert await _press(monkeypatch, answer) == ["tmux -S /tmp/s/tmux.sock attach -r -t main"]
    assert "Opening it read-only." in capsys.readouterr().err


async def test_one_whose_address_is_withheld_says_where_to_type(monkeypatch, capsys) -> None:
    closed = (200, {"metadata": {"typing_closed": REASON + "\x1b[2J"}})
    assert await _press(monkeypatch, closed, listed=False) == []
    err = capsys.readouterr().err
    assert REASON in err and "\x1b" not in err


async def test_a_terminals_name_cannot_drive_the_screen(monkeypatch, capsys) -> None:
    gone = (404, {"error": {"message": "Terminal not found"}})
    assert await _press(monkeypatch, gone, listed=False, label="s1\x1b]52;c;eA==\x07") == []
    err = capsys.readouterr().err
    assert "no longer live" in err and "\x1b" not in err and "\x07" not in err


def test_the_startup_banner_shows_an_agents_name_as_text() -> None:
    banner = _repl._render_startup_banner_ansi("helper\x1b]0;PWN\x07")
    assert "helper" in banner and "PWN" in banner
    assert "\x1b]0;" not in banner and "\x07" not in banner
