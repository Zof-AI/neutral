"""An admin connects a workspace to Zof (enrollment or a connect intent), then a status read."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from tests.server.test_credential_store import _FakeCipher
from zof_neutral.errors import ZofNeutralError
from zof_neutral.server import zof_connect, zof_repository_binding, zof_status
from zof_neutral.server import zof_instance_credential as instance
from zof_neutral.server.routes.zof_connect import COOKIE, create_zof_connect_router
from zof_neutral.server.zof_instance_credential import (
    InstanceCredentialStore,
    control_plane_bearer,
)
from zof_neutral.stores.credential_store.secret_cipher import (
    CREDENTIAL_CIPHER_ENV_VAR,
    CREDENTIAL_KMS_KEY_ENV_VAR,
)

CP = "https://cp.example.test"
CONSOLE = "https://console.example.test"
PUBLIC = "https://neutral.example.test"
ORIGIN = {"Origin": PUBLIC, "Content-Type": "application/json"}
ISSUED = "zni_" + "a1B-" * 10 + "c3D"
EARLIER = "zni_" + "x9Y8" * 10 + "z7W"
SHARED = "shared-control-plane-token"
NONCE = "n" * 22
CODE = "c" * 43
CREATED = {
    "nonce": NONCE,
    "console_url": f"{CONSOLE}/connect/neutral?enrollment={NONCE}",
    # Filled in when served: past the 10 minutes Neutral keeps a connect open, within the hour.
    "expires_at": "SOON",
}
STATUS = {"schema_version": 1, "workspace_id": "0", "company_id": "company-a"}
ENROLLED = {
    "schema_version": 1,
    "instance_id": "instance-1",
    "credential_id": "credential-1",
    "credential": ISSUED,
    "workspace": {
        "schema_version": 1,
        "workspace_id": "0",
        "company_id": "company-a",
        "company_name": "Example Co",
        "connected_at": "2026-12-01T00:00:00Z",
    },
}

type Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in (
        "ZOF_CONTROL_PLANE_TOKEN",
        "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL",
        CREDENTIAL_CIPHER_ENV_VAR,
        CREDENTIAL_KMS_KEY_ENV_VAR,
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", CP)
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", CONSOLE)
    monkeypatch.setenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", PUBLIC)
    monkeypatch.setenv("ZOF_NEUTRAL_WS_ALLOWED_ORIGINS", PUBLIC)
    zof_status.clear_cache()
    zof_repository_binding.clear_cache()
    zof_connect.clear_pending()
    instance.configure(None)
    yield
    instance.configure(None)
    zof_connect.clear_pending()


class ControlPlane:
    """A mock Control Plane: answers by route, records every request."""

    def __init__(self, routes: dict[str, Handler]) -> None:
        self.routes = routes
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        for pattern, handle in self.routes.items():
            if re.fullmatch(pattern, request.url.path):
                return handle(request)
        return httpx.Response(404, json={"code": "not_found"})

    def bodies(self, pattern: str) -> list[dict[str, object]]:
        return [
            json.loads(request.content)
            for request in self.seen
            if re.fullmatch(pattern, request.url.path)
        ]

    def paths(self) -> list[str]:
        return [request.url.path for request in self.seen]


def reply(status: int, payload: object = None, headers: dict[str, str] | None = None) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        body = payload
        # Stamped per request: a module-level time goes stale in a long test run.
        if isinstance(body, dict) and body.get("expires_at") == "SOON":
            soon = datetime.now(UTC) + timedelta(minutes=30)
            body = {**body, "expires_at": soon.isoformat()}
        return httpx.Response(status, json=body, headers=headers)

    return handle


def enrollment_cp(**overrides: Handler) -> ControlPlane:
    routes: dict[str, Handler] = {
        "/internal/neutral/enrollments": reply(201, CREATED),
        r"/internal/neutral/enrollments/[^/]+/complete": reply(201, ENROLLED),
        "/internal/neutral/workspaces/0": reply(200, STATUS),
    }
    routes.update(overrides)
    return ControlPlane(routes)


def intent_cp(**overrides: Handler) -> ControlPlane:
    routes: dict[str, Handler] = {
        "/internal/neutral/workspaces/0/connect-intents": reply(
            201, {**CREATED, "console_url": f"{CONSOLE}/connect/neutral?nonce={NONCE}"}
        ),
        r"/internal/neutral/connect-intents/[^/]+/complete": reply(201, STATUS),
        "/internal/neutral/workspaces/0": reply(200, STATUS),
    }
    routes.update(overrides)
    return ControlPlane(routes)


class _Member:
    def get_user_id(self, request: Request) -> str:
        return "member"


class _NoAdmins:
    def is_admin(self, user_id: str) -> bool:
        return False


def client(cp: ControlPlane, *, member: bool = False) -> TestClient:
    app = FastAPI()

    @app.exception_handler(ZofNeutralError)
    async def refused(_request: Request, error: ZofNeutralError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"code": "refused"})

    app.state.base_path = ""
    app.include_router(
        create_zof_connect_router(
            _Member() if member else None,  # type: ignore[arg-type]  # a stand-in provider
            _NoAdmins() if member else None,  # type: ignore[arg-type]  # a stand-in store
            transport=httpx.MockTransport(cp),
        )
    )
    return TestClient(app, base_url=PUBLIC, follow_redirects=False)


@pytest.fixture
def stored(db_uri: str) -> InstanceCredentialStore:
    store = InstanceCredentialStore(db_uri, _FakeCipher("test-key"))
    instance.configure(store)
    return store


def start(http: TestClient) -> httpx.Response:
    return http.post("/v1/zof/connect", json={}, headers=ORIGIN)


def back(http: TestClient, code: str = CODE, state_hint: str = NONCE) -> httpx.Response:
    return http.get("/v1/zof/connect/callback", params={"code": code, "state_hint": state_hint})


def result(answer: httpx.Response) -> str:
    assert answer.status_code == 303
    location = answer.headers["location"]
    assert location.startswith("/tests?")
    return parse_qs(urlsplit(location).query)["zof_connect"][0]


# Flow A: enrollment with PKCE


def test_enrollment_sends_an_s256_challenge_and_keeps_the_verifier(
    stored: InstanceCredentialStore,
) -> None:
    cp = enrollment_cp()
    http = client(cp)
    answer = start(http)
    assert answer.status_code == 200
    assert answer.json()["console_url"] == CREATED["console_url"]
    assert answer.json()["expires_in"] in (599, 600)
    assert COOKIE in answer.cookies
    (request,) = [r for r in cp.seen if r.url.path == "/internal/neutral/enrollments"]
    assert "Authorization" not in request.headers
    body = json.loads(request.content)
    assert body == {
        "schema_version": 1,
        "label": "neutral.example.test",
        "return_url": f"{PUBLIC}/v1/zof/connect/callback",
        "workspace_id": "0",
        "workspace_name": "Default workspace",
        "initiator": "local",
        "code_challenge": body["code_challenge"],
        "code_challenge_method": "S256",
    }
    assert re.fullmatch(r"[A-Za-z0-9_-]{43}", body["code_challenge"])
    assert "verifier" not in answer.text

    assert result(back(http)) == "connected"
    (finish,) = cp.bodies(r"/internal/neutral/enrollments/[^/]+/complete")
    verifier = finish["code_verifier"]
    assert isinstance(verifier, str)
    assert re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert digest.decode() == body["code_challenge"]
    assert finish["code"] == CODE
    assert stored.load() == ISSUED
    status = [r for r in cp.seen if r.url.path == "/internal/neutral/workspaces/0"]
    assert status[-1].headers["Authorization"] == f"Bearer {ISSUED}"


def test_the_credential_never_reaches_the_browser_or_the_logs(
    stored: InstanceCredentialStore, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    http = client(enrollment_cp())
    started = start(http)
    finished = back(http)
    for answer in (started, finished):
        assert ISSUED not in answer.text
        assert ISSUED not in str(answer.headers)
        assert CODE not in answer.headers.get("location", "")
    assert ISSUED not in caplog.text


def test_a_missing_cipher_refuses_before_any_control_plane_call() -> None:
    cp = enrollment_cp()
    answer = start(client(cp))
    assert answer.status_code == 503
    assert answer.json()["code"] == "credential_store_not_configured"
    assert cp.seen == []


@pytest.mark.parametrize(
    "handler",
    [
        reply(404, {"code": "not_found"}),
        reply(503, {"code": "not_configured"}),
        reply(500, {"detail": "boom"}),
        reply(201, {"nonce": NONCE}),
        reply(201, {**CREATED, "console_url": "https://elsewhere.example.test/connect"}),
        reply(201, {**CREATED, "console_url": "https://user@console.example.test/x"}),
        reply(201, {**CREATED, "expires_at": "2000-01-01T00:00:00Z"}),
        reply(201, {**CREATED, "expires_at": "2999-01-01T00:00:00Z"}),
        reply(201, {**CREATED, "expires_at": "2999-01-01T00:00:00"}),
        reply(201, {**CREATED, "nonce": "short"}),
        lambda request: httpx.Response(201, content=b"not json"),
    ],
)
def test_any_other_start_answer_is_couldnt_connect(
    stored: InstanceCredentialStore, handler: Handler
) -> None:
    http = client(enrollment_cp(**{"/internal/neutral/enrollments": handler}))
    answer = start(http)
    assert answer.status_code in (409, 503)
    assert "console_url" not in answer.json()
    assert http.get("/v1/zof/connect").json() == {
        "pending": False,
        "console_url": None,
        "expires_in": None,
    }


def test_rate_limited_start_carries_retry_after(stored: InstanceCredentialStore) -> None:
    handler = reply(429, {"code": "rate_limited"}, {"Retry-After": "30"})
    answer = start(client(enrollment_cp(**{"/internal/neutral/enrollments": handler})))
    assert answer.status_code == 503
    assert answer.json()["code"] == "rate_limited"
    assert answer.headers["Retry-After"] == "30"


def test_a_timeout_is_couldnt_connect(stored: InstanceCredentialStore) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    answer = start(client(enrollment_cp(**{"/internal/neutral/enrollments": slow})))
    assert answer.status_code == 503
    assert answer.json()["code"] == "timeout"


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (409, {"code": "invalid_code"}),
        (410, {"code": "intent_expired"}),
        (503, {"code": "unavailable"}),
        (201, {**ENROLLED, "credential": "not-a-credential"}),
        (201, {**ENROLLED, "workspace": {**ENROLLED["workspace"], "workspace_id": "9"}}),
        (201, {**ENROLLED, "schema_version": 2}),
        (200, {**ENROLLED, "credential": None}),
    ],
)
def test_a_failed_or_replayed_enrollment_is_never_connected(
    stored: InstanceCredentialStore, status: int, payload: object
) -> None:
    route = r"/internal/neutral/enrollments/[^/]+/complete"
    http = client(enrollment_cp(**{route: reply(status, payload)}))
    start(http)
    assert result(back(http)) == "couldnt_connect"
    assert stored.load() is None


def test_a_replay_stores_the_new_credential_over_the_old_one(
    stored: InstanceCredentialStore,
) -> None:
    # A replay with the right code and verifier reissues and revokes the earlier credential.
    route = r"/internal/neutral/enrollments/[^/]+/complete"
    http = client(enrollment_cp(**{route: reply(200, ENROLLED)}))
    start(http)
    stored.save(EARLIER)
    assert result(back(http)) == "connected"
    assert stored.load() == ISSUED


def test_a_replay_counts_when_the_credential_is_already_stored(
    stored: InstanceCredentialStore,
) -> None:
    route = r"/internal/neutral/enrollments/[^/]+/complete"
    http = client(enrollment_cp(**{route: reply(200, {**ENROLLED, "credential": None})}))
    start(http)
    stored.save(ISSUED)
    instance.configure(stored)
    assert result(back(http)) == "connected"


@pytest.mark.parametrize(
    "handler",
    [
        reply(404, {"code": "workspace_not_bound"}),
        reply(503, {"code": "unavailable"}),
        reply(200, {**STATUS, "workspace_id": "9"}),
    ],
)
def test_connected_needs_a_valid_status_read(
    stored: InstanceCredentialStore, handler: Handler
) -> None:
    http = client(enrollment_cp(**{"/internal/neutral/workspaces/0": handler}))
    start(http)
    assert result(back(http)) == "couldnt_connect"


# The callback binding


def test_a_wrong_state_hint_never_calls_the_control_plane(
    stored: InstanceCredentialStore,
) -> None:
    cp = enrollment_cp()
    http = client(cp)
    start(http)
    calls = len(cp.seen)
    assert result(back(http, state_hint="x" * 22)) == "couldnt_connect"
    assert result(back(http, state_hint="é")) == "couldnt_connect"
    assert len(cp.seen) == calls


def test_another_browser_cannot_finish_the_connect(stored: InstanceCredentialStore) -> None:
    cp = enrollment_cp()
    http = client(cp)
    start(http)
    calls = len(cp.seen)
    http.cookies.clear()
    assert result(back(http)) == "couldnt_connect"
    assert len(cp.seen) == calls


def test_the_callback_is_single_use(stored: InstanceCredentialStore) -> None:
    cp = enrollment_cp()
    http = client(cp)
    start(http)
    cookie = http.cookies.get(COOKIE)
    assert result(back(http)) == "connected"
    http.cookies.set(COOKIE, cookie or "")
    assert result(back(http)) == "couldnt_connect"
    assert len(cp.bodies(r"/internal/neutral/enrollments/[^/]+/complete")) == 1


def test_an_expired_connect_is_couldnt_connect(
    stored: InstanceCredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    http = client(enrollment_cp())
    start(http)
    later = zof_connect.time.time() + 601
    monkeypatch.setattr("zof_neutral.server.routes.zof_connect.time.time", lambda: later)
    assert result(back(http)) == "couldnt_connect"


def test_a_denied_approval_without_a_code_is_couldnt_connect(
    stored: InstanceCredentialStore,
) -> None:
    cp = enrollment_cp()
    http = client(cp)
    start(http)
    assert result(back(http, code="")) == "couldnt_connect"
    assert cp.bodies(r"/internal/neutral/enrollments/[^/]+/complete") == []


def test_cancel_clears_the_pending_connect(stored: InstanceCredentialStore) -> None:
    cp = enrollment_cp()
    http = client(cp)
    start(http)
    pending = http.get("/v1/zof/connect").json()
    assert pending["pending"] is True
    assert pending["console_url"] == CREATED["console_url"]
    cookie = http.cookies.get(COOKIE)
    assert http.post("/v1/zof/connect/cancel", json={}, headers=ORIGIN).json()["pending"] is False
    http.cookies.set(COOKIE, cookie or "")
    assert http.get("/v1/zof/connect").json()["pending"] is False
    assert result(back(http)) == "couldnt_connect"


def test_a_cross_site_start_is_refused(stored: InstanceCredentialStore) -> None:
    cp = enrollment_cp()
    answer = client(cp).post(
        "/v1/zof/connect",
        json={},
        headers={"Origin": "https://attacker.example.test", "Content-Type": "application/json"},
    )
    assert answer.status_code == 403
    assert cp.seen == []


def test_a_member_cannot_connect(
    stored: InstanceCredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("zof_neutral.server.routes.zof_connect.single_user_server", lambda: False)
    cp = enrollment_cp()
    http = client(cp, member=True)
    assert start(http).status_code == 403
    assert http.get("/v1/zof/connect").status_code == 403
    assert result(back(http)) == "couldnt_connect"
    assert cp.seen == []


# Flow B: a server that already holds a credential


@pytest.mark.parametrize("credential", ["stored", "shared"])
def test_a_server_with_a_credential_asks_for_a_connect_intent(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, credential: str
) -> None:
    if credential == "stored":
        store = InstanceCredentialStore(db_uri, _FakeCipher("test-key"))
        store.save(EARLIER)
        instance.configure(store)
        bearer = EARLIER
    else:
        monkeypatch.setenv("ZOF_CONTROL_PLANE_TOKEN", SHARED)
        bearer = SHARED
    cp = intent_cp()
    http = client(cp)
    answer = start(http)
    assert answer.status_code == 200
    assert answer.json()["console_url"] == f"{CONSOLE}/connect/neutral?nonce={NONCE}"
    (request,) = [r for r in cp.seen if r.url.path.endswith("/connect-intents")]
    assert request.headers["Authorization"] == f"Bearer {bearer}"
    assert json.loads(request.content) == {
        "workspace_name": "Default workspace",
        "initiator": "local",
        "return_url": f"{PUBLIC}/v1/zof/connect/callback",
    }
    assert result(back(http)) == "connected"
    assert cp.bodies(r"/internal/neutral/connect-intents/[^/]+/complete") == [{"code": CODE}]
    assert "/internal/neutral/enrollments" not in cp.paths()


def test_the_status_cache_is_cleared_after_a_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_TOKEN", SHARED)
    zof_status._cache[(CP, 0)] = (
        float("inf"),
        zof_status.ZofStatus(connected=False, state="not_connected"),
        None,
    )
    http = client(intent_cp())
    start(http)
    assert result(back(http)) == "connected"
    assert zof_status._cache[(CP, 0)][1].state == "connected"


def test_an_invalid_override_never_enrolls_a_second_server(
    stored: InstanceCredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", "wrong")
    cp = enrollment_cp()
    answer = start(client(cp))
    assert answer.json()["code"] == "instance_credential_override_invalid"
    assert cp.seen == []


@pytest.mark.parametrize(
    ("public", "callback"),
    [
        ("http://localhost:6767", "http://localhost:6767/v1/zof/connect/callback"),
        ("http://127.0.0.1:6767/", "http://127.0.0.1:6767/v1/zof/connect/callback"),
        ("http://[::1]:6767", "http://[::1]:6767/v1/zof/connect/callback"),
        ("http://neutral.example.test", None),
        ("http://localhost.example.test", None),
        ("https://user@neutral.example.test", None),
        ("", None),
    ],
)
def test_the_return_url_is_https_or_exact_loopback(public: str, callback: str | None) -> None:
    assert zof_connect.return_url(public, "") == callback


def test_no_public_url_refuses_the_start(
    stored: InstanceCredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", "http://neutral.example.test")
    cp = enrollment_cp()
    answer = start(client(cp))
    assert answer.json()["code"] == "return_url_not_configured"
    assert cp.seen == []


def test_no_control_plane_is_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZOF_CONTROL_PLANE_URL")
    answer = start(client(intent_cp()))
    assert answer.status_code == 503
    assert answer.json()["code"] == "not_configured"


async def test_the_bearer_is_the_issued_credential_after_enrollment(
    stored: InstanceCredentialStore,
) -> None:
    http = client(enrollment_cp())
    start(http)
    assert result(back(http)) == "connected"
    assert await control_plane_bearer() == ISSUED


def test_pkce_pair_matches_rfc_7636() -> None:
    verifier, challenge = zof_connect.pkce_pair()
    assert re.fullmatch(r"[A-Za-z0-9._~-]{43,128}", verifier)
    assert len(challenge) == 43
    digest = hashlib.sha256(verifier.encode()).digest()
    assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == challenge
