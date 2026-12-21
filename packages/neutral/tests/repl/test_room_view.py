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


def _client(members: Any, me: Any = (200, {"user_id": "u_me", "is_admin": False})) -> Any:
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


@pytest.mark.asyncio
async def test_load_room_reads_requests_waiting_for_you_only_with_an_agent_of_yours() -> None:
    asked = {"id": "req_1", "agent": "a", "agent_name": "Codex", "from_name": "Sam"}
    asked |= {"created_at": "2026-01-01T00:00:00Z", "expires_at": "2026-01-02T00:00:00Z"}
    reads: list[str] = []

    def client(members: dict[str, Any]) -> Any:
        async def get(url: str, timeout: Any) -> httpx.Response:
            reads.append(url.removeprefix("http://s"))
            if url.endswith("/v1/me"):
                return httpx.Response(200, json={"user_id": "u_me"})
            if url.endswith("/requests"):
                return httpx.Response(200, json={"requests": [asked, {"id": 3}]})
            if url.endswith("/members"):
                return httpx.Response(200, json=members)
            return httpx.Response(404, json={})

        return SimpleNamespace(_http=SimpleNamespace(get=get), _base_url="http://s")

    mine = {**MEMBERS, "agents": [{**MEMBERS["agents"][0], "session_id": "s_a"}]}
    mine["agents"] += MEMBERS["agents"][1:]
    room, ok = await _room.load_room(client(mine), "conv_1")
    assert ok and room is not None
    assert [(r.id, r.agent_name, r.from_name) for r in room.requests] == [
        ("req_1", "Codex", "Sam")
    ]
    reads.clear()
    room, ok = await _room.load_room(client(MEMBERS), "conv_1")
    assert ok and room is not None and room.requests == ()
    assert "/v1/sessions/conv_1/requests" not in reads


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


def test_a_zof_notice_prints_as_zof_not_as_the_rooms_agent() -> None:
    from zof_neutral_ui_sdk.terminal import RichBlockFormatter

    from zof_neutral.repl._repl import _render_room_reply

    fmt = RichBlockFormatter(theme="dark")
    fmt.agent_name = "Claude Code"
    fmt.clock = lambda: "10:45"
    host = _Host()
    notice = {
        "type": "message",
        "role": "assistant",
        "model": "zof",
        "content": [{"type": "output_text", "text": "Ada stopped Codex."}],
    }
    assert _render_room_reply(notice, _room_of(), host, fmt)
    assert "  Zof  10:45\n  Ada stopped Codex." in host.plain()
    assert "Claude Code" not in host.plain()


def test_history_names_each_reply_by_who_wrote_it_and_when() -> None:
    import time

    from zof_neutral_ui_sdk.terminal import RichBlockFormatter

    from zof_neutral.repl._repl import _render_history_item

    fmt = RichBlockFormatter(theme="dark")
    fmt.agent_name = "Claude Code"
    fmt.clock = lambda: "23:59"
    host = _Host()
    at = time.mktime((2026, 1, 2, 9, 5, 0, 0, 0, -1))

    def said(text: str, **extra: Any) -> dict[str, Any]:
        content = [{"type": "output_text", "text": text}]
        return {
            "type": "message",
            "role": "assistant",
            "created_at": at,
            "content": content,
            **extra,
        }

    _render_history_item(
        said("I'm Codex.", room_agent={"key": "codex", "name": "Codex"}), host, fmt
    )
    _render_history_item(said("Ada landed Codex's work.", model="zof"), host, fmt)
    _render_history_item(said("Plain reply.", model="claude-native-ui"), host, fmt)
    _render_history_item(
        {
            "type": "message",
            "role": "user",
            "created_at": at,
            "content": [{"type": "input_text", "text": "hi"}],
        },
        host,
        fmt,
    )
    shown = host.plain()
    assert "  Codex  09:05\n  I'm Codex." in shown
    assert "  Zof  09:05\n  Ada landed Codex's work." in shown
    assert "  Claude Code  09:05\n  Plain reply." in shown
    assert "  You  09:05\n" in shown
    assert "23:59" not in shown


