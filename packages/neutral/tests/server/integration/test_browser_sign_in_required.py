"""On a server with sign-in, a bearer token may tighten what agents do but never loosen it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio

from tests.server.helpers import TEST_RUNNER_HEADERS, TEST_RUNNER_TOKEN, create_test_session
from tests.server.integration import test_connector_policy_session as _policy
from tests.server.integration.test_connector_policy_session import _add_notes, _call, _session_with
from tests.server.test_credential_store import _FakeCipher
from zof_neutral.native.turn_identity import CARRIED_TURN_IDS_PARAM, RUNNER_START_TURN
from zof_neutral.server.oidc import OIDCConfig, mint_session_cookie
from zof_neutral.stores.entities import Conversation, MessageData, NewConversationItem

pytestmark = pytest.mark.asyncio

store = _policy.store
upstream = _policy.upstream

OWNER = {"username": "owner", "password": "owner-pw-12345"}
OIDC_OWNER = "owner@example.com"
_KEY = bytes.fromhex("ab" * 32)
CLAUDE_MODE = "zof_neutral.claude_native.permission_mode"
CLAUDE_REPORT = "zof_neutral.claude_native.reported_permission_mode"
CODEX_MODE = "zof_neutral.codex_native.approval_mode"
CODEX_REPORT = "zof_neutral.codex_native.reported_approval_mode"
CLAUDE = {"zof_neutral.ui": "terminal", "zof_neutral.wrapper": "claude-code-native-ui"}
CODEX = {"zof_neutral.ui": "terminal", "zof_neutral.wrapper": "codex-native-ui"}


def _oidc_config() -> OIDCConfig:
    return OIDCConfig(
        issuer="https://github.com",
        client_id="cid",
        client_secret="secret",
        redirect_uri="http://localhost:8000/auth/callback",
        cookie_secret=_KEY,
        scopes="read:user user:email",
        session_ttl_hours=8,
        logout_redirect_uri=None,
        allowed_domains=None,
        provider_type="github",
        authorization_endpoint="https://github.com/login/oauth/authorize",
        token_endpoint="https://github.com/login/oauth/access_token",
        jwks_uri=None,
        userinfo_endpoint="https://api.github.com/user",
        allow_invites=True,
    )


@pytest.fixture(params=["accounts", "oidc"])
def sign_in(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def app(runtime_init, db_uri, tmp_path: Path, monkeypatch, request, sign_in):
    from zof_neutral.runtime import get_agent_cache, get_agent_store, get_conversation_store
    from zof_neutral.server import mcp_registry
    from zof_neutral.server.accounts_store import SqlAlchemyAccountStore
    from zof_neutral.server.app import create_app
    from zof_neutral.server.auth import UnifiedAuthProvider, create_auth_provider
    from zof_neutral.stores.artifact_store.local import LocalArtifactStore
    from zof_neutral.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from zof_neutral.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore

    example = request.config.rootpath / "examples" / "mcp-registry" / "registry.yaml"
    for name, value in {
        "HOME": str(tmp_path),
        "ZOF_NEUTRAL_AUTH_PROVIDER": "accounts",
        "ZOF_NEUTRAL_ACCOUNTS_COOKIE_SECRET": _KEY.hex(),
        "ZOF_NEUTRAL_ACCOUNTS_BASE_URL": "http://localhost:8000",
        "ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_USERNAME": OWNER["username"],
        "ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_PASSWORD": OWNER["password"],
        "ZOF_NEUTRAL_ADMIN_CREDENTIALS_PATH": str(tmp_path / "admin-creds"),
        "ZOF_NEUTRAL_ACCOUNTS_AUTO_OPEN": "0",
        "ZOF_NEUTRAL_DEVICE_GRANT_ENABLED": "1",
        "ZOF_NEUTRAL_MCP_REGISTRY": str(example),
        "ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET": "s" * 32,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("ZOF_NEUTRAL_OIDC_ISSUER", raising=False)
    monkeypatch.setattr(mcp_registry, "build_secret_cipher", _FakeCipher)
    permissions = SqlAlchemyPermissionStore(db_uri)
    policies = SqlAlchemyPolicyStore(db_uri)
    monkeypatch.setattr("zof_neutral.runtime._globals._policy_store", policies)
    provider = (
        create_auth_provider()
        if sign_in == "accounts"
        else UnifiedAuthProvider(source="oidc", oidc_config=_oidc_config())
    )
    if sign_in == "oidc":
        permissions.ensure_user(OIDC_OWNER, is_admin=True)
    return create_app(
        agent_store=get_agent_store(),
        conversation_store=get_conversation_store(),
        agent_cache=get_agent_cache(),
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        file_store=SqlAlchemyFileStore(db_uri),
        permission_store=permissions,
        policy_store=policies,
        auth_provider=provider,
        account_store=SqlAlchemyAccountStore(db_uri),
        mcp_registry=mcp_registry.build_mcp_registry_from_env(db_uri),
        runner_tunnel_tokens=frozenset({TEST_RUNNER_TOKEN}),
    )


def _client(app, **headers: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
    )


@pytest_asyncio.fixture
async def person(app, sign_in) -> AsyncIterator[httpx.AsyncClient]:
    """A person signed in to the web app."""
    async with _client(app) as signed_in:
        if sign_in == "accounts":
            answer = await signed_in.post("/auth/login", json=OWNER)
            assert answer.status_code == 200, answer.text
        else:
            cookie = mint_session_cookie(OIDC_OWNER, _KEY, 8, "github", browser_session=True)
            signed_in.cookies.set(_oidc_config().session_cookie_name, cookie)
        yield signed_in


@pytest_asyncio.fixture
async def token(app, sign_in) -> AsyncIterator[httpx.AsyncClient]:
    """A program, host or agent with the same owner's bearer token."""
    if sign_in == "accounts":
        async with _client(app) as login:
            answer = await login.post("/auth/login", json={**OWNER, "issue_refresh": True})
            value = answer.json()["token"]
    else:
        value = mint_session_cookie(OIDC_OWNER, _KEY, 8, "github")
    async with _client(app, authorization=f"Bearer {value}") as holder:
        yield holder


