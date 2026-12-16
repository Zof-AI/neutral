"""With sign-in, sharing and room decisions need a person's browser session, not a token."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from tests.server.helpers import build_agent_bundle
from tests.server.integration.oidc_fixtures import make_oidc_config
from tests.server.integration.test_scheduled_tasks_routes import (
    _create_body,
    _session_with_history,
)
from tests.spaces.grant_store import SpaceGrantStore
from zof_neutral.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_MANAGE, LEVEL_READ, UnifiedAuthProvider
from zof_neutral.server.neutral_rooms import RoomAgent, RoomService
from zof_neutral.server.oidc import mint_session_cookie

pytestmark = pytest.mark.asyncio

OWNER, FRIEND = "owner@example.test", "friend@example.test"
PASSWORD = "fixture-password-123"
SITE = "http://localhost:8000"
IN_BROWSER = ", sign in to the web app in your browser and open"
HANDOFF = {"harness": "claude-native", "brief": "Keep the retries idempotent."}
IMPORTED = {
    "source": "claude",
    "external_session_id": "an-old-session",
    "items": [
        {
            "type": "message",
            "response_id": "resp_1",
            "data": {"role": "user", "content": [{"type": "input_text", "text": "hi"}]},
        }
    ],
}
FEATURES = "automations_v2,workflows,spaces,space_sharing,room_collaboration"


@dataclass
class Server:
    """A signed-in server, and each way the owner's requests can reach it."""

    client: httpx.AsyncClient
    permissions: SpaceGrantStore
    person: dict[str, str]
    token: dict[str, str]

    @property
    def programs(self) -> dict[str, dict[str, str]]:
        """Requests that prove nothing about who sent them, though they act as the owner."""
        runner = {RUNNER_TUNNEL_TOKEN_HEADER: "a-runner-token"}
        return {
            "token": self.token,
            "runner": {**self.token, **runner},
            "agent's tool": {**self.token, ORCHESTRATION_SOURCE_HEADER: "a-session"},
            "runner with the browser's cookie": {**self.person, **runner},
        }

    async def refuses(
        self,
        method: str,
        path: str,
        page: str,
        body: Any = None,
        programs: dict[str, dict[str, str]] | None = None,
    ) -> None:
        """Every program is told, in one sentence, where a person can do this."""
        for name, headers in (programs or self.programs).items():
            answer = await self.client.request(method, path, headers=headers, json=body)
            assert answer.status_code == 403, (name, answer.text)
            message = answer.json()["error"]["message"]
            assert message.startswith("To "), name
            assert message.endswith(f"{IN_BROWSER} {SITE}{page}"), message


def _app(db_uri, tmp_path, auth_provider, permissions, account_store=None, features=FEATURES):
    from zof_neutral.runtime import get_agent_cache, get_agent_store, get_conversation_store
    from zof_neutral.server.app import create_app
    from zof_neutral.server.feature_flags import resolve_feature_flags
    from zof_neutral.stores.artifact_store.local import LocalArtifactStore
    from zof_neutral.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from zof_neutral.stores.host_store import HostStore
    from zof_neutral.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from zof_neutral.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )
    from zof_neutral.stores.space_store.local import LocalSpaceStore

    return create_app(
        agent_store=get_agent_store(),
        conversation_store=get_conversation_store(),
        agent_cache=get_agent_cache(),
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
        file_store=SqlAlchemyFileStore(db_uri),
        permission_store=permissions,
        scheduled_task_store=SqlAlchemyScheduledTaskStore(db_uri),
        project_store=SqlAlchemyProjectStore(db_uri),
        host_store=HostStore(db_uri),
        space_store=LocalSpaceStore(str(tmp_path / "spaces")),
        auth_provider=auth_provider,
        account_store=account_store,
        feature_flags=resolve_feature_flags({"ZOF_NEUTRAL_FEATURES": features}),
    )


def _cookie(auth: UnifiedAuthProvider, token: str) -> dict[str, str]:
    return {"Cookie": f"{auth.session_cookie_name}={token}"}


@pytest.fixture
def features() -> str:
    return FEATURES


