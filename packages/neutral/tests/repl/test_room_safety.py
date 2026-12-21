"""Typed text in a terminal room never reaches an agent the person couldn't message on the web."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zof_neutral.repl import _room

MEMBERS: dict[str, Any] = {
    "people": [{"id": "u_me", "name": "Ada"}, {"id": "u_sam", "name": "Sam"}],
    "agents": [
        {"key": "codex", "name": "Codex", "status": "idle", "default": True, "added_by": "u_me"},
        {
            "key": "claude-frontend",
            "name": "Claude Code · frontend",
            "status": "idle",
            "added_by": "u_sam",
            "added_by_name": "Sam",
        },
        {"key": "pi", "name": "Pi", "status": "idle", "idle": True, "added_by": "u_me"},
    ],
}


def _room_of(level: int | None = 2, known: bool = True, me: str | None = "u_me") -> _room.Room:
    room = _room.room_from_members(MEMBERS, me, "Checkout retry")
    return replace(room, level=level, access_known=known, _by_key={})


def test_shell_lines_are_off_in_a_room() -> None:
    assert _room.input_refusal(_room_of(), "!rm -rf .") == _room.SHELL_OFF
    assert _room.input_refusal(_room_of(level=4), "!git status") == _room.SHELL_OFF


def test_a_literal_bang_is_a_message_under_the_same_rules() -> None:
    assert _room.input_refusal(_room_of(), "!!important") is None
    assert _room.input_refusal(_room_of(level=1), "!!important") == _room.VIEW_ONLY


def test_view_only_people_send_nothing() -> None:
    for text in ("hello", "@codex hello", "@zof check this"):
        assert _room.input_refusal(_room_of(level=1), text) == _room.VIEW_ONLY


def test_unread_access_sends_nothing() -> None:
    assert _room.input_refusal(_room_of(known=False), "hello") == _room.ACCESS_UNKNOWN


def test_a_server_without_sharing_lets_you_send() -> None:
    assert _room.input_refusal(_room_of(level=None, me=None), "hello") is None


def test_an_unknown_tag_is_held_not_sent_to_the_room_agent() -> None:
    said = _room.input_refusal(_room_of(), "@claude fix it")
    assert said is not None and said.startswith("No agent called @claude here")
    said = _room.input_refusal(_room_of(), "@Sam can you look?")
    assert said is not None and "nothing was sent" in said


def test_a_hostile_tag_is_named_inertly() -> None:
    said = _room.input_refusal(_room_of(), "@x\x1b[2J hi")
    assert said is not None and "\x1b" not in said


def test_an_agent_that_handed_off_takes_no_more_work() -> None:
    said = _room.input_refusal(_room_of(), "@pi carry on")
    assert said is not None and said.startswith("Pi handed its work on")


@pytest.mark.parametrize(
    "text",
    [
        "hello",
        "@codex go",
        "@Claude Code · frontend go",
        "@frontend go",
        "@claude-frontend, go",
        "@Zof check",
    ],
)
def test_editors_can_message_every_agent_and_zof(text: str) -> None:
    assert _room.input_refusal(_room_of(), text) is None


def test_a_teammates_agent_says_it_waits_for_their_ok() -> None:
    room = _room_of()
    sams = room.agent("claude-frontend")
    assert sams is not None and _room.waits_for_ok(room, sams) == "waits for Sam's OK"
    assert _room.waits_for_ok(room, room.agent("codex")) == ""  # type: ignore[arg-type]
    assert _room.waits_for_ok(_room_of(me=None), sams) == ""


@pytest.mark.parametrize(
    "command",
    [
        "/model gpt",
        "/effort high",
        "/compact",
        "/clear",
        "/new",
        "/fork",
        "/context",
        "/review-pr",
    ],
)
def test_one_agents_commands_and_skills_stay_in_its_own_session(command: str) -> None:
    assert _room.input_refusal(_room_of(level=4), command) == _room.COMMAND_OFF


@pytest.mark.parametrize(
    "command", ["/people", "/land", "/handoff codex", "/help", "/quit", "/changes"]
)
def test_room_commands_work_and_check_their_own_rules(command: str) -> None:
    assert _room.input_refusal(_room_of(level=1), command) is None


def test_the_upper_line_follows_long_names_and_labels() -> None:
    room = _room_of()
    assert room.recipient("@frontend keep it")[0].key == "claude-frontend"  # type: ignore[union-attr]
    assert room.recipient("@Claude Code · frontend keep it")[0].key == "claude-frontend"  # type: ignore[union-attr]
    assert room.recipient("@zof check")[0].key == "codex"  # type: ignore[union-attr]
    assert _room.leads_with_zof("@Zof, check") and not _room.leads_with_zof("@zofia hi")


def _client(level: Any) -> Any:
    async def get(url: str, timeout: Any) -> httpx.Response:
        if url.endswith("/members"):
            return httpx.Response(200, json=MEMBERS)
        if url.endswith("/v1/me"):
            return httpx.Response(200, json={"user_id": "u_me"})
        if isinstance(level, Exception):
            raise level
        return httpx.Response(200, json={"permission_level": level})

    return SimpleNamespace(_http=SimpleNamespace(get=get), _base_url="http://s")


@pytest.mark.asyncio
async def test_the_room_reads_your_level_and_fails_closed() -> None:
    room, _ = await _room.load_room(_client(1), "r1")
    assert room is not None and room.level == 1 and room.access_known
    assert _room.input_refusal(room, "hi") == _room.VIEW_ONLY
    room, _ = await _room.load_room(_client(httpx.ConnectError("down")), "r1")
    assert room is not None and not room.access_known
    assert _room.input_refusal(room, "hi") == _room.ACCESS_UNKNOWN
    room, _ = await _room.load_room(_client("owner"), "r1")
    assert room is not None and not room.access_known


@pytest.mark.parametrize("text", ["hello", "!ls", "/model gpt", "/cancel", "@codex go"])
def test_before_the_room_loads_nothing_goes(text: str) -> None:
    assert _room.gate_refusal(None, False, text) == _room.LOADING
    assert _room.closed(None, False)


@pytest.mark.parametrize("command", ["/people", "/quit", "/help", "/switch"])
def test_before_the_room_loads_room_commands_still_work(command: str) -> None:
    assert _room.gate_refusal(None, False, command) is None


def test_a_loaded_plain_chat_is_open_and_a_loaded_room_has_its_rules() -> None:
    assert _room.gate_refusal(None, True, "!ls") is None and not _room.closed(None, True)
    assert _room.gate_refusal(_room_of(), True, "!ls") == _room.SHELL_OFF
    assert _room.closed(_room_of(), True)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [(503, {}), httpx.ConnectError("down")])
async def test_members_unreadable_keeps_the_chat_closed(answer: Any) -> None:
    async def get(url: str, timeout: Any) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])

    client = SimpleNamespace(_http=SimpleNamespace(get=get), _base_url="http://s")
    room, loaded = await _room.load_room(client, "r1")
    assert (room, loaded) == (None, False)
    assert _room.gate_refusal(room, loaded, "!rm -rf .") == _room.LOADING


class _Session:
    def __init__(self) -> None:
        self.cancelled = 0

    async def cancel(self) -> None:
        self.cancelled += 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("room_closed", "cancels"), [(True, 0), (False, 1)])
async def test_esc_stops_the_server_reply_only_outside_a_room(
    room_closed: bool, cancels: int
) -> None:
    from zof_neutral.repl._repl import _stop_turn

    session, printed = _Session(), []
    await _stop_turn(room_closed, session, SimpleNamespace(output=printed.append))  # type: ignore[arg-type]
    assert session.cancelled == cancels
    assert bool(printed) is room_closed


@pytest.mark.parametrize(("status", "said"), [("working", True), ("idle", False)])
def test_idle_esc_in_a_room_points_to_the_web_app_while_an_agent_works(
    status: str, said: bool
) -> None:
    from zof_neutral.repl._repl import _room_escape_hint

    body = {
        "people": [{"id": "u_me", "name": "Ada"}],
        "agents": [
            {"key": "claude", "name": "Claude Code", "status": status, "default": True},
            {"key": "codex", "name": "Codex", "status": "idle"},
        ],
    }
    room = _room.room_from_members(body, "u_me", "")
    hint = _room_escape_hint(room, "http://s/c/conv_room")
    assert (
        hint == "Stopping a room's agents needs the web app: open http://s/c/conv_room"
    ) is said
    assert said or hint is None
    assert _room_escape_hint(None, "http://s/c/conv_room") is None


def test_esc_with_nothing_to_cancel_calls_the_idle_hook() -> None:
    from zof_neutral_ui_sdk.terminal import TerminalHost

    host, called = TerminalHost(model_name="test"), []
    host.on_idle_escape = lambda: called.append(True)
    (binding,) = host._kb.get_bindings_for_keys(("escape",))
    binding.handler(SimpleNamespace())
    assert called == [True]


@pytest.mark.asyncio
async def test_esc_in_a_room_says_stopping_its_agents_needs_the_web_app() -> None:
    from zof_neutral.repl._repl import _stop_turn

    session, printed = _Session(), []
    host = SimpleNamespace(output=printed.append)
    await _stop_turn(True, session, host, room_url="http://s/c/conv_room")  # type: ignore[arg-type]
    assert session.cancelled == 0
    said = "".join(str(line) for line in printed)
    assert "Stopping a room's agents needs the web app: open http://s/c/conv_room" in said


@pytest.mark.asyncio
@pytest.mark.parametrize("room_closed", [True, False])
async def test_ctrl_o_attaches_read_only_in_a_room_or_before_it_loads(room_closed: bool) -> None:
    from zof_neutral.repl._repl import _overview_attach

    opened: list[bool] = []

    async def open_terminal(target: Any, *, read_only: bool) -> None:
        opened.append(read_only)

    await _overview_attach(lambda: room_closed, open_terminal)(SimpleNamespace(key="t"))  # type: ignore[arg-type]
    assert opened == [room_closed]


@pytest.mark.asyncio
async def test_a_resumed_prompt_waits_for_the_room_then_goes_through_its_rules() -> None:
    import asyncio

    from zof_neutral.repl._repl import _send_when_room_known

    loaded, answered, sent = [False], asyncio.Event(), []

    async def send() -> None:
        # What the send path would decide at that moment.
        sent.append(_room.gate_refusal(_room_of(level=1), loaded[0], "hello"))

    task = asyncio.create_task(_send_when_room_known(lambda: loaded[0], answered, send))
    await asyncio.sleep(0.05)
    assert sent == []
    loaded[0] = True
    answered.set()
    await task
    assert sent == [_room.VIEW_ONLY]


@pytest.mark.asyncio
async def test_a_resumed_prompt_goes_at_once_when_the_room_is_known() -> None:
    import asyncio

    from zof_neutral.repl._repl import _send_when_room_known

    sent: list[str] = []

    async def send() -> None:
        sent.append("hello")

    await asyncio.wait_for(_send_when_room_known(lambda: True, asyncio.Event(), send), 1)
    assert sent == ["hello"]


@pytest.mark.asyncio
async def test_a_resumed_prompt_shows_the_refusal_if_the_room_never_answers() -> None:
    import asyncio

    from zof_neutral.repl._repl import _send_when_room_known

    said: list[str | None] = []

    async def send() -> None:
        said.append(_room.gate_refusal(None, False, "hello"))

    await _send_when_room_known(lambda: False, asyncio.Event(), send, timeout=0.05)
    assert said == [_room.LOADING]