def _refused(answer: httpx.Response, page: str) -> None:
    assert answer.status_code == 403, answer.text
    body = answer.json()
    error = body.get("error")
    message = body.get("message") or (error if isinstance(error, str) else error["message"])
    assert "in your browser" in message
    assert message.endswith(f"http://localhost:8000{page}"), message


def _rules(store, user_id: str | None = None) -> dict[tuple[str, str], str]:
    return {(r.tool, r.scope): r.rule for r in store.rules("notes", user_id)}


# ── Connectors ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("before", "after"), [("ask", "allow"), ("block", "ask")])
@pytest.mark.parametrize("several", [False, True])
async def test_a_workspace_rule_loosens_only_in_the_browser(
    person, token, store, before, after, several
):
    _add_notes(store, {"write_note": before, "search": "allow"})

    def put(client):
        if several:
            rules = {"write_note": after, "search": "block"}
            return client.put("/v1/connectors/notes/rules", json={"rules": rules})
        return client.put("/v1/connectors/notes/tools/write_note/rule", json={"rule": after})

    _refused(await put(token), "/settings/integrations")
    assert _rules(store) == {("write_note", "workspace"): before, ("search", "workspace"): "allow"}
    assert (await put(person)).status_code == 200
    assert _rules(store)[("write_note", "workspace")] == after


async def test_a_token_may_tighten_a_rule_without_marking_the_tool_reviewed(token, store, db_uri):
    import sqlalchemy as sa

    from zof_neutral.db.db_models import SqlConnectorTool
    from zof_neutral.db.utils import get_or_create_engine

    _add_notes(store, {"write_note": "ask"})
    with get_or_create_engine(db_uri).begin() as db:
        db.execute(sa.update(SqlConnectorTool).values(needs_review=True))
    for rule in ("ask", "block"):
        url = "/v1/connectors/notes/tools/write_note/rule"
        assert (await token.put(url, json={"rule": rule})).status_code == 200
    assert _rules(store)[("write_note", "workspace")] == "block"
    assert all(tool.needs_review for tool in store.tools("notes"))


async def test_a_rule_that_cannot_be_read_is_not_replaced_by_a_token(token, store):
    _add_notes(store, {"write_note": "Allow "})
    for tool in ("write_note", "search"):  # unreadable, then missing
        answer = await token.put(f"/v1/connectors/notes/tools/{tool}/rule", json={"rule": "block"})
        _refused(answer, "/settings/integrations")


async def test_your_own_rule_loosens_only_in_the_browser(person, token, store):
    _add_notes(store, {"write_note": "allow"})
    one, several = "/v1/connectors/notes/tools/write_note/my-rule", "/v1/connectors/notes/my-rules"
    assert (await token.put(one, json={"rule": "block"})).status_code == 200
    _refused(await token.put(one, json={"rule": "ask"}), "/settings/integrations")
    _refused(
        await token.put(several, json={"rules": {"write_note": "allow"}}), "/settings/integrations"
    )
    assert (await person.put(one, json={"rule": "ask"})).status_code == 200


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("POST", "/v1/connectors", {"template_id": "github"}),
        ("POST", "/v1/connectors", {"url": "https://mcp.example.com/mcp", "title": "New"}),
        ("POST", "/v1/connectors/notes/refresh", None),
        ("PUT", "/v1/connectors/notes/shared-account", {"enabled": True, "key": "k"}),
        ("PUT", "/v1/connectors/notes/shared-account", {"enabled": False}),
        ("PUT", "/v1/connectors/notes/oauth-client", {"client_id": "c"}),
        ("POST", "/v1/connectors/notes/connect", {"shared": True}),
        ("POST", "/v1/connectors/notes/connect", {}),
        ("PUT", "/v1/mcp-registry/services/notes/connection", {"token": "t"}),
        ("DELETE", "/v1/connectors/notes", None),
    ],
)
async def test_connector_changes_need_the_browser(person, token, store, method, path, body):
    _add_notes(store, {"write_note": "ask"})
    _refused(await token.request(method, path, json=body), "/settings/integrations")
    answer = await person.request(method, path, json=body)
    assert "in your browser" not in answer.text
    assert answer.status_code != 403


# ── Policies ──────────────────────────────────────────────────────────────

LIMIT = "zof_neutral.policies.builtins.safety.max_tool_calls_per_session"
CEL = "zof_neutral.policies.builtins.cel.cel_policy"


async def test_server_policies_change_only_in_the_browser(person, token):
    new = {"name": "limit", "type": "python", "handler": LIMIT, "factory_params": {"limit": 5}}
    page = "/settings/policies"
    _refused(await token.post("/v1/policies", json=new), page)
    created = await person.post("/v1/policies", json=new)
    assert created.status_code == 200, created.text
    path = f"/v1/policies/{created.json()['id']}"
    _refused(await token.patch(path, json={"enabled": False}), page)
    _refused(await token.delete(path), page)
    assert (await token.get(path)).json()["enabled"] is True
    assert (await person.patch(path, json={"enabled": False})).status_code == 200
    assert (await person.delete(path)).status_code == 200


