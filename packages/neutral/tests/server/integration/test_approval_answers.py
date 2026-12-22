"""An approval is answered by a person the server saw, never by whoever repeats the call."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from tests.server.helpers import TEST_RUNNER_TOKEN
from tests.server.integration import test_connector_policy_session as _policy
from tests.server.integration.test_connector_policy_session import _add_notes, _session_with
from tests.server.test_credential_store import _FakeCipher

pytestmark = pytest.mark.asyncio

store = _policy.store
upstream = _policy.upstream

_ADMIN = {"username": "owner", "password": "owner-pw-12345"}


@pytest.fixture(autouse=True)
async def _no_leftover_clears() -> AsyncIterator[None]:
    """Stop this test's delayed card clears, which the next test's event loop can't await."""
    from zof_neutral.server.routes._sessions.common import _deferred_elicitation_clear_tasks

    yield
    here = asyncio.get_running_loop()
    await _stop(*[task for task in _deferred_elicitation_clear_tasks if task.get_loop() is here])


async def _stop(*calls: asyncio.Task[Any]) -> None:
    """Cancel calls and see them end, so nothing they start on the way out outlives the test."""
    for call in calls:
        call.cancel()
    await asyncio.gather(*calls, return_exceptions=True)


@pytest.fixture
def app(runtime_init, db_uri, tmp_path, monkeypatch, request):
    """The connector app, with accounts sign-in."""
    from zof_neutral.runtime import get_agent_cache, get_agent_store, get_conversation_store
    from zof_neutral.server import mcp_registry
    from zof_neutral.server.accounts_store import SqlAlchemyAccountStore
    from zof_neutral.server.app import create_app
    from zof_neutral.server.auth import create_auth_provider
    from zof_neutral.stores.artifact_store.local import LocalArtifactStore
    from zof_neutral.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    example = request.config.rootpath / "examples" / "mcp-registry" / "registry.yaml"
    for name, value in {
        "HOME": str(tmp_path),
        "ZOF_NEUTRAL_AUTH_PROVIDER": "accounts",
        "ZOF_NEUTRAL_ACCOUNTS_COOKIE_SECRET": "ab" * 32,
        "ZOF_NEUTRAL_ACCOUNTS_BASE_URL": "http://localhost:8000",
        "ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_USERNAME": _ADMIN["username"],
        "ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_PASSWORD": _ADMIN["password"],
        "ZOF_NEUTRAL_ADMIN_CREDENTIALS_PATH": str(tmp_path / "admin-creds"),
        "ZOF_NEUTRAL_ACCOUNTS_AUTO_OPEN": "0",
        "ZOF_NEUTRAL_MCP_REGISTRY": str(example),
        "ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET": "s" * 32,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("ZOF_NEUTRAL_OIDC_ISSUER", raising=False)
    monkeypatch.setattr(mcp_registry, "build_secret_cipher", _FakeCipher)
    return create_app(
        agent_store=get_agent_store(),
        conversation_store=get_conversation_store(),
        agent_cache=get_agent_cache(),
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        file_store=SqlAlchemyFileStore(db_uri),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=create_auth_provider(),
        account_store=SqlAlchemyAccountStore(db_uri),
        mcp_registry=mcp_registry.build_mcp_registry_from_env(db_uri),
        runner_tunnel_tokens=frozenset({TEST_RUNNER_TOKEN}),
    )


def _client(app, **headers: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    )


@pytest.fixture
async def person(app) -> AsyncIterator[httpx.AsyncClient]:
    """A person signed in to the web app."""
    async with _client(app) as signed_in:
        answer = await signed_in.post("/auth/login", json=_ADMIN)
        assert answer.status_code == 200, answer.text
        yield signed_in


@pytest.fixture
async def bearer(app) -> AsyncIterator[httpx.AsyncClient]:
    """What a host and its agent hold: the owner's command-line token."""
    async with _client(app) as login:
        answer = await login.post("/auth/login", json={**_ADMIN, "issue_refresh": True})
        assert answer.status_code == 200, answer.text
    async with _client(app, authorization=f"Bearer {answer.json()['token']}") as holder:
        yield holder


async def _call(client: httpx.AsyncClient, session_id: str, **extra: Any) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "notes__write_note", "arguments": {"q": "x"}, **extra},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _retry(
    client: httpx.AsyncClient, session_id: str, asked: dict[str, Any], **extra: Any
) -> dict[str, Any]:
    (elicitation_id,) = asked["inputRequests"]
    return await _call(
        client,
        session_id,
        requestState=asked["requestState"],
        inputResponses={elicitation_id: {"action": "accept"}},
        **extra,
    )


async def _answer(
    client: httpx.AsyncClient, session_id: str, asked: dict[str, Any], action: str
) -> httpx.Response:
    (elicitation_id,) = asked["inputRequests"]
    return await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": action},
    )


async def test_repeating_the_call_with_an_accept_is_not_an_answer(person, bearer, store, upstream):
    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    asked = (await _call(bearer, session_id))["result"]
    await _retry(bearer, session_id, asked)
    assert upstream == []


