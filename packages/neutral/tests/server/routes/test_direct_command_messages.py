"""Direct command messages need the session owner's access."""

from __future__ import annotations

import httpx
import pytest

from tests.server.integration.test_mcp_proxy import (
    _shared_advisory_room,
    accounts_app,  # noqa: F401
)
from tests.server.routes.test_codex_native_shell_permissions import (
    _EVENT_PATH,
    _SOURCE_IDS,
    _message,
    codex_client,  # noqa: F401 — shared session with one user per access level
    runner_globals_reset,  # noqa: F401
)
from zof_neutral.harness_plugins import NativeCodingAgent
from zof_neutral.harnesses.codex_native.shell_input import CODEX_SHELL_AUTHORIZED_HEADER
from zof_neutral.native.direct_commands import is_direct_command
from zof_neutral.native.native_coding_agents import NATIVE_CODING_AGENTS
from zof_neutral.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER

_TYPED = [agent for agent in NATIVE_CODING_AGENTS if agent.message_input == "typed"]


def _text(text: str) -> list[dict[str, str]]:
    return [{"type": "input_text", "text": text}]


async def _send(client, conv, agent, caller, content, *, batch=False):
    conv.harness_override = agent.harness
    conv.labels["zof_neutral.wrapper"] = agent.wrapper_label
    event = _message(content)
    return await client.post(
        _EVENT_PATH,
        json=[event] if batch else event,
        headers={"X-Forwarded-Email": f"{caller}@example.com"},
    )


def _sent(runner) -> list[object]:
    return [body["content"] for path, body in runner.post_json_calls if path == _EVENT_PATH]


@pytest.mark.parametrize("agent", _TYPED, ids=lambda agent: agent.key)
@pytest.mark.parametrize(
    ("caller", "expected"), [("editor", 403), ("manager", 403), ("owner", 202), ("admin", 202)]
)
async def test_direct_command_message_needs_owner_access(
    codex_client,  # noqa: F811
    agent,
    caller,
    expected,
) -> None:
    client, runner, conv = codex_client
    response = await _send(client, conv, agent, caller, _text("!echo hi"))
    assert response.status_code == expected, response.text
    assert _sent(runner) == ([_text("!echo hi")] if expected == 202 else [])
    # Only Codex takes the runner-side grant.
    assert all(CODEX_SHELL_AUTHORIZED_HEADER not in sent for _, sent in runner.post_headers)
    if expected == 403:
        assert "start it with a word" in response.json()["error"]["message"]


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("live_status", ["idle", "running"])
async def test_direct_command_check_covers_live_turns_and_batches(
    codex_client,  # noqa: F811
    live_status,
    batch,
) -> None:
    client, runner, conv = codex_client
    conv.live_status = live_status
    response = await _send(client, conv, _TYPED[0], "editor", _text("!echo hi"), batch=batch)
    assert response.status_code == 403, response.text
    assert _sent(runner) == []


@pytest.mark.parametrize("agent", NATIVE_CODING_AGENTS, ids=lambda agent: agent.key)
@pytest.mark.parametrize("text", ["Looks good! Ship it", "Notes:\n!echo hi", '"!echo hi" fails'])
async def test_ordinary_messages_keep_edit_access(codex_client, agent, text) -> None:  # noqa: F811
    client, runner, conv = codex_client
    response = await _send(client, conv, agent, "editor", _text(text))
    assert response.status_code == 202, response.text
    assert _sent(runner) == [_text(text)]


async def test_a_message_from_another_session_stays_model_input(codex_client) -> None:  # noqa: F811
    client, runner, conv = codex_client
    conv.harness_override = "claude-native"
    conv.labels["zof_neutral.wrapper"] = "claude-code-native-ui"
    response = await client.post(
        _EVENT_PATH,
        json={"type": "session_message", "data": {"message": "!echo hi"}},
        headers={
            "X-Forwarded-Email": "editor@example.com",
            ORCHESTRATION_SOURCE_HEADER: _SOURCE_IDS["editor"],
            RUNNER_TUNNEL_TOKEN_HEADER: "shell-test-editor",
        },
    )
    assert response.status_code == 202, response.text
    (content,) = _sent(runner)
    assert content[0]["text"].startswith("[Message from session ")


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (_text("!ls"), True),
        (_text(" \t\r\n!ls"), True),
        (_text("\u200b\ufeff\u2060!ls"), True),
        (_text("\x1b\x00!ls"), True),
        (_text("\u3164\ufe0f!ls"), True),
        (_text("\uff01ls"), True),
        (_text("!!ls"), True),
        (_text("!"), True),
        ([*_text(""), *_text("!ls")], True),
        ([{"type": "input_file", "file_id": "f"}, *_text("!ls")], True),
        ([{"type": "message", "role": "user", "content": _text("!ls")}], True),
        ("!ls", True),
        (_text("wow!"), False),
        (_text("first\n!ls"), False),
        ([*_text("first"), *_text("!ls")], False),
        (_text(""), False),
        (None, False),
    ],
)
def test_typed_input_reads_the_first_visible_character(content, expected) -> None:
    assert is_direct_command("claude-native", content) is expected


@pytest.mark.parametrize(
    ("harness", "expected"),
    [
        ("native-claude", True),
        ("someone-elses-native", True),
        ("auto", True),
        (None, True),
        ("pi-native", False),
        ("opencode-native", False),
        ("claude-sdk", False),
        ("codex", False),
    ],
)
def test_unknown_terminal_agents_count_as_typed(harness, expected) -> None:
    assert is_direct_command(harness, "!ls") is expected


def test_a_new_native_agent_is_typed_unless_it_says_otherwise() -> None:
    agent = NativeCodingAgent("new", "New", "new-native-ui", "new-native", "new-ui", "new")
    assert agent.message_input == "typed"


async def test_a_child_started_with_a_direct_command_needs_owner_access(
    accounts_app,  # noqa: F811
    db_uri: str,
) -> None:
    transport = httpx.ASGITransport(app=accounts_app.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        editor = "editor@example.test"
        sid, cookies, _ = await _shared_advisory_room(client, db_uri, "claude-sdk", [editor])
        parent = (await client.get(f"/v1/sessions/{sid}", headers=cookies["admin"])).json()
        outcomes = {}
        for who, text in ((editor, "!echo hi"), (editor, "Say hi!"), ("admin", "!echo hi")):
            created = await client.post(
                "/v1/sessions",
                headers=cookies[who],
                json={
                    "agent_id": parent["agent_id"],
                    "parent_session_id": sid,
                    "title": f"child:{len(outcomes)}",
                    "initial_items": [_message(_text(text))],
                },
            )
            refused = "start it with a word" in created.text
            outcomes[who, text] = (created.status_code, refused)
    assert outcomes[editor, "!echo hi"] == (403, True)
    assert outcomes[editor, "Say hi!"] == (201, False)
    assert outcomes["admin", "!echo hi"] == (201, False)
