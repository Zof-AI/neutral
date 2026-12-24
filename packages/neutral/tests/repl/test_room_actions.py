"""Land, hand off and requests from the terminal room view: the web's routes and refusals."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from zof_neutral.repl import _room, _room_actions

BROWSER = "To land this room's work, sign in to the web app in your browser and open http://s/c/r1"

MEMBERS: dict[str, Any] = {
    "people": [{"id": "u_me", "name": "Ada"}, {"id": "u_sam", "name": "Sam"}],
    "agents": [
        {
            "key": "codex",
            "name": "Codex",
            "status": "idle",
            "default": True,
            "added_by": "u_me",
            "session_id": "s_codex",
        },
        {
            "key": "claude",
            "name": "Claude Code",
            "status": "idle",
            "added_by": "u_sam",
            "added_by_name": "Sam",
        },
        {
            "key": "pi",
            "name": "Pi",
            "status": "idle",
            "idle": True,
            "added_by": "u_me",
            "session_id": "s_pi",
        },
    ],
    "addable": [
        {"harness": "claude", "name": "Claude Code"},
        {"harness": "goose", "name": "Goose", "blocked": "Not installed on Laptop"},
    ],
    "can_manage": True,
}


def _room_of(**changes: Any) -> _room.Room:
    return _room.room_from_members({**MEMBERS, **changes}, "u_me", "Checkout retry")


class _Server:
    def __init__(self, answers: dict[tuple[str, str], Any]) -> None:
        self.answers, self.calls = answers, []

    async def request(self, method: str, url: str, json: Any, timeout: Any) -> httpx.Response:
        path = url.removeprefix("http://s")
        self.calls.append((method, path, json))
        answer = self.answers.get((method, path), (404, {"error": {"message": "Not found"}}))
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(answer[0], json=answer[1])


def _client(answers: dict[tuple[str, str], Any]) -> Any:
    return SimpleNamespace(_http=_Server(answers), _base_url="http://s")


def _error(message: str, code: str = "forbidden") -> dict[str, Any]:
    return {"error": {"message": message, "code": code}}


PREVIEW = ("POST", "/v1/sessions/r1/land/preview")
LAND = ("POST", "/v1/sessions/r1/land")
CHECKED = {"confirm": None, "agents": [{"name": "Codex", "files": 3, "added": 48, "removed": 12}]}


@pytest.mark.asyncio
async def test_only_owners_and_managers_are_offered_land() -> None:
    client = _client({})
    lines = await _room_actions.land(
        client, "r1", _room_of(can_manage=False), _room_actions.Shown(), ""
    )
    assert lines[0].startswith("Only the room's owner and managers can land")
    assert client._http.calls == []


@pytest.mark.asyncio
async def test_land_with_zof_shows_the_work_then_lands_on_yes() -> None:
    client, shown = (
        _client({PREVIEW: (200, CHECKED), LAND: (202, {"land_id": "l1"})}),
        _room_actions.Shown(),
    )
    lines = await _room_actions.land(client, "r1", _room_of(), shown, "")
    assert (
        "  Codex  3 files  +48 -12" in lines and lines[-1] == "Type /land yes to check, then land."
    )
    assert (await _room_actions.land(client, "r1", _room_of(), shown, "yes"))[0].startswith(
        "Landing."
    )
    assert client._http.calls[-1] == ("POST", "/v1/sessions/r1/land", None)


@pytest.mark.asyncio
async def test_land_without_zof_needs_the_word_unchecked_and_sends_the_shown_preview() -> None:
    preview = {**CHECKED, "confirm": "p1"}
    client, shown = _client({PREVIEW: (200, preview), LAND: (202, {})}), _room_actions.Shown()
    lines = await _room_actions.land(client, "r1", _room_of(), shown, "")
    assert lines[0] == "Land without a check?" and "Not checked by Zof" in " ".join(lines)
    assert "isn't connected" not in " ".join(lines)  # Zof may be, for tests and @Zof.
    said = await _room_actions.land(client, "r1", _room_of(), shown, "yes")
    assert said[0].startswith("That isn't what the preview offered")
    await _room_actions.land(client, "r1", _room_of(), shown, "")
    await _room_actions.land(client, "r1", _room_of(), shown, "unchecked")
    assert client._http.calls[-1] == ("POST", "/v1/sessions/r1/land", {"confirm": "p1"})


@pytest.mark.asyncio
async def test_land_never_takes_the_unchecked_path_when_zof_checks() -> None:
    client, shown = _client({PREVIEW: (200, CHECKED)}), _room_actions.Shown()
    await _room_actions.land(client, "r1", _room_of(), shown, "")
    said = await _room_actions.land(client, "r1", _room_of(), shown, "unchecked")
    assert said[0].startswith("That isn't what the preview offered")
    assert LAND not in [c[:2] for c in client._http.calls]


@pytest.mark.asyncio
async def test_land_needs_a_fresh_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    client, shown = _client({PREVIEW: (200, CHECKED)}), _room_actions.Shown()
    assert (await _room_actions.land(client, "r1", _room_of(), shown, "yes"))[0].startswith(
        "Type /land first"
    )
    await _room_actions.land(client, "r1", _room_of(), shown, "")
    monkeypatch.setattr(_room_actions, "PREVIEW_FRESH_S", -1.0)
    assert (await _room_actions.land(client, "r1", _room_of(), shown, "yes"))[0].startswith(
        "Type /land first"
    )


@pytest.mark.asyncio
async def test_land_shows_the_browser_refusal_and_does_nothing_else() -> None:
    client = _client({PREVIEW: (200, CHECKED), LAND: (403, _error(BROWSER))})
    shown = _room_actions.Shown()
    await _room_actions.land(client, "r1", _room_of(), shown, "")
    lines = await _room_actions.land(client, "r1", _room_of(), shown, "yes")
    assert lines == [f"! {BROWSER}", "  Nothing was landed."]
    assert len(client._http.calls) == 2


@pytest.mark.asyncio
async def test_land_running_or_unreachable_says_so() -> None:
    client = _client({PREVIEW: (200, {"running": True})})
    lines = await _room_actions.land(client, "r1", _room_of(), _room_actions.Shown(), "")
    assert lines == ["A Land is already running. Its result shows in the room."]
    client = _client({PREVIEW: httpx.ConnectError("down")})
    lines = await _room_actions.land(client, "r1", _room_of(), _room_actions.Shown(), "")
    assert lines == ["! The server can't be reached. Nothing was done."]


DRAFT = ("GET", "/v1/sessions/r1/agents/codex/handoff")
START = ("POST", "/v1/sessions/r1/agents/codex/handoff")


@pytest.mark.asyncio
async def test_only_the_adder_may_hand_off_and_not_twice() -> None:
    client = _client({})
    said = await _room_actions.hand_off(client, "r1", _room_of(), _room_actions.Shown(), "claude")
    assert said == ["Only the person who added Claude Code can hand it off."]
    said = await _room_actions.hand_off(client, "r1", _room_of(), _room_actions.Shown(), "pi")
    assert said == ["Pi already handed its work on."]
    assert client._http.calls == []


@pytest.mark.asyncio
async def test_hand_off_shows_the_brief_before_anything_starts() -> None:
    brief = {"brief": "Goal: retry\nLeft: refunds", "chars": 26, "tokens": 7}
    client = _client({DRAFT: (200, brief), START: (201, {"name": "Claude Code"})})
    shown = _room_actions.Shown()
    said = await _room_actions.hand_off(client, "r1", _room_of(), shown, "codex to claude")
    assert said[0].startswith("Type /handoff codex to see the brief first")
    assert client._http.calls == []
    lines = await _room_actions.hand_off(client, "r1", _room_of(), shown, "codex")
    assert "  Goal: retry" in lines and "Brief · 26 characters · about 7 tokens" in lines
    assert "  Goose: Not installed on Laptop" in lines
    done = await _room_actions.hand_off(client, "r1", _room_of(), shown, "codex to claude")
    assert done == ["Claude Code continues Codex's work."]
    assert client._http.calls[-1] == (*START, {"harness": "claude", "brief": brief["brief"]})


@pytest.mark.asyncio
async def test_hand_off_refuses_a_blocked_or_unknown_kind() -> None:
    client = _client({DRAFT: (200, {"brief": "b"})})
    shown = _room_actions.Shown()
    await _room_actions.hand_off(client, "r1", _room_of(), shown, "codex")
    said = await _room_actions.hand_off(client, "r1", _room_of(), shown, "codex to goose")
    assert said == ["! Not installed on Laptop"]
    said = await _room_actions.hand_off(client, "r1", _room_of(), shown, "codex to nope")
    assert said == ["No agent kind called nope here."]
    assert all(c[0] == "GET" for c in client._http.calls)


@pytest.mark.asyncio
async def test_hand_off_shows_the_servers_refusal() -> None:
    refusal = "To hand off an agent's work, sign in to the web app in your browser and open x"
    client = _client({DRAFT: (403, _error(refusal))})
    lines = await _room_actions.hand_off(client, "r1", _room_of(), _room_actions.Shown(), "codex")
    assert lines == [f"! {refusal}", "  Nothing was handed off."]


@pytest.mark.asyncio
async def test_hand_off_with_a_running_command_goes_to_the_web() -> None:
    client = _client(
        {DRAFT: (200, {"brief": "b"}), START: (409, _error("busy", "background_work_running"))}
    )
    shown = _room_actions.Shown()
    await _room_actions.hand_off(client, "r1", _room_of(), shown, "codex")
    lines = await _room_actions.hand_off(client, "r1", _room_of(), shown, "codex to claude")
    assert lines[1] == "  Hand off on the web to choose whether to stop it: http://s/c/r1"


def _request(**changes: Any) -> dict[str, Any]:
    resource = {
        "id": "req_12345678abc",
        "agent": "codex",
        "agent_name": "Codex",
        "adder": "u_me",
        "adder_name": "Ada",
        "from": "u_sam",
        "from_name": "Sam",
        "text": "Also cover refunds",
        "request_digest": "d1",
        **changes,
    }
    return {"type": "resource_event", "event_type": "neutral.room.request", "resource": resource}


def test_a_request_to_your_agent_shows_who_what_and_the_browser() -> None:
    shown = _room_actions.Shown()
    lines = _room_actions.notice(_request(), _room_of(), _client({}), "r1", shown)
    assert lines == [
        "! Sam asks your Codex to act · req_1234",
        "  Also cover refunds",
        "  It runs on your computer and account.",
        "  Approve or decline in your browser: http://s/c/r1",
    ]
    assert "req_12345678abc" in shown.requests


def test_the_asker_and_others_see_it_waits_for_the_owner() -> None:
    sam = _room.room_from_members(MEMBERS, "u_sam", "")
    lines = _room_actions.notice(_request(), sam, _client({}), "r1", _room_actions.Shown())
    assert lines[0] == "Waiting for Ada to approve. Nothing runs until then."
    other = _room.room_from_members(MEMBERS, "u_lee", "")
    lines = _room_actions.notice(_request(), other, _client({}), "r1", _room_actions.Shown())
    assert lines == ["Sam asked Ada's Codex; it waits for Ada's OK."]


def test_request_text_is_inert() -> None:
    lines = _room_actions.notice(
        _request(text="hi\x1b[2J"), _room_of(), _client({}), "r1", _room_actions.Shown()
    )
    assert "\x1b" not in "".join(lines or [])


def test_decisions_and_land_results_print_and_other_items_do_not() -> None:
    decided = {
        "type": "resource_event",
        "event_type": "neutral.room.request_decided",
        "resource": {"status": "approved", "by_name": "Ada"},
    }
    assert _room_actions.notice(decided, _room_of(), _client({}), "r1", _room_actions.Shown()) == [
        "Approved by Ada"
    ]
    ended = {
        "type": "resource_event",
        "event_type": "neutral.room.land_ended",
        "resource": {"outcome": "landed", "sentence": "Landed 3 files.", "checked": False},
    }
    lines = _room_actions.notice(ended, _room_of(), _client({}), "r1", _room_actions.Shown())
    assert (
        lines is not None
        and lines[0].endswith("Landed 3 files.")
        and lines[1] == "  Not checked by Zof."
    )
    assert (
        _room_actions.notice(
            {"type": "message"}, _room_of(), _client({}), "r1", _room_actions.Shown()
        )
        is None
    )


WAITING = {
    "requests": [
        {
            "id": "req_12345678abc",
            "agent": "codex",
            "agent_name": "Codex",
            "from_name": "Sam",
            "created_at": "2026-01-01T00:00:00Z",
            "expires_at": "2026-01-02T00:00:00Z",
        }
    ],
    "decide_in_browser": True,
}
IN_BROWSER = "  Only a browser signed in to Neutral can approve or decline: http://s/c/r1"


def _asked() -> _room.Room:
    return _room_of().with_requests(_room.waiting_requests(WAITING))


@pytest.mark.asyncio
async def test_approve_and_decline_point_to_the_browser_without_a_failing_call() -> None:
    client = _client({})
    said = await _room_actions.decide(client, "r1", _room_of(), _room_actions.Shown(), "")
    assert said == ["Type /waiting to see what waits for you."]
    said = await _room_actions.decide(client, "r1", _asked(), _room_actions.Shown(), "zz")
    assert said == ["No request zz waits for you. Type /waiting to see what does."]
    said = await _room_actions.decide(client, "r1", _asked(), _room_actions.Shown(), "req_1234")
    assert said == ["! Sam's request to your Codex · req_1234", IN_BROWSER]
    # The server takes a decision only from a signed-in browser, so none is sent from here.
    assert client._http.calls == []


def test_waiting_points_to_each_agents_own_page() -> None:
    room = _room_of().with_waiting({"codex"})
    assert _room_actions.waiting(_client({}), room, "r1") == [
        "! Codex is waiting for approval: http://s/c/s_codex"
    ]
    assert _room_actions.waiting(_client({}), _room_of(), "r1") == ["Nothing is waiting for you."]


def test_waiting_lists_teammates_requests_with_their_ids_and_the_browser() -> None:
    assert _room_actions.waiting(_client({}), _asked(), "r1") == [
        "! Sam asks your Codex to act · req_1234",
        IN_BROWSER,
    ]


def test_a_request_that_arrives_is_announced_once() -> None:
    shown = _room_actions.Shown()
    assert _room_actions.arrived(_room_of(), _client({}), "r1", shown) == []
    lines = _room_actions.arrived(_asked(), _client({}), "r1", shown)
    assert lines == [
        "! Sam asks your Codex to act · req_1234",
        "  It runs on your computer and account. Type /waiting to see what waits for you.",
        IN_BROWSER,
    ]
    assert _room_actions.arrived(_asked(), _client({}), "r1", shown) == []
    # One the stream already printed isn't printed again.
    streamed = _room_actions.Shown()
    _room_actions.notice(_request(), _room_of(), _client({}), "r1", streamed)
    assert _room_actions.arrived(_asked(), _client({}), "r1", streamed) == []


def test_the_chat_screen_prints_a_streamed_request_in_the_room() -> None:
    import io

    from rich.console import Console
    from zof_neutral_ui_sdk.terminal import RichBlockFormatter

    from zof_neutral.repl._repl import _render_room_notice, _server_event_to_sdk_event
    from zof_neutral.server.schemas import OutputItemDoneEvent

    event = OutputItemDoneEvent(type="response.output_item.done", item=_request())
    item = _server_event_to_sdk_event(event).item  # type: ignore[union-attr]
    printed: list[Any] = []
    host = SimpleNamespace(output=printed.append)
    session = SimpleNamespace(session_id="r1", _room_shown=_room_actions.Shown())
    fmt = RichBlockFormatter(theme="dark")
    assert _render_room_notice(item, _room_of(), session, _client({}), host, fmt)  # type: ignore[arg-type]
    buf = io.StringIO()
    for part in printed:
        Console(file=buf, width=80, color_system=None).print(part)
    assert "! Sam asks your Codex to act · req_1234\n  Also cover refunds" in buf.getvalue()
    assert not _render_room_notice(item, None, session, _client({}), host, fmt)  # type: ignore[arg-type]


def test_the_chat_screen_announces_a_request_a_refresh_found() -> None:
    from zof_neutral_ui_sdk.terminal import RichBlockFormatter

    from zof_neutral.repl._repl import _announce_room_requests

    printed: list[Any] = []
    host = SimpleNamespace(output=printed.append)
    session = SimpleNamespace(session_id="r1", _room_shown=_room_actions.Shown())
    fmt = RichBlockFormatter(theme="dark")
    _announce_room_requests(_asked(), session, _client({}), host, fmt)  # type: ignore[arg-type]
    assert "Sam asks your Codex to act" in "".join(str(part) for part in printed)
    printed.clear()
    _announce_room_requests(_asked(), session, _client({}), host, fmt)  # type: ignore[arg-type]
    assert printed == []