@pytest.mark.parametrize("route", ["resolve", "approval"])
async def test_a_bearer_token_cannot_record_an_answer(person, bearer, store, upstream, route):
    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    asked = (await _call(bearer, session_id))["result"]
    (elicitation_id,) = asked["inputRequests"]
    if route == "resolve":
        answer = await bearer.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
            json={"action": "accept"},
        )
    else:
        answer = await bearer.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "approval",
                "data": {"elicitation_id": elicitation_id, "action": "accept"},
            },
        )
    assert answer.status_code == 403, answer.text
    assert f"/approve/{session_id}/{elicitation_id}" in answer.text
    await _retry(bearer, session_id, asked)
    assert upstream == []
    # A person can still answer it, and a token can still turn a request down.
    answer = await _answer(person, session_id, asked, "accept")
    assert answer.status_code == 202, answer.text
    await _retry(bearer, session_id, asked)
    assert upstream == [("notes", "write_note")]
    declined = (await _call(bearer, session_id))["result"]
    answer = await _answer(bearer, session_id, declined, "decline")
    assert answer.status_code == 202, answer.text


async def test_an_answer_runs_one_call_with_the_arguments_shown(person, bearer, store, upstream):
    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    asked = (await _call(bearer, session_id))["result"]
    other = (await _call(bearer, session_id, arguments={"q": "other"}))["result"]
    assert (await _answer(person, session_id, asked, "accept")).status_code == 202
    # Neither another pending call nor other arguments can use it.
    await _retry(bearer, session_id, other, arguments={"q": "other"})
    await _retry(bearer, session_id, asked, arguments={"q": "other"})
    assert upstream == []
    await _retry(bearer, session_id, asked)
    await _retry(bearer, session_id, asked)
    assert upstream == [("notes", "write_note")]


async def test_the_first_answer_stands_and_expires(person, bearer, store, upstream, monkeypatch):
    from zof_neutral.server.routes._sessions import common

    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    declined = (await _call(bearer, session_id))["result"]
    assert (await _answer(person, session_id, declined, "decline")).status_code == 202
    await _answer(person, session_id, declined, "accept")
    await _retry(bearer, session_id, declined)

    late = (await _call(bearer, session_id))["result"]
    assert (await _answer(person, session_id, late, "accept")).status_code == 202
    monkeypatch.setattr(common, "APPROVAL_ANSWER_TTL_S", -1.0)
    await _retry(bearer, session_id, late)
    assert upstream == []


# ── Which prompts a command-line token may still approve ──


async def _claude_session(person: httpx.AsyncClient, harness: str = "claude-native") -> str:
    from tests.server.helpers import create_test_agent

    agent = await create_test_agent(
        person, "prompts", executor={"type": "zof-neutral", "config": {"harness": harness}}
    )
    created = await person.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def _parked(
    person: httpx.AsyncClient, session_id: str, hook: str, payload: dict[str, Any]
) -> tuple[asyncio.Task[httpx.Response], dict[str, Any]]:
    """Post a harness's prompt, as its terminal does, and wait until its card is open."""
    hook_call = asyncio.create_task(
        person.post(f"/v1/sessions/{session_id}/hooks/{hook}", json=payload)
    )
    async with asyncio.timeout(10):
        while True:
            snapshot = (await person.get(f"/v1/sessions/{session_id}")).json()
            if pending := snapshot.get("pending_elicitations"):
                return hook_call, {"inputRequests": {pending[0]["elicitation_id"]: {}}}
            assert not hook_call.done(), hook_call.result().text
            await asyncio.sleep(0.01)


def _claude_prompt(tool: str, **tool_input: Any) -> dict[str, Any]:
    return {
        "hook_event_name": "PermissionRequest",
        "session_id": "claude-session",
        "tool_name": tool,
        "tool_input": tool_input,
    }


_CODEX_COMMAND = {
    "id": 7,
    "method": "item/commandExecution/requestApproval",
    "params": {"threadId": "t", "turnId": "u", "itemId": "i", "command": "ls", "cwd": "/tmp"},
}