def test_history_names_a_teammates_message_as_live_messages_do() -> None:
    from zof_neutral_ui_sdk.terminal import RichBlockFormatter

    from zof_neutral.repl._repl import _render_history_item

    fmt, host = RichBlockFormatter(theme="dark"), _Host()

    def asked(text: str, created_by: str | None) -> dict[str, Any]:
        return {
            "type": "message",
            "role": "user",
            "created_by": created_by,
            "content": [{"type": "input_text", "text": text}],
        }

    _render_history_item(asked("from Sam", "u_sam"), host, fmt, room=_room_of())
    _render_history_item(asked("from me", "u_me"), host, fmt, room=_room_of())
    shown = host.plain()
    assert "Sam" in shown.split("from Sam")[0]
    assert "You" not in shown.split("from Sam")[0]
    assert "You" in shown.split("from Sam")[1].split("from me")[0]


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


def _waiting_room() -> _room.Room:
    agents = [dict(a) for a in MEMBERS["agents"]]
    agents[0]["session_id"] = "conv_codex"
    return _room.room_from_members({**MEMBERS, "agents": agents}, "u_me", "Checkout retry")


def test_an_agent_waiting_for_approval_comes_first_and_says_so() -> None:
    room = _waiting_room().with_waiting({"codex"})
    rows = _plain(_room.agent_rows(room, 80))
    assert rows[1].split()[:5] == ["!", "waiting", "for", "approval", "Codex"]
    assert all(len(r) <= 78 for r in rows)
    assert "1 waiting" in _plain(_room.agent_rows(room, 50))[1]


def test_an_offline_agent_never_reads_as_waiting() -> None:
    room = _room_of().with_waiting({"opencode"})
    assert room.agent("opencode").status == "offline"  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_only_your_own_agents_sessions_are_read_for_approvals() -> None:
    asked: list[str] = []

    async def get(url: str, timeout: Any) -> httpx.Response:
        asked.append(url)
        if url.endswith("/members"):
            agents = [dict(a) for a in MEMBERS["agents"]]
            agents[0]["session_id"] = "conv_codex"
            return httpx.Response(200, json={**MEMBERS, "agents": agents})
        if url.endswith("/v1/me"):
            return httpx.Response(200, json={"user_id": "u_me"})
        return httpx.Response(200, json={"pending_elicitations_count": 1})

    client = SimpleNamespace(_http=SimpleNamespace(get=get), _base_url="http://s")
    room, ok = await _room.load_room(client, "conv_1")
    assert ok and room is not None and room.agent("codex").status == "waiting"  # type: ignore[union-attr]
    assert [u for u in asked if "conv_codex" in u] == ["http://s/v1/sessions/conv_codex"]
    assert not any("claude-frontend" in u for u in asked)


@pytest.mark.asyncio
async def test_an_unreadable_approval_count_is_not_waiting() -> None:
    async def get(url: str, timeout: Any) -> httpx.Response:
        if url.endswith("/members"):
            return httpx.Response(
                200,
                json={
                    **MEMBERS,
                    "agents": [
                        {**MEMBERS["agents"][0], "session_id": "s"},
                        *MEMBERS["agents"][1:],
                    ],
                },
            )
        if url.endswith("/v1/me"):
            return httpx.Response(200, json={"user_id": "u_me"})
        raise httpx.ConnectError("down")

    room, _ = await _room.load_room(
        SimpleNamespace(_http=SimpleNamespace(get=get), _base_url="http://s"), "c"
    )
    assert room is not None and room.agent("codex").status == "working"  # type: ignore[union-attr]


def test_people_lists_everyone_and_each_agents_state() -> None:
    body = {
        **MEMBERS,
        "agents": [
            *MEMBERS["agents"],
            {"key": "old", "name": "Pi", "idle": True, "status": "idle"},
        ],
    }
    lines = _room.who_is_here(_room_of(body))
    assert lines[0] == "Checkout retry"
    assert lines[1] == "  People  Ada (you), Sam"
    assert "gets untagged messages" in lines[2] and "yours" in lines[2]
    assert "handed off" in lines[-1]


def test_stale_keeps_every_field() -> None:
    room = _waiting_room().marked_stale()
    assert room.stale and room.agent("codex").session_id == "conv_codex"  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("harness", "shown"),
    [
        ("claude-native", "Claude Code"),
        ("opencode-native", "OpenCode"),
        ("my-harness", "my-harness"),
    ],
)
def test_the_attach_banner_names_the_agent_kind_not_its_harness_id(
    harness: str, shown: str
) -> None:
    from zof_neutral.repl._repl import _attach_startup_header

    assert _attach_startup_header(harness).model_label == shown
    assert _attach_startup_header(None).model_label is None