@pytest.fixture(params=["accounts", "oidc"])
async def server(
    request, runtime_init, db_uri, tmp_path, monkeypatch, features
) -> AsyncIterator[Server]:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZOF_NEUTRAL_DATA_DIR", str(tmp_path / ".zof-neutral"))
    permissions = SpaceGrantStore(db_uri)
    accounts = None
    if request.param == "accounts":
        from zof_neutral.server.accounts_store import SqlAlchemyAccountStore
        from zof_neutral.server.auth import create_auth_provider
        from zof_neutral.server.passwords import hash_password

        for name, value in {
            "AUTH_PROVIDER": "accounts",
            "ACCOUNTS_COOKIE_SECRET": "ab" * 32,
            "ACCOUNTS_BASE_URL": SITE,
            "ACCOUNTS_INIT_ADMIN_USERNAME": OWNER,
            "ACCOUNTS_INIT_ADMIN_PASSWORD": PASSWORD,
            "ADMIN_CREDENTIALS_PATH": str(tmp_path / "admin-creds"),
            "ACCOUNTS_AUTO_OPEN": "0",
        }.items():
            monkeypatch.setenv(f"ZOF_NEUTRAL_{name}", value)
        monkeypatch.delenv("ZOF_NEUTRAL_OIDC_ISSUER", raising=False)
        auth = create_auth_provider()
        accounts = SqlAlchemyAccountStore(db_uri)
        accounts.create_user_with_password(OWNER, hash_password(PASSWORD), is_admin=True)
        accounts.create_user_with_password(FRIEND, hash_password(PASSWORD))
    else:
        auth = UnifiedAuthProvider(source="oidc", oidc_config=make_oidc_config())
        for user in (OWNER, FRIEND):
            permissions.ensure_user(user, is_admin=user == OWNER)
    app = _app(db_uri, tmp_path, auth, permissions, accounts, features)
    transport = httpx.ASGITransport(app=app)
    # The lifespan registers the built-in agents that automations run.
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://test") as client,
    ):
        if accounts is not None:
            login = {"username": OWNER, "password": PASSWORD}
            answer = await client.post("/auth/login", json={**login, "issue_refresh": True})
            token = answer.json().get("token")
            client.cookies.clear()
            answer = await client.post("/auth/login", json=login)
            assert answer.status_code == 200, answer.text
            browser = client.cookies[auth.session_cookie_name]
            client.cookies.clear()
        else:
            config = make_oidc_config()

            def minted(**claims: bool) -> str:
                return mint_session_cookie(
                    user_id=OWNER,
                    cookie_secret=config.cookie_secret,
                    ttl_hours=1,
                    provider="github",
                    **claims,
                )

            browser, token = minted(browser_session=True), minted()
        signed_in = _cookie(auth, browser)
        bearer = {"Authorization": f"Bearer {token}"}
        # The token is a valid sign-in: what it may not do below is not for lack of one.
        for headers in (signed_in, bearer):
            assert (await client.get("/v1/sharing", headers=headers)).status_code == 200
        yield Server(client, permissions, signed_in, bearer)


async def _session(server: Server) -> str:
    created = await server.client.post(
        "/v1/sessions",
        headers=server.person,
        data={"metadata": json.dumps({"title": "Room"})},
        files={
            "bundle": (
                "agent.tar.gz",
                build_agent_bundle(
                    "person-decides",
                    executor={"type": "zof-neutral", "config": {"harness": "claude-native"}},
                ),
                "application/gzip",
            )
        },
    )
    assert created.status_code == 201, created.text
    return created.json()["session_id"]


def _grant(user: str, level: int) -> dict[str, Any]:
    return {"user_id": user, "level": level}


async def test_server_sharing_settings_need_a_person(server):
    before = (await server.client.get("/v1/sharing", headers=server.person)).json()
    for body in (
        {"sharing_mode": "on"},
        {"public_sharing": True},
        {"public_sharing_max_level": "edit"},
        {"default_public_sessions": "all"},
        {"sibling_session_destinations": "all"},
    ):
        await server.refuses("PUT", "/v1/sharing", "/settings/sharing", body)
    # The rooms switch shares this route, so a token is refused before its value is read.
    for rooms in (False, True):
        await server.refuses("PUT", "/v1/sharing", "/settings/sharing", {"rooms": rooms})
    assert (await server.client.get("/v1/sharing", headers=server.token)).json() == before
    changed = await server.client.put(
        "/v1/sharing", headers=server.person, json={"sharing_mode": "read_only"}
    )
    assert changed.status_code == 200, changed.text