async def test_session_policies_are_changed_or_removed_only_in_the_browser(person, token):
    session_id = (await create_test_session(person))["id"]
    policies, page = f"/v1/sessions/{session_id}/policies", f"/c/{session_id}"
    added = await token.post(
        policies,
        json={
            "name": "limit",
            "type": "python",
            "handler": LIMIT,
            "factory_params": {"limit": 5},
        },
    )
    assert added.status_code == 200, added.text
    path = f"{policies}/{added.json()['id']}"
    for change in ({"enabled": False}, {"enabled": True}, {"name": "other"}):
        _refused(await token.patch(path, json=change), page)
    _refused(await token.delete(path), page)
    assert (await person.patch(path, json={"enabled": False})).status_code == 200
    assert (await person.delete(path)).status_code == 200


async def test_a_policy_that_can_change_others_is_added_only_in_the_browser(person, token):
    session_id = (await create_test_session(person))["id"]
    policies, page = f"/v1/sessions/{session_id}/policies", f"/c/{session_id}"
    cel = {
        "name": "cel",
        "type": "python",
        "handler": CEL,
        "factory_params": {"expression": "{'result': 'ALLOW'}"},
    }
    _refused(await token.post(policies, json=cel), page)
    url = {"name": "url", "type": "url", "handler": "https://policy.example.com"}
    _refused(await token.post(policies, json=url), page)
    assert (await person.post(policies, json=cel)).status_code == 200


# ── Sign-in and invites ───────────────────────────────────────────────────


async def test_an_invite_needs_the_browser(person, token):
    assert (await token.post("/auth/invite", json={"is_admin": False})).status_code == 403
    made = await person.post("/auth/invite", json={"is_admin": False})
    assert made.status_code == 200, made.text


@pytest.mark.parametrize("sign_in", ["oidc"], indirect=True)
async def test_an_oidc_invite_refusal_names_the_members_page(person, token):
    _refused(await token.post("/auth/invite"), "/settings/members")
    assert (await person.get("/auth/users")).json()["invites_enabled"] is True


@pytest.mark.parametrize("sign_in", ["oidc"], indirect=True)
async def test_approving_a_command_line_needs_a_browser_session(app):
    from zof_neutral.server.oidc import derive_code_challenge

    async with _client(app) as browser:
        challenge = derive_code_challenge("a" * 64)
        started = await browser.post(
            "/auth/cli-login",
            json={"code_challenge": challenge, "code_challenge_method": "S256"},
        )
        ticket = started.json()["ticket"]
        for by_person in (False, True):
            cookie = mint_session_cookie(
                OIDC_OWNER,
                _KEY,
                8,
                "github",
                cli_login_ticket=ticket,
                browser_session=by_person,
            )
            browser.cookies.set(_oidc_config().session_cookie_name, cookie)
            answer = await browser.post(
                "/auth/cli-approve", data={"ticket": ticket}, headers={"origin": "http://test"}
            )
            assert ("<h1>Approved</h1>" in answer.text) is by_person, answer.text
            assert answer.status_code == (200 if by_person else 403)


@pytest.mark.parametrize("sign_in", ["accounts"], indirect=True)
async def test_approving_another_device_needs_a_browser_session(app, person, token):
    started = (await person.post("/oauth/device/authorize", json={"client_id": "cli"})).json()
    form, origin = {"user_code": started["user_code"]}, {"origin": "http://localhost:8000"}
    bearer = token.headers["authorization"].removeprefix("Bearer ")
    async with _client(app) as program:
        program.cookies.set("ap_session", bearer)
        page = await program.get("/oauth/device", params=form)
        assert page.status_code == 302 and "reauth=1" in page.headers["location"]
        refused = await program.post("/oauth/device/approve", data=form, headers=origin)
        assert refused.status_code == 403
        assert "in your browser" in refused.text
    await person.post("/auth/login", json=OWNER)
    approved = await person.post("/oauth/device/approve", data=form, headers=origin)
    assert approved.status_code == 200 and "Connected" in approved.text


# ── Running sessions ──────────────────────────────────────────────────────


@pytest.fixture
def harness(monkeypatch) -> list[dict[str, Any]]:
    """Stand in for the runner: record each switch it is asked for and confirm it."""
    from zof_neutral.server.routes.sessions import routes_core

    asked: list[dict[str, Any]] = []

    async def forward(_session_id, _router, event, **_kwargs):
        asked.append(event)
        return SimpleNamespace(
            status_code=200, body=json.dumps({"permission_mode": event.get("permission_mode")})
        )

    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)
    return asked


async def _native(client, labels: dict[str, str], args: list[str]) -> str:
    agent_id = (await create_test_session(client))["agent_id"]
    made = await client.post(
        "/v1/sessions", json={"agent_id": agent_id, "labels": labels, "terminal_launch_args": args}
    )
    assert made.status_code == 201, made.text
    return made.json()["id"]


async def _state(client, session_id: str) -> tuple[dict[str, str], list[str] | None]:
    session = (await client.get(f"/v1/sessions/{session_id}")).json()
    return session["labels"], session["terminal_launch_args"]


async def test_a_looser_mode_needs_the_browser(person, token, harness):
    session_id = await _native(person, CLAUDE, ["--permission-mode", "acceptEdits"])
    path = f"/v1/sessions/{session_id}"
    _refused(await token.patch(path, json={"permission_mode": "auto"}), f"/c/{session_id}")
    assert harness == []
    assert (await token.patch(path, json={"permission_mode": "plan"})).status_code == 200
    _refused(await token.patch(path, json={"permission_mode": "default"}), f"/c/{session_id}")
    assert (await person.patch(path, json={"permission_mode": "auto"})).status_code == 200
    labels, args = await _state(person, session_id)
    assert labels[CLAUDE_MODE] == "auto"
    assert args == ["--permission-mode", "auto"]