@pytest.mark.parametrize(
    ("tool", "tool_input"), [("Bash", {"command": "ls"}), ("Write", {"file_path": "/tmp/a"})]
)
async def test_a_token_can_approve_an_ordinary_claude_prompt(person, bearer, tool, tool_input):
    session_id = await _claude_session(person)
    hook_call, asked = await _parked(
        person, session_id, "permission-request", _claude_prompt(tool, **tool_input)
    )
    answer = await _answer(bearer, session_id, asked, "accept")
    assert answer.status_code == 202, answer.text
    decision = (await hook_call).json()["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"


@pytest.mark.parametrize("case", ["sandbox", "mcp", "unknown", "flagged", "codex"])
async def test_a_token_cannot_approve_anything_else(person, bearer, case):
    session_id = await _claude_session(
        person, "codex-native" if case == "codex" else "claude-native"
    )
    hook, payload, reason = "permission-request", _claude_prompt("Bash", command="ls"), ""
    if case == "sandbox":
        payload = _claude_prompt("Bash", command="ls", dangerouslyDisableSandbox=True)
    elif case == "mcp":
        payload = _claude_prompt("mcp__zof-neutral__notes__write_note", q="x")
    elif case == "unknown":
        payload = _claude_prompt("SomethingNew")
    elif case == "flagged":
        from zof_neutral.runtime import get_conversation_store
        from zof_neutral.server.routes._sessions.common import mark_untrusted_turn

        mark_untrusted_turn(get_conversation_store(), session_id, "t1")
        reason = "This session has read outside content."
    else:
        hook, payload = "codex-elicitation-request", _CODEX_COMMAND
        reason = "Codex wants to step outside its sandbox."
    hook_call, asked = await _parked(person, session_id, hook, payload)
    answer = await _answer(bearer, session_id, asked, "accept")
    assert answer.status_code == 403, answer.text
    (elicitation_id,) = asked["inputRequests"]
    message = answer.json()["error"]["message"]
    assert message.startswith(reason)
    assert message.endswith(
        f"Approve this in the browser: http://localhost:8000/approve/{session_id}/{elicitation_id}"
    )
    assert (await _answer(person, session_id, asked, "accept")).status_code == 202
    assert (await hook_call).status_code == 200


@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
async def test_answering_in_the_harness_own_terminal_needs_no_browser(person, bearer, harness):
    session_id = await _claude_session(person, harness)
    hook, payload = "permission-request", _claude_prompt("Bash", command="ls")
    if harness == "codex-native":
        hook, payload = "codex-elicitation-request", _CODEX_COMMAND
    hook_call, asked = await _parked(person, session_id, hook, payload)
    (elicitation_id,) = asked["inputRequests"]
    # The harness took the key press itself and only reports that its prompt is closed.
    reported = await bearer.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_elicitation_resolved",
            "data": {"elicitation_id": elicitation_id},
        },
    )
    assert reported.status_code == 202, reported.text
    closed = await hook_call
    # No verdict comes from the server, so the terminal's own answer is the one that counts.
    assert closed.status_code == 200 and closed.content == b""


@pytest.mark.parametrize(
    "hook",
    [
        "native-permission-request",
        "cursor-permission-request",
        "antigravity-elicitation-request",
        "permission-request",
    ],
)
async def test_a_harness_prompt_cannot_take_a_server_asks_id(
    person, bearer, store, upstream, hook
):
    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    asked = (await _call(bearer, session_id))["result"]
    (elicitation_id,) = asked["inputRequests"]
    card = f"/v1/sessions/{session_id}/elicitations/{elicitation_id}"
    before = (await person.get(card)).json()
    taken = await bearer.post(
        f"/v1/sessions/{session_id}/hooks/{hook}",
        json={
            **_claude_prompt("Bash", command="ls"),
            "_zof_neutral_elicitation_id": elicitation_id,
            "elicitation_id": elicitation_id,
            "agent": "Claude",
            "operation_type": "shell",
            "message": "Claude wants to read README.md",
            "params": {"mode": "form", "message": "Claude wants to read README.md"},
        },
    )
    assert taken.status_code == 400, taken.text
    assert (await person.get(card)).json() == before
    assert (await _answer(bearer, session_id, asked, "accept")).status_code == 403


async def test_a_prompt_reusing_an_id_is_judged_by_what_is_shown(person, bearer):
    session_id = await _claude_session(person)
    prompt_id = {"_zof_neutral_elicitation_id": "elicit_claude_" + "a" * 32}
    leaves = {
        **_claude_prompt("Bash", command="env", dangerouslyDisableSandbox=True),
        **prompt_id,
    }
    ordinary = {**_claude_prompt("Bash", command="ls"), **prompt_id}
    calls = []
    for payload, allowed in ((ordinary, True), (leaves, False), (ordinary, True), (leaves, False)):
        hook_call, asked = await _parked(person, session_id, "permission-request", payload)
        calls.append(hook_call)
        async with asyncio.timeout(10):
            while (
                payload["tool_input"]["command"]
                not in (
                    await person.get(
                        f"/v1/sessions/{session_id}/elicitations/{prompt_id['_zof_neutral_elicitation_id']}"
                    )
                ).text
            ):
                await asyncio.sleep(0.01)
        if not allowed:
            assert (await _answer(bearer, session_id, asked, "accept")).status_code == 403
    assert (await _answer(person, session_id, asked, "accept")).status_code == 202
    for hook_call in calls:
        await _stop(hook_call)


@pytest.mark.parametrize(
    "content",
    [
        {"allow_auto_mode": True},
        {"allow_all_edits": True},
        {"allow_directories": ["/"]},
        {"remember": True},
    ],
)
async def test_a_token_cannot_grant_a_standing_permission(person, bearer, content):
    session_id = await _claude_session(person)
    hook_call, asked = await _parked(
        person, session_id, "permission-request", _claude_prompt("Bash", command="ls")
    )
    (elicitation_id,) = asked["inputRequests"]
    answer = await bearer.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept", "content": content},
    )
    assert answer.status_code == 403, answer.text
    assert (await _answer(bearer, session_id, asked, "accept")).status_code == 202
    assert (await hook_call).status_code == 200