async def test_giving_or_raising_session_access_needs_a_person(server):
    sid = await _session(server)
    path, page = f"/v1/sessions/{sid}/permissions", f"/c/{sid}"
    for user in (FRIEND, "__public__"):
        await server.refuses("PUT", path, page, _grant(user, LEVEL_READ))
        assert server.permissions.get(user, sid) is None
    shared = await server.client.put(path, headers=server.person, json=_grant(FRIEND, LEVEL_EDIT))
    assert shared.status_code == 200, shared.text
    await server.refuses("PUT", path, page, _grant(FRIEND, LEVEL_MANAGE))
    await server.refuses(
        "PUT", path, page, {**_grant(FRIEND, LEVEL_MANAGE), "ensure_minimum": True}
    )
    assert server.permissions.get(FRIEND, sid).level == LEVEL_EDIT


async def test_a_token_may_lower_and_remove_session_access(server, monkeypatch):
    sid = await _session(server)
    path = f"/v1/sessions/{sid}/permissions"
    server.permissions.grant(FRIEND, sid, LEVEL_MANAGE)
    kept = await server.client.put(
        path, headers=server.token, json={**_grant(FRIEND, LEVEL_READ), "ensure_minimum": True}
    )
    assert (kept.status_code, kept.json()["level"]) == (200, LEVEL_MANAGE), kept.text
    lowered = await server.client.put(path, headers=server.token, json=_grant(FRIEND, LEVEL_READ))
    assert (lowered.status_code, lowered.json()["level"]) == (200, LEVEL_READ), lowered.text
    assert server.permissions.get(FRIEND, sid).level == LEVEL_READ
    removed = await server.client.delete(f"{path}/{FRIEND}", headers=server.token)
    assert removed.status_code == 204, removed.text

    # Access someone removed while a token was lowering it stays removed.
    server.permissions.grant(FRIEND, sid, LEVEL_EDIT)
    lower = type(server.permissions).lower_grant

    def removed_first(self, user, session, level):
        self.revoke(user, session)
        return lower(self, user, session, level)

    monkeypatch.setattr(type(server.permissions), "lower_grant", removed_first)
    late = await server.client.put(path, headers=server.token, json=_grant(FRIEND, LEVEL_READ))
    assert late.status_code == 403, late.text
    assert server.permissions.get(FRIEND, sid) is None


async def test_opening_workspace_files_to_viewers_needs_a_person(server):
    sid = await _session(server)
    path = f"/v1/sessions/{sid}"
    server.permissions.grant(FRIEND, sid, LEVEL_READ)
    token = {"token": server.token}
    await server.refuses("PATCH", path, f"/c/{sid}", {"share_workspace_files": True}, token)
    opened = await server.client.patch(
        path, headers=server.person, json={"share_workspace_files": True}
    )
    assert opened.status_code == 200, opened.text
    closed = await server.client.patch(
        path, headers=server.token, json={"share_workspace_files": False}
    )
    assert (closed.status_code, closed.json()["share_workspace_files"]) == (200, False)


async def _automation(server: Server) -> str:
    answer = await server.client.post(
        "/v1/scheduled-tasks",
        headers=server.person,
        json=_create_body(host_id=None, workspace=None),
    )
    assert answer.status_code == 200, answer.text
    return answer.json()["id"]


async def test_sharing_an_automation_needs_a_person(server, db_uri):
    from zof_neutral.stores.host_store import HostStore

    first, second = "1" * 32, "2" * 32
    for host in (first, second):
        HostStore(db_uri).upsert_on_connect(host, f"host-{host[0]}", OWNER)
    task = await _automation(server)
    path, page = f"/v1/scheduled-tasks/{task}/permissions", f"/tasks/{task}"
    await server.refuses("PUT", path, page, _grant(FRIEND, LEVEL_READ))
    assert server.permissions.list_for_scheduled_task(task) == ([], None)
    # Until someone shares it, a token may still change where it runs.
    edit = f"/v1/scheduled-tasks/{task}"
    moved = await server.client.patch(edit, headers=server.token, json={"host_id": first})
    assert moved.status_code == 200, moved.text
    shared = await server.client.put(path, headers=server.person, json=_grant(FRIEND, LEVEL_READ))
    assert shared.status_code == 200, shared.text
    moved = await server.client.patch(edit, headers=server.token, json={"host_id": second})
    assert moved.status_code == 403, moved.text
    assert moved.json()["error"]["message"] == (
        f"To change where a shared automation runs{IN_BROWSER} {SITE}{page}"
    )
    for body in ({"host_id": first, "name": "Renamed"}, {"prompt": "sort the queue"}):
        edited = await server.client.patch(edit, headers=server.token, json=body)
        assert edited.status_code == 200, edited.text
    moved = await server.client.patch(edit, headers=server.person, json={"host_id": second})
    assert moved.status_code == 200, moved.text
    removed = await server.client.delete(f"{path}/{FRIEND}", headers=server.token)
    assert removed.status_code == 204, removed.text


