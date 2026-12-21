"""``zof-neutral room ROOM --bring``: bring this folder's Claude Code or Codex work into a room."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from zof_neutral import room_bring_cli, room_cli
from zof_neutral.room_bring_cli import LocalPick, sessions_here

HOST = "host_mine"
BRIEF = "Brought-in work\nCarry on with the retry change."
DRAFT = {
    "brief": BRIEF,
    "chars": len(BRIEF),
    "tokens": 12,
    "workspace": "/work/shop",
    "same_repo": True,
    "brief_only_reason": None,
    "withheld": [".env", "deploy/server.pem"],
    "tree": "f" * 40,
}
ROOM = {"id": "conv_room", "title": "Checkout retry", "labels": {"neutral.agent.codex": "{}"}}


def test_the_sessions_of_this_folder_are_found_newest_first(tmp_path: Path) -> None:
    here = tmp_path / "shop"
    (here / "api").mkdir(parents=True)
    picks = [
        LocalPick("codex", "c-1", str(tmp_path / "other")),
        LocalPick("claude", "a-1", None),
        LocalPick("claude", "a-2", str(here)),
        LocalPick("codex", "c-2", str(here)),
    ]

    assert sessions_here(picks, here / "api") == picks[2:]
    assert sessions_here(picks, here) == picks[2:]
    assert sessions_here(picks[:2], here) == []


class _Result:
    def __init__(self, status: int, body: Any) -> None:
        self.status_code, self.body = status, body


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, Any]:
    from zof_neutral import cli

    answers: dict[str, Any] = {
        "/v1/me": _Result(200, {"user_id": "u_me"}),
        "/v1/info": _Result(200, {"accounts_enabled": False, "login_url": None}),
        "/v1/sessions": _Result(200, {"data": [{**ROOM, "owner": "u_me"}]}),
        "/v1/sessions/conv_room": _Result(200, ROOM),
        "/v1/sessions/conv_room/bring-in/preview": _Result(200, DRAFT),
        "/v1/sessions/conv_room/bring-in": _Result(201, {"key": "codex-2", "name": "Codex 2"}),
    }
    sent: list[tuple[str, str, Any]] = []

    def answer(
        base_url: str, method: str, path: str, params: Any = None, json_body: Any = None, **_: Any
    ) -> _Result:
        sent.append((method, path, json_body))
        found = answers.get(path, _Result(404, {}))
        return found() if callable(found) else found

    monkeypatch.setattr(cli, "_resolve_attach_server", lambda s, c: "http://s")
    monkeypatch.setattr(cli, "_load_effective_config", dict)
    monkeypatch.setattr(cli, "_host_http_json", answer)
    monkeypatch.setattr(cli, "_load_existing_host_id", lambda: HOST)
    monkeypatch.setattr(
        room_bring_cli,
        "_recent_picks",
        lambda sources: [LocalPick("codex", "c-1", str(tmp_path))],
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(room_bring_cli, "_at_terminal", lambda: True)
    opened: list[str] = []
    monkeypatch.setattr(room_bring_cli, "_open_in_browser", opened.append)
    return {"answers": answers, "sent": sent, "opened": opened}


def _posts(server: dict[str, Any]) -> list[tuple[str, Any]]:
    return [(path, body) for method, path, body in server["sent"] if method == "POST"]


def test_bring_shows_the_brief_and_starts_only_after_yes(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"], input="y\n")

    assert result.exit_code == 0, result.output
    assert BRIEF in result.output and "about 12 tokens" in result.output
    assert "Not brought in (looks like secrets): .env, deploy/server.pem" in result.output
    pick = {"host_id": HOST, "source": "codex", "session_id": "c-1"}
    assert _posts(server) == [
        ("/v1/sessions/conv_room/bring-in/preview", pick),
        (
            "/v1/sessions/conv_room/bring-in",
            {
                **pick,
                "harness": "codex-native",
                "brief": BRIEF,
                "tree": "f" * 40,
                "brief_only": False,
            },
        ),
    ]
    assert "Codex 2 joined Checkout retry" in result.output
    assert "Your folder and your session are unchanged." in result.output


def test_bring_starts_nothing_without_yes(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"], input="n\n")

    assert result.exit_code == 1
    assert [path for path, _ in _posts(server)] == ["/v1/sessions/conv_room/bring-in/preview"]


def test_without_a_terminal_the_browser_reviews_on_any_server(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # `!zof-neutral ... --bring` inside a coding agent has no terminal to say yes in.
    monkeypatch.setattr(room_bring_cli, "_at_terminal", lambda: False)

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"], input="y\n")

    assert result.exit_code == 0, result.output
    # Never started from here: piped input can't say yes for the person.
    assert _posts(server) == []
    link = f"http://s/c/conv_room?bring=codex&session=c-1&host={HOST}"
    assert server["opened"] == [link] and link in result.output
    assert "No terminal here to say yes in" in result.output


def test_a_room_agents_own_session_is_never_the_default(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The room runs on this folder, so its agent's session is the newest one here.
    monkeypatch.setattr(
        room_bring_cli,
        "_recent_picks",
        lambda sources: [
            LocalPick("claude", "a-room", str(tmp_path), "Say hello"),
            LocalPick("claude", "a-mine", str(tmp_path), "Add retry to checkout"),
            LocalPick("codex", "c-old", str(tmp_path)),
        ],
    )
    agent = {"id": "conv_agent", "labels": {}, "external_session_id": "a-room"}
    imported = {
        "id": "conv_imp",
        "labels": {"zof_neutral.import.source": "codex"},
        "external_session_id": "c-old",
    }
    server["answers"]["/v1/sessions"] = _Result(
        200, {"data": [{**ROOM, "owner": "u_me"}, agent, imported]}
    )

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"], input="n\n")

    assert _posts(server)[0][1]["session_id"] == "a-mine"
    assert "Bringing your Claude Code session a-mine." in result.output
    # The other choices are the person's own, ready to run; the room agent's isn't offered.
    assert "--from codex --session c-old" in result.output
    assert "a-room" not in result.output


def test_only_room_agent_sessions_here_lists_them_instead_of_guessing(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        room_bring_cli,
        "_recent_picks",
        lambda sources: [LocalPick("claude", "a-room", str(tmp_path), "Say hello")],
    )
    server["answers"]["/v1/sessions"] = _Result(
        200, {"data": [{**ROOM, "owner": "u_me", "external_session_id": "a-room"}]}
    )

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"])

    assert result.exit_code == 1 and "started by Neutral" in result.output
    assert "--from claude --session a-room  Say hello" in result.output
    assert _posts(server) == []


def test_unsure_which_sessions_are_neutrals_lists_choices() -> None:
    here = [LocalPick("claude", "a-2", "/w", "Newest"), LocalPick("codex", "c-1", "/w")]

    listed = room_bring_cli.choose_pick(here, None)
    assert isinstance(listed, str) and "couldn't check" in listed
    assert "--from claude --session a-2  Newest" in listed and "--session c-1" in listed
    # A single session here is clear even then.
    assert room_bring_cli.choose_pick(here[:1], None) == here[0]
    assert room_bring_cli.choose_pick(here, {"a-2"}) == here[1]


def test_another_repository_needs_brief_only(server: dict[str, Any]) -> None:
    reason = "This session's folder isn't in the room's repository. Send the brief alone instead?"
    server["answers"]["/v1/sessions/conv_room/bring-in/preview"] = _Result(
        200, {**DRAFT, "same_repo": False, "brief_only_reason": reason}
    )

    refused = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"], input="y\n")
    assert refused.exit_code == 5 and "--brief-only" in refused.output
    assert len(_posts(server)) == 1

    sent = CliRunner().invoke(
        room_cli.room, ["Checkout retry", "--bring", "--brief-only"], input="y\n"
    )
    assert sent.exit_code == 0, sent.output
    assert _posts(server)[-2][1]["brief_only"] is True  # the brief lists no files
    assert _posts(server)[-1][1]["brief_only"] is True


def test_brief_only_on_an_older_server_still_previews(server: dict[str, Any]) -> None:
    def older(path: str) -> Any:
        sent = server["sent"][-1][2]
        return _Result(422, {"detail": "extra"}) if "brief_only" in sent else _Result(200, DRAFT)

    server["answers"]["/v1/sessions/conv_room/bring-in/preview"] = lambda: older("")

    result = CliRunner().invoke(
        room_cli.room, ["Checkout retry", "--bring", "--brief-only"], input="y\n"
    )

    assert result.exit_code == 0, result.output
    previews = [body for path, body in _posts(server) if path.endswith("/preview")]
    assert [("brief_only" in body) for body in previews] == [True, False]


def test_no_session_for_this_folder_says_so(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(room_bring_cli, "_recent_picks", lambda sources: [])

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"])

    assert result.exit_code == 1 and "No Claude Code or Codex session" in result.output
    assert _posts(server) == []


def test_a_named_session_is_brought_as_given(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(
        room_cli.room,
        ["Checkout retry", "--bring", "--from", "claude", "--session", "a-9"],
        input="y\n",
    )

    assert result.exit_code == 0, result.output
    start = _posts(server)[-1][1]
    assert (start["source"], start["session_id"], start["harness"]) == (
        "claude",
        "a-9",
        "claude-native",
    )


def test_the_servers_refusal_is_shown_with_its_exit_code(server: dict[str, Any]) -> None:
    said = "To bring work into this room, sign in to the web app."
    server["answers"]["/v1/sessions/conv_room/bring-in"] = _Result(
        403, {"error": {"code": "forbidden", "message": said}}
    )

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"], input="y\n")

    assert result.exit_code == 5 and said in result.output


def test_a_computer_not_set_up_for_neutral_says_how(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral import cli

    monkeypatch.setattr(cli, "_load_existing_host_id", lambda: None)

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"])

    assert result.exit_code == 6 and "zof-neutral start" in result.output
    assert _posts(server) == []


def test_bring_options_need_bring(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--brief-only"])

    assert result.exit_code == 2 and "--bring" in result.output


def test_with_accounts_the_signed_in_browser_reviews_and_starts(server: dict[str, Any]) -> None:
    server["answers"]["/v1/info"] = _Result(200, {"accounts_enabled": True, "login_url": None})

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"])

    assert result.exit_code == 0, result.output
    # Only a signed-in browser may decide, so the terminal sends nothing and opens the room.
    assert _posts(server) == []
    link = f"http://s/c/conv_room?bring=codex&session=c-1&host={HOST}"
    assert server["opened"] == [link]
    assert link in result.output
    assert "press Start in your browser" in result.output


def test_with_sign_in_brief_only_is_carried_to_the_browser(server: dict[str, Any]) -> None:
    server["answers"]["/v1/info"] = _Result(
        200, {"accounts_enabled": False, "login_url": "https://idp.example.com/login"}
    )

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring", "--brief-only"])

    assert result.exit_code == 0, result.output
    assert server["opened"] == [
        f"http://s/c/conv_room?bring=codex&session=c-1&host={HOST}&brief_only=1"
    ]


def test_a_folder_that_changed_shows_the_new_listing_and_asks_again(
    server: dict[str, Any],
) -> None:
    changed = "The folder changed since you reviewed it. Review it again, then press Start."
    starts = iter(
        [
            _Result(409, {"error": {"code": "folder_changed", "message": changed}}),
            _Result(201, {"key": "codex-2", "name": "Codex 2"}),
        ]
    )
    drafts = iter(
        [
            _Result(200, DRAFT),
            _Result(200, {**DRAFT, "withheld": [".env.local"], "tree": "e" * 40}),
        ]
    )

    server["answers"]["/v1/sessions/conv_room/bring-in"] = lambda: next(starts)
    server["answers"]["/v1/sessions/conv_room/bring-in/preview"] = lambda: next(drafts)

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring"], input="y\ny\n")

    assert result.exit_code == 0, result.output
    assert changed in result.output
    assert "Not brought in (looks like secrets): .env.local" in result.output
    starts_sent = [body for path, body in _posts(server) if path.endswith("/bring-in")]
    assert [body["tree"] for body in starts_sent] == ["f" * 40, "e" * 40]


def test_a_refusal_carries_no_stale_host_hint() -> None:
    from zof_neutral.cli_diagnostics import suppresses_recovery_hint

    assert suppresses_recovery_hint(room_bring_cli._stop("Refused.", room_bring_cli.REFUSED))


def test_browser_review_works_without_a_terminal_or_sign_in(
    server: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A coding agent's shell has no terminal, so the person says yes in the room instead.
    monkeypatch.setattr(room_bring_cli, "_at_terminal", lambda: False)

    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--bring", "--browser"])

    assert result.exit_code == 0, result.output
    assert _posts(server) == []
    link = f"http://s/c/conv_room?bring=codex&session=c-1&host={HOST}"
    assert server["opened"] == [link]
    assert link in result.output and "press Start in your browser" in result.output


def test_browser_needs_bring(server: dict[str, Any]) -> None:
    result = CliRunner().invoke(room_cli.room, ["Checkout retry", "--browser"])

    assert result.exit_code == 2 and "--bring" in result.output
