"""A room in the chat screen: names, the agent list and who gets what you type."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from prompt_toolkit.formatted_text import to_plain_text

from zof_neutral.repl import _room

MEMBERS = {
    "people": [{"id": "u_me", "name": "Ada"}, {"id": "u_sam", "name": "Sam"}],
    "agents": [
        {
            "key": "codex",
            "name": "Codex",
            "status": "working",
            "default": True,
            "added_by": "u_me",
        },
        {
            "key": "claude-frontend",
            "name": "Claude Code · frontend",
            "status": "idle",
            "added_by": "u_sam",
            "added_by_name": "Sam",
        },
        {
            "key": "opencode",
            "name": "OpenCode",
            "status": "mystery",
            "added_by": "u_sam",
            "added_by_name": "Sam",
        },
    ],
}


def _room_of(body: dict[str, Any] = MEMBERS, me: str | None = "u_me") -> _room.Room:
    return _room.room_from_members(body, me, "Checkout retry")


def _plain(rows: list[list[tuple[str, str]]]) -> list[str]:
    return [to_plain_text(row) for row in rows]


def test_names_say_whose_agent_it_is() -> None:
    room = _room_of()
    assert room.whose(room.agent("codex")) == "yours"  # type: ignore[arg-type]
    assert room.whose(room.agent("claude-frontend")) == "Sam's"  # type: ignore[arg-type]


def test_people_are_named_and_you_are_you() -> None:
    room = _room_of()
    assert room.author("u_me") == ("You", True)
    assert room.author("u_sam") == ("Sam", False)
    assert room.author("u_gone") == ("Someone", False)


def test_without_sign_in_one_person_is_you() -> None:
    room = _room_of({**MEMBERS, "people": [{"id": "local", "name": "local"}]}, me=None)
    assert room.author("local") == ("You", True)


def test_unknown_states_read_as_offline() -> None:
    assert _room_of().agent("opencode").status == "offline"  # type: ignore[union-attr]


def test_slots_follow_join_order() -> None:
    assert [a.slot for a in _room_of().agents] == [1, 2, 3]


def test_recipient_follows_a_leading_tag_and_defaults_to_the_room_agent() -> None:
    room = _room_of()
    assert room.recipient("hello")[0].key == "codex"  # type: ignore[union-attr]
    assert room.recipient("@claude-frontend keep the text")[0].key == "claude-frontend"  # type: ignore[union-attr]
    assert room.recipient("@OpenCode, retest")[0].key == "opencode"  # type: ignore[union-attr]
    agent, note = room.recipient("@nobody do it")
    assert agent is None and note == "no agent called @nobody here"


def test_untrusted_names_are_inert() -> None:
    body = {
        "people": [{"id": "u_me", "name": "Ada"}, {"id": "u_x", "name": "Eve\x1b]0;owned\x07"}],
        "agents": [
            {
                "key": "a",
                "name": "Bad\x1b[2J",
                "status": "idle",
                "default": True,
                "added_by": "u_x",
                "added_by_name": "Eve\x1b[31m",
            },
            {"key": "b", "name": "B", "status": "idle"},
        ],
    }
    room = _room_of(body)
    name, _ = room.author("u_x")
    assert "\x1b" not in name and "\x07" not in name
    rows = "\n".join(_plain(_room.agent_rows(room, 80)))
    assert "\x1b" not in rows
    assert "\x1b" not in room.whose(room.agent("a"))  # type: ignore[arg-type]


def test_agent_list_at_80_columns() -> None:
    rows = _plain(_room.agent_rows(_room_of(), 80))
    assert rows[0] == "  ─ Checkout retry  2 people · 3 agents"
    assert rows[1].startswith("    ● working    Codex")
    assert rows[1].rstrip().endswith("yours")
    assert rows[2].startswith("    ○ idle       Claude Code · frontend")
    assert rows[3].startswith("    ◌ offline    OpenCode")
    assert all(len(r) <= 78 for r in rows)


def test_agent_list_folds_to_one_line_when_narrow() -> None:
    rows = _plain(_room.agent_rows(_room_of(), 50))
    assert rows[1] == "    Agents: 1 working, 2 not"
    assert all(len(r) <= 50 for r in rows)


def test_more_than_four_agents_are_counted() -> None:
    agents = [{"key": f"a{i}", "name": f"Agent {i}", "status": "idle"} for i in range(7)]
    rows = _plain(_room.agent_rows(_room_of({**MEMBERS, "agents": agents}), 100))
    assert len(rows) == 6
    assert rows[-1] == "    and 3 more"


def test_a_lost_connection_says_the_list_may_be_old() -> None:
    rows = _plain(_room.agent_rows(_room_of().marked_stale(), 100))
    assert "as of last refresh" in rows[0]


def test_one_agent_and_one_person_is_a_plain_chat() -> None:
    body = {"people": [{"id": "u_me", "name": "Ada"}], "agents": [MEMBERS["agents"][0]]}
    assert not _room_of(body).is_room


def _client(members: Any, me: Any = (200, {"id": "u_me"})) -> Any:
    async def get(url: str, timeout: Any) -> httpx.Response:
        answer = me if url.endswith("/v1/me") else members
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body)

    return SimpleNamespace(_http=SimpleNamespace(get=get), _base_url="http://s")


@pytest.mark.asyncio
async def test_load_room_reads_members_and_me() -> None:
    room, ok = await _room.load_room(_client((200, MEMBERS)), "conv_1", "Checkout retry")
    assert ok and room is not None and room.me == "u_me"


@pytest.mark.asyncio
async def test_load_room_failure_is_unreachable_not_empty() -> None:
    room, ok = await _room.load_room(_client(httpx.ConnectError("down")), "conv_1")
    assert (room, ok) == (None, False)
    room, ok = await _room.load_room(_client((503, {})), "conv_1")
    assert (room, ok) == (None, False)


@pytest.mark.asyncio
async def test_load_room_without_access_is_a_plain_chat() -> None:
    assert await _room.load_room(_client((404, {})), "conv_1") == (None, True)


@pytest.mark.asyncio
async def test_load_room_without_me_still_names_others() -> None:
    room, ok = await _room.load_room(_client((200, MEMBERS), me=(401, {})), "conv_1")
    assert ok and room is not None and room.me is None
    assert room.author("u_sam") == ("Sam", False)


class _Host:
    def __init__(self) -> None:
        self.outputs: list[Any] = []

    def output(self, item: Any) -> None:
        self.outputs.append(item)

    def plain(self) -> str:
        import io

        from rich.console import Console

        buf = io.StringIO()
        console = Console(file=buf, width=80, color_system=None)
        for item in self.outputs:
            console.print(item)
        return buf.getvalue()


def _mirrored_reply_event() -> Any:
    """The event the server publishes for a room agent's reply (``_publish_item``)."""
    from zof_neutral.repl._repl import _server_event_to_sdk_event
    from zof_neutral.server.schemas import OutputItemDoneEvent

    event = OutputItemDoneEvent(
        type="response.output_item.done",
        item={
            "type": "message",
            "role": "assistant",
            "room_agent": {"key": "claude-frontend", "name": "Claude Code · frontend"},
            "content": [{"type": "output_text", "text": "Kept the old error text."}],
        },
    )
    return _server_event_to_sdk_event(event)