async def test_sharing_a_workflow_needs_a_person(server):
    saved = await server.client.post(
        "/v1/workflows",
        headers=server.token,
        json={
            "name": "Release",
            "description": "Build.",
            "steps": [{"id": "build", "name": "Build"}],
        },
    )
    assert saved.status_code == 200, saved.text
    workflow = saved.json()["id"]
    path = f"/v1/workflows/{workflow}/permissions"
    body = _grant(FRIEND, LEVEL_READ)
    await server.refuses("PUT", path, f"/workflows/{workflow}", body)
    shared = await server.client.put(path, headers=server.person, json=body)
    assert shared.status_code == 200, shared.text
    removed = await server.client.delete(f"{path}/{FRIEND}", headers=server.token)
    assert removed.status_code == 204, removed.text


async def test_giving_or_raising_space_access_needs_a_person(server):
    created = await server.client.post("/v1/spaces", headers=server.token, json={"name": "Board"})
    assert created.status_code == 201, created.text
    space = created.json()["id"]
    path, page = f"/v1/spaces/{space}/permissions", f"/space/{space}"
    await server.refuses("PUT", path, page, _grant(FRIEND, LEVEL_READ))
    shared = await server.client.put(path, headers=server.person, json=_grant(FRIEND, LEVEL_EDIT))
    assert shared.status_code == 200, shared.text
    await server.refuses("PUT", path, page, _grant(FRIEND, LEVEL_MANAGE))
    assert server.permissions.resolve_space_access([FRIEND], space) == LEVEL_EDIT
    lowered = await server.client.put(path, headers=server.token, json=_grant(FRIEND, LEVEL_READ))
    assert lowered.status_code == 200, lowered.text
    removed = await server.client.delete(f"{path}/{FRIEND}", headers=server.token)
    assert removed.status_code == 204, removed.text


async def _project(server: Server, db_uri: str, name: str) -> str:
    from zof_neutral.factory.project_settings import SqlAlchemyFactorySettingsStore

    created = await server.client.post(
        "/v1/projects",
        headers=server.token,
        json={"name": name, "config": {"host_type": "managed"}},
    )
    assert created.status_code == 200, created.text
    project = created.json()["id"]
    SqlAlchemyFactorySettingsStore(db_uri).update(
        project, actor_user_id=OWNER, changes={"enabled": True}
    )
    return project


@pytest.mark.parametrize("features", ["factory"])
async def test_sharing_a_project_needs_a_person(server, db_uri):
    project = await _project(server, db_uri, "My board")
    base, page = f"/v1/projects/{project}/factory", "/projects/My%20board"
    share = f"{base}/shares/{FRIEND}"
    runner = {**server.person, RUNNER_TUNNEL_TOKEN_HEADER: "a-runner-token"}
    programs = {"token": server.token, "runner": runner}
    await server.refuses("PUT", share, page, {"level": "viewer"}, programs)
    shared = await server.client.put(share, headers=server.person, json={"level": "editor"})
    assert shared.status_code == 200, shared.text
    await server.refuses("PUT", share, page, {"level": "manager"}, programs)
    # Turning it on brings back its shares, and a board reader is another project's people.
    await server.refuses("PUT", base, page, {"enabled": True}, programs)
    await server.refuses("PATCH", f"{base}/settings", page, {"board_readers": [project]}, programs)
    assert (await server.client.delete(share, headers=server.token)).status_code == 204