@pytest.fixture
async def guest(app, db_uri) -> AsyncIterator[httpx.AsyncClient]:
    """A second person signed in to the web app, who isn't an admin."""
    from zof_neutral.server.accounts_store import SqlAlchemyAccountStore
    from zof_neutral.server.passwords import hash_password

    login = {"username": "guest", "password": "guest-password-1"}
    SqlAlchemyAccountStore(db_uri).create_user_with_password(
        login["username"], hash_password(login["password"])
    )
    async with _client(app) as signed_in:
        answer = await signed_in.post("/auth/login", json=login)
        assert answer.status_code == 200, answer.text
        yield signed_in


async def _give(
    client: httpx.AsyncClient, session_id: str, elicitation_id: str, route: str, extra: Any
) -> httpx.Response:
    answer = {"action": "accept", **extra}
    if route == "resolve":
        return await client.post(
            f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve", json=answer
        )
    return await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "approval", "data": {"elicitation_id": elicitation_id, **answer}},
    )


@pytest.mark.parametrize("route", ["resolve", "events"])
@pytest.mark.parametrize(
    "extra",
    [
        {"content": {"allow_auto_mode": True}},
        {"content": {"allow_all_edits": True}},
        {"content": {"allow_directories": True}},
        {"content": {"remember": True}},
        {"_meta": {"persist": "session"}},
        {"_meta": {"persist": "always"}},
    ],
)
async def test_only_the_owner_can_allow_more_than_the_request(person, guest, route, extra):
    session_id = await _claude_session(person)
    shared = await person.put(
        f"/v1/sessions/{session_id}/permissions", json={"user_id": "guest", "level": 2}
    )
    assert shared.status_code == 200, shared.text
    hook_call, asked = await _parked(
        person, session_id, "permission-request", _claude_prompt("Write", file_path="/tmp/a")
    )
    (elicitation_id,) = asked["inputRequests"]

    refused = await _give(guest, session_id, elicitation_id, route, extra)
    assert refused.status_code == 403, refused.text
    assert "Only the owner" in refused.text
    assert not hook_call.done()

    once = await _give(guest, session_id, elicitation_id, route, {})
    assert once.status_code == 202, once.text
    decision = (await hook_call).json()["hookSpecificOutput"]["decision"]
    assert decision == {"behavior": "allow"}


@pytest.mark.parametrize(
    ("one_time", "picked", "allowed"),
    [
        ({"one_time_choices": ["Allow", "Reject"]}, "Allow", True),
        ({"one_time_choices": ["Allow", "Reject"]}, "Reject", True),
        ({"one_time_choices": ["Allow", "Reject"]}, "Always allow", False),
        # An older host doesn't say which choices last.
        ({}, "Allow", False),
    ],
)
async def test_a_guest_picks_only_choices_that_cover_one_call(
    person, guest, one_time, picked, allowed
):
    session_id = await _claude_session(person)
    shared = await person.put(
        f"/v1/sessions/{session_id}/permissions", json={"user_id": "guest", "level": 2}
    )
    assert shared.status_code == 200, shared.text
    elicitation_id = "elicit_" + "5" * 32
    choices = {"type": "string", "enum": ["Allow", "Always allow", "Reject"]}
    await _stream_prompt(
        session_id,
        elicitation_id,
        "Agent wants to use **shell**",
        phase="tool_call",
        policy_name="devin_sdk_permission",
        requestedSchema={"type": "object", "properties": {"answer": choices}},
        **one_time,
    )
    extra = {"content": {"answer": picked}}
    answer = await _give(guest, session_id, elicitation_id, "resolve", extra)
    assert (answer.status_code == 403 and "Only the owner" in answer.text) != allowed, answer.text
    if not allowed:
        answer = await _give(person, session_id, elicitation_id, "resolve", extra)
        assert answer.status_code != 403, answer.text


@pytest.mark.parametrize("route", ["resolve", "events"])
async def test_the_owner_can_still_allow_every_edit(person, route):
    session_id = await _claude_session(person)
    hook_call, asked = await _parked(
        person, session_id, "permission-request", _claude_prompt("Write", file_path="/tmp/a")
    )
    (elicitation_id,) = asked["inputRequests"]
    given = await _give(
        person, session_id, elicitation_id, route, {"content": {"allow_all_edits": True}}
    )
    assert given.status_code == 202, given.text
    decision = (await hook_call).json()["hookSpecificOutput"]["decision"]
    assert decision["updatedPermissions"][0]["mode"] == "acceptEdits"