async def test_a_looser_codex_mode_needs_the_browser(person, token, harness):
    from zof_neutral.native.permission_modes import PERMISSION_LAUNCH_ARGS

    modes = PERMISSION_LAUNCH_ARGS["codex-native"]
    session_id = await _native(person, CODEX, modes["ask-for-approval"])
    path = f"/v1/sessions/{session_id}"
    _refused(await token.patch(path, json={"approval_mode": "full-access"}), f"/c/{session_id}")
    assert (await token.patch(path, json={"approval_mode": "read-only"})).status_code == 200
    assert (await person.patch(path, json={"approval_mode": "full-access"})).status_code == 200
    # Codex's own report no longer stores it, so the switch does.
    labels, args = await _state(person, session_id)
    assert labels[CODEX_MODE] == "full-access"
    assert args == modes["full-access"]


async def test_a_mode_that_cannot_be_read_is_not_changed_by_a_token(person, token, harness):
    session_id = await _native(person, CLAUDE, [])
    answer = await token.patch(f"/v1/sessions/{session_id}", json={"permission_mode": "plan"})
    _refused(answer, f"/c/{session_id}")


@pytest.mark.parametrize(
    "edit",
    [
        {"labels": {CLAUDE_MODE: "auto"}},
        {"labels": {CLAUDE_REPORT: "plan"}},
        {"labels": {"zof_neutral.wrapper": "pi-native-ui"}},
        {"labels": {"zof_neutral.codex_native.bypass_sandbox": "1"}},
        {"labels": {"zof_neutral.Codex_native.bypass_sandbox": "1"}},
    ],
)
async def test_other_ways_to_change_the_mode_need_the_browser(person, token, harness, edit):
    session_id = await _native(person, CLAUDE, ["--permission-mode", "default"])
    before = await _state(person, session_id)
    _refused(await token.patch(f"/v1/sessions/{session_id}", json=edit), f"/c/{session_id}")
    assert await _state(person, session_id) == before


async def test_launch_options_of_a_running_session_need_the_browser(person, token):
    session_id = await _native(person, CLAUDE, ["--permission-mode", "default"])
    path = f"/v1/sessions/{session_id}"
    for args in ([], ["--permission-mode", "bypassPermissions"]):
        _refused(await token.patch(path, json={"terminal_launch_args": args}), "/")
    same = {"terminal_launch_args": ["--permission-mode", "default"]}
    assert (await token.patch(path, json=same)).status_code == 200


SKIP = ["--permission-mode", "bypassPermissions"]


@pytest.mark.parametrize(
    "copy",
    [
        {"terminal_launch_args": SKIP},
        {"terminal_launch_args": ["--dangerously-skip-permissions"]},
        {"terminal_launch_args": ["--permission-mode", "auto"]},
        {"terminal_launch_args": []},
        {"codex_bypass_sandbox": True},
    ],
)
async def test_a_copy_that_asks_for_less_needs_the_browser(person, token, copy):
    session_id = await _native(person, CLAUDE, ["--permission-mode", "default"])
    path = f"/v1/sessions/{session_id}/fork"
    _refused(await token.post(path, json=copy), f"/c/{session_id}")
    if "codex_bypass_sandbox" not in copy:
        made = await person.post(path, json=copy)
        assert made.status_code == 201, made.text
        assert ((await _state(person, made.json()["id"]))[1] or []) == copy["terminal_launch_args"]


async def test_a_token_may_copy_a_session_as_it_is(person, token):
    session_id = await _native(person, CLAUDE, ["--permission-mode", "default"])
    path = f"/v1/sessions/{session_id}/fork"
    for copy in ({}, {"terminal_launch_args": ["--permission-mode", "default"]}):
        made = await token.post(path, json=copy)
        assert made.status_code == 201, made.text
        assert (await _state(person, made.json()["id"]))[1] == ["--permission-mode", "default"]


@pytest.mark.parametrize(
    "start",
    [
        {"terminal_launch_args": SKIP},
        {"terminal_launch_args": ["--dangerously-skip-permissions"]},
        {"terminal_launch_args": ["--permission-mode=auto"]},
        {"terminal_launch_args": ["--model", "m", "--permission-mode", "acceptEdits"]},
        {"terminal_launch_args": ["--sandbox", "danger-full-access"]},
        {"terminal_launch_args": ["-c", "approval_policy=never"]},
        {"terminal_launch_args": ["--force"]},
        {"terminal_launch_args": ["--model", "--force"]},
        {"terminal_launch_args": ["--model=-f"]},
        {"terminal_launch_args": ["--verbose"]},
        {"terminal_launch_args": ["--approve-for-me"]},
        {"permission_mode": "bypassPermissions"},
        {"labels": {**CLAUDE, CLAUDE_MODE: "auto"}},
        {"labels": {**CODEX, "zof_neutral.codex_native.bypass_sandbox": "1"}},
    ],
)
async def test_a_new_session_that_asks_for_less_needs_the_browser(person, token, start):
    agent_id = (await create_test_session(person))["agent_id"]
    body = {"agent_id": agent_id, "labels": CLAUDE, **start}
    _refused(await token.post("/v1/sessions", json=body), "/")


@pytest.mark.parametrize(
    "args",
    [
        None,
        [],
        ["--model", "m"],
        ["--permission-mode", "plan"],
        ["--permission-mode", "default"],
    ],
)
async def test_a_token_may_start_a_session_in_the_default_mode_or_stricter(person, token, args):
    agent_id = (await create_test_session(person))["agent_id"]
    made = await token.post(
        "/v1/sessions",
        json={"agent_id": agent_id, "labels": CLAUDE, "terminal_launch_args": args},
    )
    assert made.status_code == 201, made.text


async def test_a_report_never_opens_a_mode_to_a_token(person, token, harness):
    session_id = await _native(person, CLAUDE, ["--permission-mode", "auto"])
    path, kind = f"/v1/sessions/{session_id}", "external_permission_mode_change"
    for reported in ("plan", "auto"):
        await _report(token, session_id, kind, permission_mode=reported)
        _refused(
            await token.patch(path, json={"permission_mode": "acceptEdits"}), f"/c/{session_id}"
        )
    assert harness == []