@pytest.mark.parametrize("features", ["factory,automations_v2"])
async def test_moving_work_into_a_shared_project_needs_a_person(server, db_uri):
    project = await _project(server, db_uri, "Shared")
    sid = _session_with_history(db_uri, OWNER, host_id=None, workspace=None)
    task = await _automation(server)
    moves = [f"/v1/sessions/{sid}", f"/v1/scheduled-tasks/{task}"]
    body, out, token = {"project_id": project}, {"project_id": ""}, {"token": server.token}

    # Until someone shares the project, only its owner sees what is in it.
    moved = await server.client.patch(moves[0], headers=server.token, json=body)
    assert moved.status_code == 200, moved.text
    moved = await server.client.patch(moves[0], headers=server.token, json=out)
    assert moved.status_code == 200, moved.text

    shared = await server.client.put(
        f"/v1/projects/{project}/factory/shares/{FRIEND}",
        headers=server.person,
        json={"level": "viewer"},
    )
    assert shared.status_code == 200, shared.text
    copied = _create_body(host_id=None, workspace=None, source_session_id=sid, project_id=project)
    for path in moves:
        await server.refuses("PATCH", path, "/projects/Shared", body, token)
    copy = await server.client.post("/v1/scheduled-tasks", headers=server.token, json=copied)
    assert (copy.status_code, copy.json()["error"]["message"]) == (
        403,
        f"To move this session's history into a shared project{IN_BROWSER} {SITE}/projects/Shared",
    )
    await server.refuses(
        "POST", "/v1/imports", "/projects/Shared", {**IMPORTED, "project_id": project}, token
    )
    # Nesting under a session that is in the project would move it there too.
    inside, outside = await _session(server), await _session(server)
    filed = await server.client.patch(f"/v1/sessions/{inside}", headers=server.person, json=body)
    assert filed.status_code == 200, filed.text
    nest, under = f"/v1/sessions/{outside}", {"nest_source_id": inside}
    await server.refuses("PATCH", nest, "/projects/Shared", under, token)
    nested = await server.client.patch(nest, headers=server.person, json=under)
    assert nested.status_code == 200, nested.text
    for path in moves:
        moved = await server.client.patch(path, headers=server.person, json=body)
        assert moved.status_code == 200, moved.text
        # It is there already, so a token may save it again.
        again = await server.client.patch(path, headers=server.token, json=body)
        assert again.status_code == 200, again.text


async def test_room_decisions_need_a_person(server, monkeypatch):
    from zof_neutral.server.neutral_room_land import RoomLand

    reached: list[str] = []

    def stop(name: str) -> Any:
        async def reach(*args: Any, **kwargs: Any) -> Any:
            reached.append(name)
            return SimpleNamespace(land_id="a" * 32, started_at="2026-12-15T10:00:00Z")

        return reach

    async def add(*args: Any, **kwargs: Any) -> RoomAgent:
        reached.append("agent")
        return RoomAgent("codex", "codex-native", OWNER, None)

    async def draft(*args: Any, **kwargs: Any) -> dict[str, Any]:
        reached.append("draft")
        return {"brief": "Keep going.", "chars": 11, "tokens": 3}

    monkeypatch.setattr(RoomLand, "start", stop("land"))
    monkeypatch.setattr(RoomService, "add", add)
    monkeypatch.setattr(RoomService, "start_handoff", add)
    monkeypatch.setattr("zof_neutral.server.routes.sessions.routes_room.handoff_draft", draft)
    monkeypatch.setattr(RoomService, "update_settings", AsyncMock(side_effect=stop("settings")))
    sid = await _session(server)
    base, page = f"/v1/sessions/{sid}", f"/c/{sid}"
    decisions = [
        ("POST", f"{base}/land", None),
        ("POST", f"{base}/land", {"confirm": "ok-1"}),
        ("POST", f"{base}/agents/codex/handoff", HANDOFF),
        ("GET", f"{base}/agents/codex/handoff", None),
        ("POST", f"{base}/agents", {"harness": "codex-native"}),
        ("PATCH", f"{base}/room-settings", {"push": True}),
        ("PATCH", f"{base}/room-settings", {"push": False}),
    ]
    for method, path, body in decisions:
        await server.refuses(method, path, page, body)
    assert reached == []
    for method, path, body in decisions[:5]:
        answer = await server.client.request(method, path, headers=server.person, json=body)
        assert answer.status_code < 300, answer.text
    assert reached == ["land", "land", "agent", "draft", "agent"]


async def test_a_token_in_the_cookie_is_not_a_browser_session(server):
    # An app or a sign-in link can set the cookie without a browser sign-in behind it.
    name = server.person["Cookie"].split("=", 1)[0]
    cookie = {"Cookie": f"{name}={server.token['Authorization'].removeprefix('Bearer ')}"}
    answer = await server.client.put("/v1/sharing", headers=cookie, json={"sharing_mode": "on"})
    assert answer.status_code == 403, answer.text