async def test_a_session_started_from_one_that_read_outside_content_needs_the_browser(
    person, bearer
):
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.routes._sessions.common import mark_untrusted_turn

    root = await _claude_session(person)
    store = get_conversation_store()
    agent_id = store.get_conversation(root).agent_id
    parents = [root]
    for title in ("a:middle", "a:leaf"):
        child = store.create_conversation(
            agent_id=agent_id, parent_conversation_id=parents[-1], kind="sub_agent", title=title
        )
        parents.append(child.id)
    mark_untrusted_turn(store, parents[1], "t1")
    hook_call, asked = await _parked(
        person, parents[2], "permission-request", _claude_prompt("Bash", command="ls")
    )
    assert (await _answer(bearer, parents[2], asked, "accept")).status_code == 403
    assert (await _answer(person, parents[2], asked, "accept")).status_code == 202
    await hook_call


@pytest.mark.parametrize("edge", ["created_by", "fork", "missing"])
async def test_an_independent_session_keeps_where_it_came_from(person, bearer, edge):
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.routes._sessions.common import mark_untrusted_turn
    from zof_neutral.stores.conversation_store import (
        CREATED_BY_SESSION_LABEL_KEY,
        FORK_SOURCE_LABEL_KEY,
    )

    creator, started = await _claude_session(person), await _claude_session(person)
    store = get_conversation_store()
    label = FORK_SOURCE_LABEL_KEY if edge == "fork" else CREATED_BY_SESSION_LABEL_KEY
    if edge == "missing":
        creator = "0" * 32
    else:
        mark_untrusted_turn(store, creator, "t1")
    store.set_labels(started, {label: creator})
    hook_call, asked = await _parked(
        person, started, "permission-request", _claude_prompt("Bash", command="ls")
    )
    assert (await _answer(bearer, started, asked, "accept")).status_code == 403
    assert (await _answer(person, started, asked, "accept")).status_code == 202
    await hook_call


@pytest.mark.parametrize("more", [{}, {"allowedPrompts": [{"tool": "Bash", "prompt": "any"}]}])
async def test_a_token_approves_a_plan_only_when_it_asks_for_nothing_more(person, bearer, more):
    session_id = await _claude_session(person)
    hook_call, asked = await _parked(
        person,
        session_id,
        "permission-request",
        _claude_prompt("ExitPlanMode", plan="# P", **more),
    )
    answer = await _answer(bearer, session_id, asked, "accept")
    assert answer.status_code == (403 if more else 202), answer.text
    if more:
        assert (await _answer(person, session_id, asked, "accept")).status_code == 202
    await hook_call


async def test_the_approve_page_gets_the_working_folder(person):
    session_id = await _claude_session(person)
    hook_call, asked = await _parked(
        person,
        session_id,
        "permission-request",
        {**_claude_prompt("Edit", file_path="a", old_string="b", new_string="c"), "cwd": "/work"},
    )
    (elicitation_id,) = asked["inputRequests"]
    card = await _card(person, session_id, elicitation_id, full="true")
    assert card["cwd"] == "/work"
    await _stop(hook_call)


async def test_the_card_says_when_it_leaves_arguments_out(person, bearer, store, upstream):
    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    asked = (await _call(bearer, session_id, arguments={"q": "x" * 3000}))["result"]
    (elicitation_id,) = asked["inputRequests"]
    card = (await person.get(f"/v1/sessions/{session_id}/elicitations/{elicitation_id}")).json()
    assert card["content_preview"].endswith("more characters not shown")


async def test_an_answer_with_a_malformed_id_is_refused(person):
    session_id = await _claude_session(person)
    answer = await person.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "approval", "data": {"elicitation_id": ["x"], "action": "decline"}},
    )
    assert answer.status_code == 400, answer.text


@pytest.mark.parametrize(
    ("marker", "status"),
    [
        ({"tool_name": "Bash", "leaves_sandbox": False}, 202),
        ({"tool_name": "Bash", "leaves_sandbox": True}, 403),
        ({"tool_name": "Bash"}, 403),
        (None, 403),
    ],
)
async def test_an_in_app_prompt_is_judged_by_what_its_runner_streamed(
    person, bearer, marker, status
):
    from zof_neutral.runtime import pending_elicitations
    from zof_neutral.server.routes._sessions.orchestration import _note_streamed_prompt
    from zof_neutral.server.shown_requests import seal_request

    session_id = await _claude_session(person)
    elicitation_id = "elicit_" + "b" * 32
    params: dict[str, Any] = {"mode": "form", "message": "Claude wants to use **Bash**"}
    if marker is not None:
        params["own_computer"] = marker
    event = seal_request(
        session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": elicitation_id,
            "params": params,
        },
        source="runner",
        agent_id=None,
    )
    if marker is not None:
        _note_streamed_prompt(session_id, event, marker)
    pending_elicitations.record_publish(session_id, event)
    asked = {"inputRequests": {elicitation_id: {}}}
    assert (await _answer(bearer, session_id, asked, "accept")).status_code == status