async def test_mode_switches_of_one_session_run_one_at_a_time(person, token, monkeypatch):
    from zof_neutral.server.routes.sessions import routes_core

    running: list[str] = []
    most = 0

    async def forward(_session_id, _router, event, **_kwargs):
        nonlocal most
        running.append(event["permission_mode"])
        most = max(most, len(running))
        await asyncio.sleep(0.05)
        running.remove(event["permission_mode"])
        return SimpleNamespace(
            status_code=200, body=json.dumps({"permission_mode": event["permission_mode"]})
        )

    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", forward)
    session_id = await _native(person, CLAUDE, ["--permission-mode", "default"])
    path = f"/v1/sessions/{session_id}"
    answers = await asyncio.gather(
        person.patch(path, json={"permission_mode": "auto"}),
        token.patch(path, json={"permission_mode": "plan"}),
        person.patch(path, json={"permission_mode": "acceptEdits"}),
    )
    assert [a.status_code for a in answers] == [200, 200, 200]
    assert most == 1


def _permission_hook(token, session_id: str, tool: str, tool_input: dict[str, str]):
    return asyncio.create_task(
        token.post(
            f"/v1/sessions/{session_id}/hooks/permission-request",
            json={
                "hook_event_name": "PermissionRequest",
                "tool_name": tool,
                "tool_input": tool_input,
                "permission_mode": "plan",
                "_zof_neutral_elicitation_id": "elicit_claude_" + "a" * 32,
            },
        )
    )


async def _card(session_id: str, tool: str) -> str:
    """Wait for *tool*'s approval card and return the path that answers it."""
    from zof_neutral.runtime import pending_elicitations

    for _ in range(200):
        for shown in pending_elicitations.snapshot_for(session_id):
            if shown["params"].get("tool_name") == tool:
                return f"/v1/sessions/{session_id}/elicitations/{shown['elicitation_id']}/resolve"
        await asyncio.sleep(0.01)
    raise AssertionError(f"no card for {tool}")


@pytest.mark.parametrize("by", ["person", "token"])
async def test_a_mode_chosen_on_an_approval_card_is_the_persons(person, token, by):
    session_id = await _native(person, CLAUDE, ["--permission-mode", "plan"])
    hook = _permission_hook(token, session_id, "ExitPlanMode", {"plan": "Do it."})
    client = person if by == "person" else token
    await client.post(await _card(session_id, "ExitPlanMode"), json={"action": "accept"})
    assert (await hook).status_code == 200
    kind = "external_permission_mode_change"
    await _report(token, session_id, kind, permission_mode="default", initial_observation=False)
    labels, args = await _state(person, session_id)
    if by == "person":
        assert (labels[CLAUDE_MODE], labels.get(CLAUDE_REPORT)) == ("default", None)
        assert args == ["--permission-mode", "default"]
    else:
        assert labels[CLAUDE_REPORT] == "default"
        assert args == ["--permission-mode", "plan"]


@pytest.mark.parametrize("content", [{}, {"allow_all_edits": True}])
async def test_an_answer_to_one_card_confirms_no_mode_for_another(person, token, content):
    session_id = await _native(person, CLAUDE, ["--permission-mode", "plan"])
    before = await _state(person, session_id)
    dropped = _permission_hook(token, session_id, "Bash", {"command": "ls"})
    answer = await _card(session_id, "Bash")
    dropped.cancel()
    await asyncio.gather(dropped, return_exceptions=True)
    assert (await person.post(answer, json={"action": "accept"})).status_code == 202
    hook = _permission_hook(token, session_id, "ExitPlanMode", {"plan": "Do it."})
    answered = await token.post(
        await _card(session_id, "ExitPlanMode"), json={"action": "accept", "content": content}
    )
    if content:
        # Carrying a standing rule ("allow all edits") is loosening: a token may not
        # give it, so the answer is refused and the hook is left waiting. Stop it.
        assert answered.status_code == 403, answered.text
        hook.cancel()
        await asyncio.gather(hook, return_exceptions=True)
    else:
        assert (await hook).status_code == 200
    assert await _state(person, session_id) == before


async def _policies_of(client, session_id: str) -> set[tuple[str, bool]]:
    answer = await client.get(f"/v1/sessions/{session_id}/policies")
    assert answer.status_code == 200, answer.text
    return {(p["handler"], p["enabled"]) for p in answer.json()["data"]}


async def test_a_continued_session_keeps_its_policies(person, app):
    from zof_neutral.runtime import get_conversation_store, get_policy_store
    from zof_neutral.server.routes._session_loosening import carry_session_policies

    root, target = [(await create_test_session(person))["id"] for _ in range(2)]
    child = get_conversation_store().create_conversation(parent_conversation_id=root, title="c")
    policies = get_policy_store()
    assert policies is not None
    # A sub-agent is under its root session's policies too.
    for number in range(8):
        params = {"limit": 10 + number}
        policies.create(f"{number:032x}", root, f"r{number}", "python", LIMIT, params)
    policies.create("a" * 32, child.id, "limit", "python", LIMIT, {"limit": 5})
    policies.create("b" * 32, child.id, "off", "python", LIMIT, enabled=False)
    # A weaker one already there under the same name must not stand in for it.
    policies.create("c" * 32, target, "limit", "python", LIMIT, {"limit": 500})
    for _ in range(2):
        carry_session_policies(child, _stored(target))
    held = [
        ((p.factory_params or {}).get("limit", 0), p.enabled)
        for p in policies.list_for_session(target)
        if p.id != "c" * 32
    ]
    assert held == [*((10 + number, True) for number in range(8)), (5, True), (0, False)]


