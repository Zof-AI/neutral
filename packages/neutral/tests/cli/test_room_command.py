"""``zof-neutral room``: listing the rooms you can open and opening one."""

from __future__ import annotations

from typing import Any

import pytest
from click.testing import CliRunner

from zof_neutral import room_cli

ME = "u_me"


def _item(ident: str, title: str, *, labels: dict[str, str] | None = None, **extra: Any) -> dict:
    return {"id": ident, "title": title, "labels": labels or {}, "owner": ME, **extra}


SESSIONS = [
    _item("conv_plain", "Just me", updated_at=50),
    _item("conv_room", "Checkout retry", labels={"neutral.agent.codex": "{}"}, updated_at=40),
    _item("conv_shared", "Search speed", owner="u_sam", updated_at=60),
    _item("conv_mine_shared", "Docs", shared_with_others=True, updated_at=10),
    _item("conv_member", "Codex in Checkout retry", labels={"neutral.room": "conv_room"}),
    _item("conv_sub", "A sub-agent", labels={"neutral.room.sub_agent": "conv_room"}),
]


def test_rooms_are_chats_with_agents_or_people_never_agents_own_sessions() -> None:
    rows = room_cli.rooms_from_sessions(SESSIONS, ME)
    assert [r.id for r in rows] == ["conv_shared", "conv_room", "conv_mine_shared"]
    room = rows[1]
    assert (room.agents, room.yours) == (2, True)
    assert rows[0].yours is False


def test_damaged_items_are_skipped() -> None:
    assert room_cli.rooms_from_sessions([None, {"title": "no id"}, "x"], ME) == []


def test_a_room_is_chosen_by_id_prefix_or_name() -> None:
    rows = room_cli.rooms_from_sessions(SESSIONS, ME)
    assert room_cli.choose_room(rows, "conv_room").id == "conv_room"  # type: ignore[union-attr]
    assert room_cli.choose_room(rows, "checkout RETRY").id == "conv_room"  # type: ignore[union-attr]
    assert room_cli.choose_room(rows, "conv_sha").id == "conv_shared"  # type: ignore[union-attr]


def test_a_short_prefix_or_unknown_name_opens_nothing() -> None:
    rows = room_cli.rooms_from_sessions(SESSIONS, ME)
    assert "No room called 'conv'" in room_cli.choose_room(rows, "conv")  # type: ignore[operator]


def test_two_rooms_with_one_name_ask_for_the_id() -> None:
    rows = room_cli.rooms_from_sessions(
        [
            _item("conv_a", "Same", shared_with_others=True),
            _item("conv_b", "Same", shared_with_others=True),
        ],
        ME,
    )
    said = room_cli.choose_room(rows, "same")
    assert isinstance(said, str) and "conv_a, conv_b" in said


def test_lines_name_the_room_its_agents_whose_and_its_id() -> None:
    rows = room_cli.rooms_from_sessions(SESSIONS, ME)
    lines = room_cli.room_lines(rows, now=60 + 2 * 3600)
    assert lines[0].split() == [
        "Search",
        "speed",
        "1",
        "agent",
        "shared",
        "with",
        "you",
        "2h",
        "conv_shared",
    ]
    assert "2 agents" in lines[1]


def test_hostile_titles_print_as_text() -> None:
    rows = room_cli.rooms_from_sessions([_item("c", "Evil\x1b[31m", shared_with_others=True)], ME)
    assert "\x1b" not in room_cli.room_lines(rows, 0)[0]


def test_no_rooms_says_how_to_make_one() -> None:
    assert room_cli.room_lines([], 0) == [
        "No rooms yet. Add an agent to a chat, or share one, to make a room."
    ]


def test_an_agents_own_session_points_to_its_room() -> None:
    said = room_cli.own_session_refusal({"neutral.room": "conv_room"})
    assert said is not None and said.endswith("zof-neutral room conv_room")
    assert room_cli.own_session_refusal({}) is None