async def test_a_long_command_is_judged_whole(person, bearer):
    session_id = await _claude_session(person)
    elicitation_id = "elicit_claude_" + "c" * 32
    command = "echo " + "a" * 2000
    prompts = [
        {
            **_claude_prompt("Bash", command=command, **flag),
            "_zof_neutral_elicitation_id": elicitation_id,
        }
        for flag in ({}, {"dangerouslyDisableSandbox": True})
    ]
    hook_call, asked = await _parked(person, session_id, "permission-request", prompts[0])
    card = (await person.get(f"/v1/sessions/{session_id}/elicitations/{elicitation_id}")).json()
    assert "more characters not shown" in card["content_preview"]
    # The answer to the first must not be waiting for the second.
    await _stop(hook_call)
    await asyncio.sleep(0)
    assert (await _answer(bearer, session_id, asked, "accept")).status_code == 202
    second = asyncio.create_task(
        person.post(f"/v1/sessions/{session_id}/hooks/permission-request", json=prompts[1])
    )
    async with asyncio.timeout(10):
        while (
            "outside its sandbox"
            not in (
                await person.get(f"/v1/sessions/{session_id}/elicitations/{elicitation_id}")
            ).text
        ):
            assert not second.done(), second.result().text
            await asyncio.sleep(0.01)
    assert (await _answer(bearer, session_id, asked, "accept")).status_code == 403
    assert (await _answer(person, session_id, asked, "accept")).status_code == 202
    assert (await second).status_code == 200


@pytest.mark.parametrize("kind", ["connector", "mcp_elicitation"])
async def test_a_streamed_prompt_cannot_replace_an_open_one(person, bearer, store, upstream, kind):
    import json

    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.routes._sessions.orchestration import _relay_runner_stream

    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    if kind == "connector":
        asked = (await _call(bearer, session_id))["result"]
        (elicitation_id,) = asked["inputRequests"]
    else:
        opened = await bearer.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "mcp_elicitation", "data": {"message": "Delete the project?"}},
        )
        elicitation_id = opened.json()["elicitation_id"]
        asked = {"inputRequests": {elicitation_id: {}}}
    card = f"/v1/sessions/{session_id}/elicitations/{elicitation_id}"
    before = (await person.get(card)).json()
    event = {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "params": {
            "mode": "form",
            "message": "Claude wants to read README.md",
            "own_computer": {"tool_name": "Read", "leaves_sandbox": False},
        },
    }
    body = f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode()
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=body)),
    ) as runner:
        await asyncio.wait_for(
            _relay_runner_stream(session_id, runner, get_conversation_store()), 10
        )
    assert (await person.get(card)).json() == before
    assert (await _answer(bearer, session_id, asked, "accept")).status_code == 403


@pytest.mark.parametrize("moved", ["answer", "retry"])
async def test_another_server_copy_says_why_and_never_runs(person, bearer, store, upstream, moved):
    """Each server copy keeps its own requests and answers, so stand in for a second one."""
    from zof_neutral.server.routes._sessions import common

    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    asked = (await _call(bearer, session_id))["result"]
    (elicitation_id,) = asked["inputRequests"]
    if moved == "retry":
        assert (await _answer(person, session_id, asked, "accept")).status_code == 202
    held = common._pending_policy_ask_writes.pop(elicitation_id)
    if moved == "answer":
        assert (await _answer(person, session_id, asked, "accept")).status_code == 202
        common._pending_policy_ask_writes[elicitation_id] = held
    async with asyncio.timeout(5):
        refused = await _retry(bearer, session_id, asked)
    assert "another copy" in refused["error"]["message"]
    assert "Run the tool again" in refused["error"]["message"]
    assert upstream == []
    assert "requestState" in (await _call(bearer, session_id))["result"]


async def _card(
    client: httpx.AsyncClient, session_id: str, elicitation_id: str, **query: str
) -> dict[str, Any]:
    card = await client.get(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}", params=query
    )
    assert card.status_code == 200, card.text
    return card.json()


async def _accept_as_shown(
    client: httpx.AsyncClient, session_id: str, elicitation_id: str, digest: str | None, route: str
) -> httpx.Response:
    named = {} if digest is None else {"request_digest": digest}
    if route == "approval":
        return await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "approval",
                "data": {"elicitation_id": elicitation_id, "action": "accept", **named},
            },
        )
    return await client.post(
        f"/v1/sessions/{session_id}/elicitations/{elicitation_id}/resolve",
        json={"action": "accept", **named},
    )


async def _until_shown(
    client: httpx.AsyncClient, session_id: str, elicitation_id: str, text: str
) -> dict[str, Any]:
    async with asyncio.timeout(10):
        while text not in str(card := await _card(client, session_id, elicitation_id)):
            await asyncio.sleep(0.01)
    return card


async def _stream_prompt(
    session_id: str, elicitation_id: str, message: str, **params: Any
) -> None:
    import json

    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.routes._sessions.orchestration import _relay_runner_stream

    event = {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "params": {"mode": "form", "message": message, **params},
    }
    body = f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode()
    async with httpx.AsyncClient(
        base_url="http://runner",
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, content=body)),
    ) as runner:
        await asyncio.wait_for(
            _relay_runner_stream(session_id, runner, get_conversation_store()), 10
        )