async def test_a_terminal_takes_its_sessions_policies_to_the_next_session(
    person, token, app, monkeypatch
):
    from tests.server.helpers import build_agent_bundle
    from zof_neutral.runtime import get_conversation_store
    from zof_neutral.server.routes import sessions

    moves: list[str] = []

    class Runner:
        async def post(self, path: str, **_kwargs: Any) -> httpx.Response:
            moves.append(path)
            request = httpx.Request("POST", f"http://runner{path}")
            return httpx.Response(200, json={"id": "terminal_claude_main"}, request=request)

    async def runner_client(*_args: Any, **_kwargs: Any) -> Runner:
        return Runner()

    monkeypatch.setattr(sessions, "_get_runner_client_for_resource_access", runner_client)
    rule = {"expression": "null"}

    async def session(*policies: tuple[str, str, dict[str, Any]], **options: Any) -> str:
        session_id = (await create_test_session(person, **options))["id"]
        for name, handler, params in policies:
            new = {"name": name, "type": "python", "handler": handler, "factory_params": params}
            added = await person.post(f"/v1/sessions/{session_id}/policies", json=new)
            assert added.status_code == 200, added.text
        return session_id

    async def move(client, source: str, target: str) -> httpx.Response:
        path = f"/v1/sessions/{source}/resources/terminals/terminal_claude_main/transfer"
        return await client.post(path, json={"target_session_id": target})

    limit, cel = ("limit", LIMIT, {"limit": 5}), ("rule", CEL, rule)
    limited, ruled = await session(limit), await session(limit, cel)
    fresh, used = await session(), await session()
    guarded = await session(("limit", LIMIT, {"limit": 9}))
    said = MessageData(role="user", content=[{"type": "input_text", "text": "Hello"}])
    item = NewConversationItem(type="message", response_id="resp_1", data=said)
    get_conversation_store().append(used, [item])
    moved = await move(token, ruled, fresh)
    assert moved.status_code == 200, moved.text
    assert await _policies_of(token, fresh) == {(LIMIT, True), (CEL, True)}
    # A rule that can change what others decide isn't added to a session of its own.
    moves.clear()
    for target in (guarded, used):
        before = await _policies_of(token, target)
        _refused(await move(token, ruled, target), f"/c/{target}")
        assert await _policies_of(token, target) == before
    # Nor does a terminal leave its agent's policies behind.
    cap = {"type": "function", "function": {"path": LIMIT, "arguments": {"limit": 5}}}
    bundle = build_agent_bundle(name="strict", guardrails={"policies": {"cap": cap}})
    stricter, target = await session(bundle=bundle), await session()
    _refused(await move(token, stricter, target), f"/c/{target}")
    assert moves == []
    assert (await move(token, limited, used)).status_code == 200
    assert await _policies_of(token, used) == {(LIMIT, True)}
    assert (await move(person, ruled, guarded)).status_code == 200


async def test_which_session_one_continues_is_changed_only_in_the_browser(person, token):
    session_id = (await create_test_session(person))["id"]
    labels = {"zof_neutral.fork.source_id": "conv_other"}
    answer = await token.patch(f"/v1/sessions/{session_id}", json={"labels": labels})
    _refused(answer, f"/c/{session_id}")


async def test_leaving_plan_mode_needs_the_browser(person, token, harness):
    session_id = await _native(person, CODEX, [])
    path = f"/v1/sessions/{session_id}"
    assert (await token.patch(path, json={"collaboration_mode": "plan"})).status_code == 200
    _refused(await token.patch(path, json={"collaboration_mode": "default"}), f"/c/{session_id}")
    assert (await person.patch(path, json={"collaboration_mode": "default"})).status_code == 200


async def test_labels_a_policy_may_read_need_the_browser(person, token):
    session_id = (await create_test_session(person))["id"]
    path = f"/v1/sessions/{session_id}"
    assert (await token.patch(path, json={"labels": {"team": "red"}})).status_code == 200
    await person.post(
        f"{path}/policies", json={"name": "limit", "type": "python", "handler": LIMIT}
    )
    _refused(await token.patch(path, json={"labels": {"team": "blue"}}), f"/c/{session_id}")
    for harmless in ({"title": "Renamed"}, {"labels": {"team": "red"}}):
        assert (await token.patch(path, json=harmless)).status_code == 200
    assert (await person.patch(path, json={"labels": {"team": "blue"}})).status_code == 200


def _stored(session_id: str) -> Conversation:
    from zof_neutral.runtime import get_conversation_store

    session = get_conversation_store().get_conversation(session_id)
    assert session is not None
    return session


async def _report(client, session_id: str, kind: str, **data: Any) -> None:
    answer = await client.post(
        f"/v1/sessions/{session_id}/events", json={"type": kind, "data": data}
    )
    assert answer.status_code == 202, answer.text