class _Result:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self.body = status, body


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from zof_neutral import chat, cli

    answers: dict[str, Any] = {
        "/v1/me": _Result(200, {"user_id": ME, "is_admin": False}),
        "/v1/sessions": _Result(200, {"data": SESSIONS}),
        "/v1/sessions/conv_room": _Result(200, SESSIONS[1]),
        "/v1/sessions/conv_member": _Result(200, SESSIONS[4]),
        "/v1/sessions/conv_plain": _Result(200, SESSIONS[0]),
    }
    opened: list[dict[str, Any]] = []
    requests: list[tuple[str, Any]] = []

    def answer(base_url: str, method: str, path: str, params: Any = None) -> _Result:
        requests.append((path, params))
        return answers.get(path, _Result(404, {}))

    monkeypatch.setattr(cli, "_resolve_attach_server", lambda s, c: "http://s")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_host_http_json", answer)
    monkeypatch.setattr(chat, "run_attach", lambda **kw: opened.append(kw))
    return {"answers": answers, "opened": opened, "requests": requests}


def test_room_lists_rooms_and_json_has_a_schema(server: dict[str, Any]) -> None:
    out = CliRunner().invoke(room_cli.room, []).output
    assert "Checkout retry" in out and "conv_member" not in out
    out = CliRunner().invoke(room_cli.room, ["--json"]).output
    assert '"schema": 1' in out and '"conv_room"' in out


def test_room_list_asks_for_every_chat_the_caller_can_access(server: dict[str, Any]) -> None:
    """Explicit ``all`` keeps shared rooms listed if the server default changes; the server
    still limits ``all`` to chats the caller may read."""
    CliRunner().invoke(room_cli.room, [])
    listed = [params for path, params in server["requests"] if path == "/v1/sessions"]
    expected = {"limit": room_cli._LIST_LIMIT, "sort_by": "updated_at", "visibility": "all"}
    assert listed == [expected]


def test_room_opens_by_name_through_the_room_view(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_cli.room, ["Checkout retry"])
    assert result.exit_code == 0, result.output
    assert server["opened"][0]["conversation_id"] == "conv_room"
    # The exit hint is the command people type, never the internal group name.
    assert server["opened"][0]["resume_parts"][:3] == ["zof-neutral", "room", "conv_room"]
    # A native harness's room opens here too, never its terminal: the server routes the turns.
    assert server["opened"][0]["room_view"] is True


def test_room_opens_a_plain_session_as_before_not_as_a_room(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_cli.room, ["conv_plain"])
    assert result.exit_code == 0, result.output
    # Not a room: attach keeps its native redirect for a harness's own terminal.
    assert server["opened"][0]["conversation_id"] == "conv_plain"
    assert server["opened"][0]["room_view"] is False


def test_room_refuses_to_open_an_agents_own_session(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_cli.room, ["conv_member"])
    assert result.exit_code == 1
    assert "type in the room instead" in result.output
    assert server["opened"] == []


def test_room_unknown_name_opens_nothing(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_cli.room, ["Nope"])
    assert result.exit_code == 1 and "No room called 'Nope'" in result.output
    assert server["opened"] == []


def test_signed_out_and_unreachable_say_what_to_do(server: dict[str, Any]) -> None:
    server["answers"]["/v1/me"] = _Result(401, {})
    signed_out = CliRunner().invoke(room_cli.room, [])
    assert signed_out.exit_code == 4 and "zof-neutral login" in signed_out.output
    server["answers"]["/v1/me"] = _Result(0, "ConnectError")
    unreachable = CliRunner().invoke(room_cli.room, [])
    assert unreachable.exit_code == 6 and "Couldn't reach" in unreachable.output


def test_your_own_rooms_list_as_yours_and_only_others_as_shared(server: dict[str, Any]) -> None:
    """``GET /v1/me`` names you in ``user_id``; reading another field made every room shared."""
    lines = CliRunner().invoke(room_cli.room, []).output.splitlines()
    whose = {line.split()[0]: "shared with you" in line for line in lines if line.strip()}
    assert whose == {"Search": True, "Checkout": False, "Docs": False}


def test_its_refusals_carry_no_stale_host_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    import click

    from zof_neutral import cli
    from zof_neutral.cli_diagnostics import suppresses_recovery_hint

    # The hint tells people (and coding agents) to stop hosts, which can't fix these.
    monkeypatch.setattr(cli, "_resolve_attach_server", lambda s, c: None)
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    with pytest.raises(click.ClickException) as no_server:
        room_cli.room.main([], standalone_mode=False)

    assert suppresses_recovery_hint(no_server.value)
