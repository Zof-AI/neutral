"""``zof-neutral waiting``: what in your rooms and chats waits for you."""

from __future__ import annotations

import json
from typing import Any

import pytest
from click.testing import CliRunner

from zof_neutral import room_waiting_cli
from zof_neutral.room_waiting_cli import waiting_from

ME = "u_me"
ROOM = {
    "id": "conv_room",
    "title": "Checkout retry",
    "labels": {"neutral.agent.codex": "{}"},
    "owner": ME,
    "updated_at": 40,
}
MEMBER = {
    "id": "conv_member",
    "title": "Codex 2",
    "labels": {"neutral.room": "conv_room"},
    "owner": ME,
    "pending_elicitations_count": 2,
}
PLAIN = {"id": "conv_plain", "title": "Just me", "labels": {}, "owner": ME}
ASKED = {
    "id": "req_1",
    "agent": "codex-2",
    "agent_name": "Codex 2",
    "from_name": "Sam",
    "created_at": "2026-12-21T10:00:00Z",
    "expires_at": "2026-12-22T10:00:00Z",
}


def test_an_agents_prompt_is_shown_under_its_room() -> None:
    rows = waiting_from([ROOM, MEMBER, PLAIN], {}, ME)

    assert [(r.kind, r.session_id, r.room, r.agent, r.count) for r in rows] == [
        ("approval", "conv_member", "Checkout retry", "Codex 2", 2)
    ]


def test_a_prompt_in_someone_elses_session_is_not_yours_to_answer() -> None:
    # visibility=all also lists sessions shared with you; their prompts wait for their owner.
    theirs = {**MEMBER, "owner": "u_sam"}
    shared = {**PLAIN, "owner": "u_sam", "pending_elicitations_count": 1}

    assert waiting_from([ROOM, theirs, shared], {}, ME) == []
    assert [
        r.session_id
        for r in waiting_from([{**PLAIN, "owner": None, "pending_elicitations_count": 1}], {}, ME)
    ] == ["conv_plain"]


def test_a_plain_chats_prompt_is_its_own() -> None:
    rows = waiting_from([{**PLAIN, "pending_elicitations_count": 1}], {}, ME)

    assert [(r.kind, r.session_id, r.room, r.count) for r in rows] == [
        ("approval", "conv_plain", "Just me", 1)
    ]


def test_a_teammates_request_names_who_asked_and_which_agent() -> None:
    rows = waiting_from([ROOM], {"conv_room": {"requests": [ASKED, {"id": 7}]}}, ME)

    assert [(r.kind, r.session_id, r.room, r.agent, r.asker) for r in rows] == [
        ("request", "conv_room", "Checkout retry", "Codex 2", "Sam")
    ]


def test_damaged_items_and_zero_counts_are_skipped() -> None:
    items: list[Any] = [None, {"title": "no id"}, {**PLAIN, "pending_elicitations_count": 0}]
    items.append({**PLAIN, "id": "conv_bad", "pending_elicitations_count": "3"})

    assert waiting_from(items, {}, ME) == []


class _Result:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self.body = status, body


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    from zof_neutral import cli

    answers: dict[str, _Result] = {
        "/v1/me": _Result(200, {"user_id": ME}),
        "/v1/sessions": _Result(200, {"data": [ROOM, MEMBER, PLAIN]}),
        "/v1/sessions/conv_room/requests": _Result(200, {"requests": [ASKED]}),
    }
    asked: list[str] = []

    def answer(base_url: str, method: str, path: str, **_: Any) -> _Result:
        asked.append(path)
        return answers.get(path, _Result(404, {}))

    monkeypatch.setattr(cli, "_resolve_attach_server", lambda s, c: "http://s")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_host_http_json", answer)
    return {"answers": answers, "asked": asked}


def test_json_lists_each_wait_with_its_link(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_waiting_cli.waiting, ["--json"])

    assert result.exit_code == 0, result.output
    body = json.loads(result.output)
    assert body["schema"] == 1 and body["total"] == 3
    assert [(w["kind"], w["count"], w["link"]) for w in body["waiting"]] == [
        # A prompt is answered on the agent's own page; a request in the room.
        ("approval", 2, "http://s/c/conv_member"),
        ("request", 1, "http://s/c/conv_room"),
    ]
    # Only rooms are asked for requests, never a plain chat or an agent's own session.
    assert [p for p in server["asked"] if p.endswith("/requests")] == [
        "/v1/sessions/conv_room/requests"
    ]


def test_text_says_what_waits_and_where(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_waiting_cli.waiting, [])

    assert result.exit_code == 0, result.output
    assert "Checkout retry: Codex 2 waits for your OK (2)" in result.output
    assert "Checkout retry: Sam asked Codex 2 something; decide in your browser" in result.output
    assert "http://s/c/conv_member" in result.output and "http://s/c/conv_room" in result.output


def test_nothing_waiting_says_so(server: dict[str, Any]) -> None:
    server["answers"]["/v1/sessions"] = _Result(200, {"data": [PLAIN]})

    text = CliRunner().invoke(room_waiting_cli.waiting, [])
    as_json = CliRunner().invoke(room_waiting_cli.waiting, ["--json"])

    assert text.exit_code == 0 and "Nothing is waiting for you." in text.output
    assert json.loads(as_json.output) == {"schema": 1, "total": 0, "waiting": []}


def test_a_room_whose_requests_cant_be_read_still_lists_the_rest(
    server: dict[str, Any],
) -> None:
    server["answers"]["/v1/sessions/conv_room/requests"] = _Result(403, {})

    result = CliRunner().invoke(room_waiting_cli.waiting, ["--json"])

    assert result.exit_code == 0, result.output
    assert [w["kind"] for w in json.loads(result.output)["waiting"]] == ["approval"]


def test_signed_out_says_how_to_sign_in(server: dict[str, Any]) -> None:
    server["answers"]["/v1/sessions"] = _Result(401, {})
    server["answers"]["/v1/me"] = _Result(401, {})

    result = CliRunner().invoke(room_waiting_cli.waiting, [])

    # The documented sign-in exit code, as bring uses.
    assert result.exit_code == 4 and "zof-neutral login" in result.output


def test_no_server_says_how_to_start_one(monkeypatch: pytest.MonkeyPatch) -> None:
    from zof_neutral import cli

    monkeypatch.setattr(cli, "_resolve_attach_server", lambda s, c: None)
    monkeypatch.setattr(cli, "_load_effective_config", dict)

    result = CliRunner().invoke(room_waiting_cli.waiting, [])

    assert result.exit_code != 0 and "zof-neutral start" in result.output


def test_its_refusals_carry_no_stale_host_hint(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import click

    from zof_neutral import cli
    from zof_neutral.cli_diagnostics import suppresses_recovery_hint

    server["answers"]["/v1/me"] = _Result(401, {})
    with pytest.raises(click.ClickException) as signed_out:
        room_waiting_cli.waiting.main([], standalone_mode=False)
    monkeypatch.setattr(cli, "_resolve_attach_server", lambda s, c: None)
    with pytest.raises(click.ClickException) as no_server:
        room_waiting_cli.waiting.main([], standalone_mode=False)

    assert suppresses_recovery_hint(signed_out.value)
    assert suppresses_recovery_hint(no_server.value)