async def test_a_claude_report_is_recorded_but_selects_nothing(person, token, harness):
    from zof_neutral.server.scheduled.fire import session_approval_skipping_mode
    from zof_neutral.server.scheduled.harness_settings import (
        session_permission_mode,
        session_skips_scheduled_task_review,
    )

    args = ["--permission-mode", "default"]
    session_id = await _native(person, CLAUDE, args)
    kind = "external_permission_mode_change"
    await _report(token, session_id, kind, permission_mode="auto", initial_observation=False)
    labels, stored = await _state(person, session_id)
    assert stored == args
    assert labels[CLAUDE_REPORT] == "auto"
    assert labels.get(CLAUDE_MODE) != "auto"
    session = _stored(session_id)
    assert session_permission_mode(session, "claude-native") == "default"
    assert not session_skips_scheduled_task_review(session, "claude-native")
    # A report can still make the server stricter.
    await _report(token, session_id, kind, permission_mode="bypassPermissions")
    session = _stored(session_id)
    assert session_approval_skipping_mode(session) == "bypassPermissions"
    # Reporting the confirmed mode again, or a switch in the browser, ends the mismatch.
    await _report(token, session_id, kind, permission_mode="default")
    assert CLAUDE_REPORT not in (await _state(person, session_id))[0]
    await _report(token, session_id, kind, permission_mode="acceptEdits")
    switched = await person.patch(f"/v1/sessions/{session_id}", json={"permission_mode": "auto"})
    assert switched.status_code == 200
    labels, _ = await _state(person, session_id)
    assert (labels[CLAUDE_MODE], labels.get(CLAUDE_REPORT)) == ("auto", None)
    # A stricter report keeps the review that the automatic mode would skip.
    await _report(token, session_id, kind, permission_mode="plan")
    session = _stored(session_id)
    assert session_permission_mode(session, "claude-native") == "plan"
    assert not session_skips_scheduled_task_review(session, "claude-native")


async def test_a_codex_report_is_recorded_but_selects_nothing(person, token):
    from zof_neutral.native.permission_modes import PERMISSION_LAUNCH_ARGS

    modes = PERMISSION_LAUNCH_ARGS["codex-native"]
    session_id = await _native(person, CODEX, modes["ask-for-approval"])
    await _report(
        token,
        session_id,
        "external_codex_approval_mode_change",
        approval_mode="full-access",
        terminal_launch_args=modes["full-access"],
    )
    labels, args = await _state(person, session_id)
    assert args == modes["ask-for-approval"]
    assert labels[CODEX_REPORT] == "full-access"
    assert labels.get(CODEX_MODE) != "full-access"


async def test_a_report_that_codex_left_plan_mode_does_not_change_a_relaunch(
    person, token, harness
):
    session_id = await _native(person, CODEX, [])
    path, kind = f"/v1/sessions/{session_id}", "external_codex_collaboration_mode_change"
    chosen = "zof_neutral.codex_native.collaboration_mode"
    reported = "zof_neutral.codex_native.reported_collaboration_mode"
    assert (await person.patch(path, json={"collaboration_mode": "plan"})).status_code == 200
    await _report(token, session_id, kind, mode="default")
    labels, _ = await _state(person, session_id)
    assert (labels[chosen], labels[reported]) == ("plan", "default")
    assert (await person.patch(path, json={"collaboration_mode": "default"})).status_code == 200
    labels, _ = await _state(person, session_id)
    assert (labels[chosen], labels.get(reported)) == ("default", None)


async def test_a_mode_the_runner_landed_in_by_itself_is_only_a_report(person, monkeypatch):
    from zof_neutral.server.routes.sessions import routes_core

    async def elsewhere(*_args, **_kwargs):
        return SimpleNamespace(status_code=200, body=b'{"permission_mode": "auto"}')

    monkeypatch.setattr(routes_core, "_forward_session_change_to_runner", elsewhere)
    session_id = await _native(person, CLAUDE, ["--permission-mode", "default"])
    answer = await person.patch(f"/v1/sessions/{session_id}", json={"permission_mode": "plan"})
    assert answer.status_code == 200, answer.text
    labels, args = await _state(person, session_id)
    assert labels[CLAUDE_REPORT] == "auto"
    assert args == ["--permission-mode", "default"]


async def test_replacing_the_agent_needs_the_browser(person, token):
    from tests.server.helpers import build_agent_bundle

    session_id = (await create_test_session(person, name="mine"))["id"]
    bundle = build_agent_bundle(name="mine", description="other")
    files = {"bundle": ("agent.tar.gz", bundle, "application/gzip")}
    answer = await token.put(f"/v1/sessions/{session_id}/agent", files=files)
    _refused(answer, f"/c/{session_id}")


async def test_an_agent_in_use_is_reinstalled_only_in_the_browser(person, token):
    from tests.server.helpers import build_agent_bundle

    def files(description: str) -> dict[str, Any]:
        bundle = build_agent_bundle(name="helper", description=description)
        return {"bundle": ("agent.tar.gz", bundle, "application/gzip")}

    origin = {"origin": "http://localhost:8000"}
    added = await token.post("/v1/agents", files=files("one"), headers=origin)
    assert added.status_code == 200, added.text
    agent_id = added.json()["id"]
    again = await token.post("/v1/agents", files=files("two"), headers=origin)
    assert again.status_code == 200, again.text
    assert (await token.post("/v1/sessions", json={"agent_id": agent_id})).status_code == 201
    page = "/settings/custom-agents"
    _refused(await token.post("/v1/agents", files=files("three"), headers=origin), page)
    _refused(await token.patch(f"/v1/agents/{agent_id}", json={"instructions": "Other."}), page)
    assert (await token.delete(f"/v1/agents/{agent_id}?force=true")).status_code == 200
    _refused(await token.post("/v1/agents", files=files("three"), headers=origin), page)
    back = await person.post("/v1/agents", files=files("three"), headers=origin)
    assert back.status_code == 200, back.text


# ── What stays allowed, and what still guards it ──────────────────────────


async def test_a_session_started_without_prompts_still_asks_for_connector_writes(
    person, token, store, upstream
):
    _add_notes(store, {"write_note": "ask"})
    agent_id = (await create_test_session(token))["agent_id"]
    made = await person.post(
        "/v1/sessions",
        json={
            "agent_id": agent_id,
            "labels": CLAUDE,
            "terminal_launch_args": ["--dangerously-skip-permissions"],
        },
    )
    assert made.status_code == 201, made.text
    session_id = made.json()["id"]
    attached = await token.post(
        f"/v1/sessions/{session_id}/agent/mcp-servers",
        json={"name": "notes", "transport": "registry"},
    )
    assert attached.status_code == 200, attached.text
    asked = await _call(token, session_id, "notes__write_note")
    assert "requestState" in asked["result"], asked
    assert upstream == []