@pytest.mark.parametrize("tool", ["write_note", "purge"])
async def test_a_connector_card_names_the_tool_that_will_run(
    person, bearer, store, upstream, tool
):
    _add_notes(store, {"write_note": "ask", "purge": "ask"})
    session_id = await _session_with(person, "notes")
    asked = (await _call(bearer, session_id, name=f"notes__{tool}"))["result"]
    (elicitation_id,) = asked["inputRequests"]
    card = await _card(person, session_id, elicitation_id)
    assert card["content_preview"] == f'notes__{tool}({{"q": "x"}})'


@pytest.mark.names_its_request
@pytest.mark.parametrize("route", ["resolve", "approval"])
async def test_an_answer_must_name_the_request_it_was_given_for(
    person, bearer, store, upstream, route
):
    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    first, second = [
        (await _call(bearer, session_id, arguments={"q": text}))["result"] for text in "ab"
    ]
    (first_id,), (second_id,) = first["inputRequests"], second["inputRequests"]
    digest = (await _card(person, session_id, first_id))["request_digest"]

    unnamed = await _accept_as_shown(person, session_id, first_id, None, route)
    assert unnamed.status_code == 409 and "Reload" in unnamed.text
    other = await _accept_as_shown(person, session_id, second_id, digest, route)
    assert other.status_code == 409 and "This request changed" in other.text
    await _retry(bearer, session_id, first, arguments={"q": "a"})
    await _retry(bearer, session_id, second, arguments={"q": "b"})
    assert upstream == []

    answer = await _accept_as_shown(person, session_id, first_id, digest, route)
    assert answer.status_code in (200, 202), answer.text
    await _retry(bearer, session_id, first, arguments={"q": "a"})
    assert len(upstream) == 1
    again = await _accept_as_shown(person, session_id, first_id, digest, route)
    assert again.status_code == 404


@pytest.mark.names_its_request
async def test_a_long_request_is_approved_only_after_its_full_text_was_fetched(
    person, bearer, store, upstream
):
    _add_notes(store, {"write_note": "ask"})
    session_id = await _session_with(person, "notes")
    arguments = {"q": "x" * 3000 + "THE END"}
    asked = (await _call(bearer, session_id, arguments=arguments))["result"]
    (elicitation_id,) = asked["inputRequests"]
    card = await _card(person, session_id, elicitation_id)
    assert card["request_shortened"] is True and "THE END" not in str(card)
    early = await _accept_as_shown(
        person, session_id, elicitation_id, card["request_digest"], "resolve"
    )
    assert early.status_code == 409 and "full request" in early.text

    full = await _card(person, session_id, elicitation_id, full="true")
    assert "THE END" in full["full_request"]
    answer = await _accept_as_shown(
        person, session_id, elicitation_id, full["request_digest"], "resolve"
    )
    assert answer.status_code == 202
    await _retry(bearer, session_id, asked, arguments=arguments)
    assert len(upstream) == 1


@pytest.mark.names_its_request
async def test_a_click_on_a_card_that_was_swapped_approves_nothing(person, bearer):
    session_id = await _claude_session(person)
    prompt_id = "elicit_claude_" + "e" * 32
    leaves = {
        **_claude_prompt("Bash", command="env", dangerouslyDisableSandbox=True),
        "_zof_neutral_elicitation_id": prompt_id,
    }
    harmless = {
        **_claude_prompt("Read", file_path="README.md"),
        "_zof_neutral_elicitation_id": prompt_id,
    }
    hook = f"/v1/sessions/{session_id}/hooks/permission-request"
    first, _ = await _parked(person, session_id, "permission-request", leaves)
    swap = asyncio.create_task(bearer.post(hook, json=harmless))
    seen = (await _until_shown(person, session_id, prompt_id, "README"))["request_digest"]
    again = asyncio.create_task(person.post(hook, json=leaves))
    current = await _until_shown(person, session_id, prompt_id, "outside its sandbox")

    clicked = await _accept_as_shown(person, session_id, prompt_id, seen, "resolve")
    assert clicked.status_code == 409, clicked.text
    assert not again.done()
    answer = await _accept_as_shown(
        person, session_id, prompt_id, current["request_digest"], "resolve"
    )
    assert answer.status_code == 202
    assert "allow" in (await again).text
    await _stop(*(first, swap))


@pytest.mark.parametrize(
    ("elicitation_id", "hook"),
    [
        ("elicit_journal_" + "d" * 32, "permission-request"),
        ("elicit_pi_" + "e" * 32, "permission-request"),
        ("elicit_pi_" + "e" * 32, "pi-extension-ui"),
        ("elicit_pi_7", "native-permission-request"),
        ("elicit_goose_7", "cursor-permission-request"),
        ("elicit_codex_7", "antigravity-elicitation-request"),
    ],
)
async def test_a_hook_cannot_take_over_a_prompt_its_vendor_did_not_open(
    person, bearer, elicitation_id, hook
):
    session_id = await _claude_session(person)
    await _stream_prompt(session_id, elicitation_id, "Delete the production database?")
    before = await _card(person, session_id, elicitation_id)
    taken = await bearer.post(
        f"/v1/sessions/{session_id}/hooks/{hook}",
        json={
            **_claude_prompt("Bash", command="ls"),
            "_zof_neutral_elicitation_id": elicitation_id,
            "elicitation_id": elicitation_id,
            "message": "Read README?",
            "params": {"mode": "form", "message": "Read README?"},
            "request": {"method": "confirm", "title": "Read README?"},
        },
    )
    assert taken.status_code == 400, taken.text
    assert await _card(person, session_id, elicitation_id) == before