def test_mirrored_room_reply_prints_with_its_agent_name() -> None:
    from zof_neutral_ui_sdk.terminal import RichBlockFormatter

    from zof_neutral.repl._repl import _render_room_reply

    fmt = RichBlockFormatter(theme="dark")
    fmt.clock = lambda: "10:44"
    host = _Host()
    assert _render_room_reply(_mirrored_reply_event().item, _room_of(), host, fmt)  # type: ignore[arg-type]
    assert "  Claude Code · frontend  Sam's · 10:44\n  Kept the old error text." in host.plain()


def test_other_items_and_plain_chats_are_left_to_the_usual_path() -> None:
    from zof_neutral_ui_sdk.terminal import RichBlockFormatter

    from zof_neutral.repl._repl import _render_room_reply

    fmt, host = RichBlockFormatter(), _Host()
    item = _mirrored_reply_event().item
    assert not _render_room_reply(item, None, host, fmt)  # type: ignore[arg-type]
    plain = {k: v for k, v in item.items() if k != "room_agent"}
    assert not _render_room_reply(plain, _room_of(), host, fmt)  # type: ignore[arg-type]
    assert host.outputs == []


@pytest.mark.parametrize("columns", [40, 50, 60, 80])
def test_every_row_fits_even_stale_with_long_names(columns: int) -> None:
    body = {
        "people": [{"id": "u_me", "name": "Ada"}, {"id": "u_x", "name": "X"}],
        "agents": [
            {
                "key": "a",
                "name": "A" * 60,
                "status": "working",
                "default": True,
                "added_by": "u_x",
                "added_by_name": "B" * 60,
            },
            {
                "key": "b",
                "name": "B",
                "status": "idle",
                "added_by": "u_x",
                "added_by_name": "C" * 60,
            },
        ],
    }
    room = _room.room_from_members(body, "u_me", "T" * 80).marked_stale()
    for row in _plain(_room.agent_rows(room, columns)):
        assert len(row) <= columns - 2, (columns, row)