async def test_a_session_started_from_a_flagged_one_is_flagged(token, store, upstream):
    _add_notes(store, {"search": "allow", "write_note": "allow"})
    flagged = await _session_with(token, "notes")
    clean = await _session_with(token, "notes")
    await _call(token, flagged, "notes__search", turn="t1")
    first_turn = {CARRIED_TURN_IDS_PARAM: [RUNNER_START_TURN]}
    for source, asks in ((flagged, True), (clean, False)):
        agent_id = (await token.get(f"/v1/sessions/{source}")).json()["agent_id"]
        started = await token.post(
            "/v1/sessions",
            json={
                "agent_id": agent_id,
                "parent_session_id": source,
                "title": f"child-{asks}",
                "mcp_registry_services": ["notes"],
            },
            headers=TEST_RUNNER_HEADERS,
        )
        assert started.status_code == 201, started.text
        child = started.json()["id"]
        answer = await _call(token, child, "notes__write_note", turn="c1", **first_turn)
        assert ("requestState" in answer.get("result", {})) is asks, answer


async def test_every_way_to_start_from_a_flagged_session_carries_the_flag(db_uri):
    from zof_neutral.db.utils import generate_agent_id
    from zof_neutral.server.routes._sessions.common import mark_untrusted_turn, untrusted_in_turn
    from zof_neutral.session_level_cap import UNTRUSTED_TURN_LABEL
    from zof_neutral.stores.conversation_store import CREATED_BY_SESSION_LABEL_KEY
    from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversations = SqlAlchemyConversationStore(db_uri)
    flagged, clean = (conversations.create_conversation() for _ in range(2))
    mark_untrusted_turn(conversations, flagged.id, "t1")
    for source, asks in ((flagged.id, True), (clean.id, False)):
        creator = {CREATED_BY_SESSION_LABEL_KEY: source}
        agent = {
            "agent_name": "agent",
            "agent_bundle_location": "bundle",
            "agent_description": None,
        }
        started = [
            conversations.create_conversation(parent_conversation_id=source, title="child"),
            conversations.create_conversation(labels=creator),
            conversations.create_session_with_agent(
                agent_id=generate_agent_id(), parent_conversation_id=source, title="b", **agent
            ).conversation,
            conversations.create_session_with_agent(
                agent_id=generate_agent_id(), labels=creator, **agent
            ).conversation,
            conversations.fork_conversation(source),
        ]
        for session in started:
            labels = conversations.get_labels(session.id, (UNTRUSTED_TURN_LABEL,))
            # A session's first turns carry the runner's start until its person writes again.
            assert untrusted_in_turn(labels, "c1", (RUNNER_START_TURN,)) is asks


async def test_a_token_turns_an_mcp_server_on_a_computer_off_but_not_on(db_uri, monkeypatch):
    from fastapi import FastAPI, Request
    from fastapi.responses import JSONResponse

    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server.auth import UnifiedAuthProvider
    from zof_neutral.server.feature_flags import FeatureFlags
    from zof_neutral.server.host_registry import HostRegistry
    from zof_neutral.server.routes import mcp_servers
    from zof_neutral.stores.host_store import HostStore

    monkeypatch.setattr(mcp_servers, "active_harnesses", lambda *_: {"claude"})
    host_id = "a" * 32
    hosts = HostStore(db_uri)
    hosts.upsert_on_connect(host_id, "laptop", OIDC_OWNER)
    app = FastAPI()
    app.include_router(
        mcp_servers.create_mcp_servers_router(
            HostRegistry(),
            hosts,
            auth_provider=UnifiedAuthProvider(source="oidc", oidc_config=_oidc_config()),
            mcp_disabled_servers=lambda: True,
            feature_flags=FeatureFlags(frozenset()),
        )
    )

    @app.exception_handler(ZofNeutralError)
    async def refuse(_request: Request, exc: ZofNeutralError) -> JSONResponse:
        return JSONResponse({"error": exc.message}, status_code=exc.http_status)

    async def put(enabled: bool, *, by_person: bool) -> httpx.Response:
        value = mint_session_cookie(OIDC_OWNER, _KEY, 8, "github", browser_session=by_person)
        name = _oidc_config().session_cookie_name
        header = (
            {"cookie": f"{name}={value}"} if by_person else {"authorization": f"Bearer {value}"}
        )
        async with _client(app, **header) as client:
            return await client.put(
                f"/hosts/{host_id}/mcp-servers/enabled",
                json={"harness": "claude", "server": "github", "enabled": enabled},
            )

    _refused(await put(True, by_person=False), "/settings/integrations")
    # Past the check, the computer is simply offline.
    for answer in (await put(False, by_person=False), await put(True, by_person=True)):
        assert answer.status_code == 409, answer.text


async def test_a_token_starts_codex_only_in_a_mode_that_asks(person, token, harness):
    """Codex's ask-for-approval edits without asking, so only a person in the browser picks it."""
    from zof_neutral.native.permission_modes import PERMISSION_LAUNCH_ARGS

    modes = PERMISSION_LAUNCH_ARGS["codex-native"]
    agent_id = (await create_test_session(person))["agent_id"]

    async def start(body):
        return await token.post(
            "/v1/sessions", json={"agent_id": agent_id, "labels": CODEX, **body}
        )

    for looser in (
        {"terminal_launch_args": modes["ask-for-approval"]},
        {"permission_mode": "ask-for-approval"},
    ):
        assert (await start(looser)).status_code == 403, looser
    asks = await start({"terminal_launch_args": modes["read-only"]})
    assert asks.status_code == 201, asks.text