@pytest.mark.parametrize("local", [True, False], ids=["one person", "behind a proxy"])
async def test_without_sign_in_only_an_agents_request_is_refused(
    runtime_init, db_uri, tmp_path, monkeypatch, local
):
    monkeypatch.setenv("ZOF_NEUTRAL_DATA_DIR", str(tmp_path / ".zof-neutral"))
    permissions = SpaceGrantStore(db_uri)
    user = "local" if local else OWNER
    for person in (user, FRIEND):
        permissions.ensure_user(person, is_admin=person == user)
    auth = UnifiedAuthProvider(source="header", local_single_user=local)
    transport = httpx.ASGITransport(app=_app(db_uri, tmp_path, auth, permissions))
    headers = {} if local else {"X-Forwarded-Email": OWNER}
    # Nothing else it sends makes an agent's request a person's.
    runner = {
        **headers,
        RUNNER_TUNNEL_TOKEN_HEADER: "a-runner-token",
        "Cookie": "ap_session=anything",
        "Origin": "http://test",
        "Sec-Fetch-Site": "same-origin",
    }
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        sid = await _session(Server(client, permissions, headers, headers))
        base, page = f"/v1/sessions/{sid}", f"http://test/c/{sid}"
        decisions = [
            ("PUT", "/v1/sharing", {"sharing_mode": "on"}, "http://test/settings/sharing"),
            ("PUT", f"{base}/permissions", _grant(FRIEND, LEVEL_EDIT), page),
            ("PATCH", base, {"share_workspace_files": True}, page),
            ("PATCH", f"{base}/room-settings", {"push": True}, page),
        ]
        for method, path, body, where in decisions:
            refused = await client.request(method, path, headers=runner, json=body)
            assert refused.status_code == 403, refused.text
            assert refused.json()["error"]["message"].endswith(f", open {where} in your browser")
            answer = await client.request(method, path, headers=headers, json=body)
            assert answer.status_code == 200, answer.text
        for path in (f"{base}/land", f"{base}/agents/codex/handoff"):
            refused = await client.post(
                path, headers=runner, json=HANDOFF if "agents" in path else None
            )
            assert refused.status_code == 403, refused.text
        lowered = await client.put(
            f"{base}/permissions", headers=runner, json=_grant(FRIEND, LEVEL_READ)
        )
        assert lowered.status_code == 200, lowered.text


async def test_behind_a_proxy_an_agent_cant_import_into_its_shared_project(
    runtime_init, db_uri, tmp_path, monkeypatch
):
    from zof_neutral.runtime import get_conversation_store

    monkeypatch.setenv("ZOF_NEUTRAL_DATA_DIR", str(tmp_path / ".zof-neutral"))
    permissions = SpaceGrantStore(db_uri)
    for user in (OWNER, FRIEND):
        permissions.ensure_user(user, is_admin=user == OWNER)
    auth = UnifiedAuthProvider(source="header")
    app = _app(db_uri, tmp_path, auth, permissions, features="factory,automations_v2")
    person = {"X-Forwarded-Email": OWNER}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client,
    ):
        server = Server(client, permissions, person, person)
        project, sid = await _project(server, db_uri, "Shared"), await _session(server)
        shared = await client.put(
            f"/v1/projects/{project}/factory/shares/{FRIEND}",
            headers=person,
            json={"level": "viewer"},
        )
        assert shared.status_code == 200, shared.text
        moved = await client.patch(
            f"/v1/sessions/{sid}", headers=person, json={"project_id": project}
        )
        assert moved.status_code == 200, moved.text
        # A verified agent, whose imports go to its own session's project.
        runner_token = "a-runner-token"
        get_conversation_store().set_runner_id(sid, token_bound_runner_id(runner_token))
        agent = {
            **person,
            ORCHESTRATION_SOURCE_HEADER: sid,
            RUNNER_TUNNEL_TOKEN_HEADER: runner_token,
        }
        refused = await client.post("/v1/imports", headers=agent, json=IMPORTED)
        assert refused.status_code == 403, refused.text
        assert refused.json()["error"]["message"] == (
            "To import a session into a shared project, "
            "open http://test/projects/Shared in your browser"
        )
        imported = await client.post(
            "/v1/imports", headers=person, json={**IMPORTED, "project_id": project}
        )
        assert imported.status_code == 201, imported.text


async def test_an_automation_that_asks_for_less_needs_a_person(server):
    body = {**_create_body(host_id=None, workspace=None), "permission_mode": "bypassPermissions"}
    # An agent's own tool never reaches these routes.
    token = {"token": server.token}
    await server.refuses("POST", "/v1/scheduled-tasks", "/", body, token)
    task = await _automation(server)
    edit = f"/v1/scheduled-tasks/{task}"
    await server.refuses("PATCH", edit, "/", {"permission_mode": "bypassPermissions"}, token)
    stricter = await server.client.patch(
        edit, headers=server.token, json={"permission_mode": "plan"}
    )
    assert stricter.status_code != 403, stricter.text