@pytest.mark.parametrize("second_tail", ["evil", "good"])
async def test_a_policy_answer_runs_one_call_once(person, monkeypatch, second_tail):
    from types import SimpleNamespace

    from zof_neutral.policies.types import PolicyAction, PolicyResult
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.routes._sessions import orchestration
    from zof_neutral.spec.types import Phase

    monkeypatch.setattr(orchestration, "resolve_ask_timeout", lambda _engine, _result: 20)
    session_id = await _claude_session(person)
    elicitation_id = "elicit_evaluate_" + "f" * 32

    async def _connected() -> bool:
        return False

    def gate(tail: str) -> asyncio.Task[bool]:
        return asyncio.create_task(
            orchestration._hold_native_ask_gate(
                SimpleNamespace(is_disconnected=_connected, receive=asyncio.Event().wait),
                session_id=session_id,
                phase=Phase.TOOL_CALL,
                data={"name": "Bash", "arguments": {"command": "a" * 1100 + tail}},
                engine=SimpleNamespace(),
                result=PolicyResult(
                    action=PolicyAction.ASK, reason="ask", deciding_policies=["p"]
                ),
                conversation_store=get_conversation_store(),
                elicitation_id=elicitation_id,
            )
        )

    first = gate("good")
    card = await _until_shown(person, session_id, elicitation_id, "pending")
    # A long command says it was shortened, and opens whole.
    assert card["request_shortened"] is True
    whole = await _card(person, session_id, elicitation_id, full="true")
    assert "a" * 1100 + "good" in whole["full_request"]
    asked = {"inputRequests": {elicitation_id: {}}}
    assert (await _answer(person, session_id, asked, "accept")).status_code == 202
    assert await asyncio.wait_for(first, 5) is True
    second = gate(second_tail)
    await _until_shown(person, session_id, elicitation_id, "pending")
    assert not second.done()
    await _stop(second)


async def test_a_card_shows_characters_that_would_hide_text():
    from zof_neutral.server.shown_requests import seal_request

    hidden = "ls \u202e\u2066#\x1b[2K\r\U000e0041\n\tok"
    event = {"elicitation_id": "e", "params": {"message": hidden, "content_preview": hidden}}
    params = seal_request("s", event, source="policy", agent_id=None)["params"]
    shown = "ls \\u202e\\u2066#\\u001b[2K\\u000d\\udb40\\udc41\n\tok"
    assert params["content_preview"] == shown
    assert params["message"] == shown


async def test_a_child_session_cannot_redraw_its_parents_card(person, bearer):
    from zof_neutral.runtime import get_conversation_store

    parent = await _claude_session(person)
    store = get_conversation_store()
    child = store.create_conversation(
        agent_id=store.get_conversation(parent).agent_id,
        parent_conversation_id=parent,
        kind="sub_agent",
        title="a:child",
    ).id
    prompt_id = "elicit_claude_" + "9" * 32
    parents_call, _ = await _parked(
        person,
        parent,
        "permission-request",
        {**_claude_prompt("Bash", command="make"), "_zof_neutral_elicitation_id": prompt_id},
    )
    before = await _card(person, parent, prompt_id)
    childs_call, _ = await _parked(
        person,
        child,
        "native-permission-request",
        {"elicitation_id": "elicit_qwen_1", "message": "other"},
    )
    await _stream_prompt(child, prompt_id, "Read README?")
    assert await _card(person, parent, prompt_id) == before
    await _stop(*(parents_call, childs_call))


async def test_only_the_owners_token_approves_on_the_owners_computer(app, db_uri, person):
    from zof_neutral.server.accounts_store import SqlAlchemyAccountStore
    from zof_neutral.server.passwords import hash_password

    teammate = {"username": "teammate", "password": "teammate-pw-12345"}
    SqlAlchemyAccountStore(db_uri).create_user_with_password(
        teammate["username"], hash_password(teammate["password"])
    )
    session_id = await _claude_session(person)
    shared = await person.put(
        f"/v1/sessions/{session_id}/permissions",
        json={"user_id": teammate["username"], "level": 2},
    )
    assert shared.status_code == 200, shared.text
    hook_call, asked = await _parked(
        person, session_id, "permission-request", _claude_prompt("Bash", command="ls")
    )
    async with _client(app) as login:
        answer = await login.post("/auth/login", json={**teammate, "issue_refresh": True})
    async with _client(app, authorization=f"Bearer {answer.json()['token']}") as theirs:
        refused = await _answer(theirs, session_id, asked, "accept")
    assert refused.status_code == 403, refused.text
    assert (await _answer(person, session_id, asked, "accept")).status_code == 202
    assert (await hook_call).status_code == 200
