"""A person links their own Zof account: only their session's id, bound to their browser."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from zof_neutral.errors import ZofNeutralError
from zof_neutral.server import zof_instance_credential as instance
from zof_neutral.server import zof_member_link, zof_status, zof_test_availability
from zof_neutral.server.routes.zof_member_link import COOKIE, create_zof_member_link_router

CP = "https://cp.example.test"
CONSOLE = "https://console.example.test"
PUBLIC = "https://neutral.example.test"
ORIGIN = {"Origin": PUBLIC, "Content-Type": "application/json"}
CREDENTIAL = "zni_" + "a1B-" * 10 + "c3D"
NONCE = "n" * 22
CODE = "c" * 43
CREATED = {
    "nonce": NONCE,
    "console_url": f"{CONSOLE}/connect/neutral/link?nonce={NONCE}",
    # Filled in when served: a module-level time goes stale in a long test run.
    "expires_at": "SOON",
}
LINKED = {
    "schema_version": 1,
    "link_id": "6f2b8e4e-0c1d-4c55-9a43-2d1f0a7f3b11",
    "workspace_id": "0",
    "company_id": "company-a",
    "linked_at": "2026-12-21T00:00:00Z",
}
START = "/internal/neutral/workspaces/0/member-link-intents"
FINISH = r"/internal/neutral/member-link-intents/[^/]+/complete"

type Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("ZOF_CONTROL_PLANE_TOKEN", raising=False)
    monkeypatch.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", CREDENTIAL)
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", CP)
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", CONSOLE)
    monkeypatch.setenv("ZOF_NEUTRAL_ACCOUNTS_BASE_URL", PUBLIC)
    monkeypatch.setenv("ZOF_NEUTRAL_WS_ALLOWED_ORIGINS", PUBLIC)
    monkeypatch.setattr(instance, "_taken_env", None)
    zof_status.clear_cache()
    zof_test_availability.clear_cache()
    zof_member_link.clear_pending()
    yield
    zof_member_link.clear_pending()


class ControlPlane:
    def __init__(self, **overrides: Handler) -> None:
        self.routes: dict[str, Handler] = {
            START: reply(201, CREATED),
            FINISH: reply(201, LINKED),
            **overrides,
        }
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        for pattern, handle in self.routes.items():
            if re.fullmatch(pattern, request.url.path):
                return handle(request)
        return httpx.Response(404, json={"code": "not_found"})

    def bodies(self, pattern: str) -> list[dict[str, object]]:
        return [json.loads(r.content) for r in self.seen if re.fullmatch(pattern, r.url.path)]


def reply(status: int, payload: object = None, headers: dict[str, str] | None = None) -> Handler:
    def handle(request: httpx.Request) -> httpx.Response:
        body = payload
        if isinstance(body, dict) and body.get("expires_at") == "SOON":
            soon = datetime.now(UTC) + timedelta(minutes=30)
            body = {**body, "expires_at": soon.isoformat()}
        return httpx.Response(status, json=body, headers=headers)

    return handle


class _Person:
    """Signs in whoever the ``X-Test-User`` header names, as a session would."""

    def get_user_id(self, request: Request) -> str | None:
        return request.headers.get("X-Test-User")


def client(cp: ControlPlane, user: str | None = "member-1") -> TestClient:
    app = FastAPI()

    @app.exception_handler(ZofNeutralError)
    async def refused(_request: Request, error: ZofNeutralError) -> JSONResponse:
        return JSONResponse(status_code=error.http_status, content={"code": "refused"})

    app.state.base_path = ""
    app.include_router(
        create_zof_member_link_router(
            _Person(),  # type: ignore[arg-type]  # a stand-in provider
            transport=httpx.MockTransport(cp),
        )
    )
    http = TestClient(app, base_url=PUBLIC, follow_redirects=False)
    if user is not None:
        http.headers["X-Test-User"] = user
    return http


def start(http: TestClient, body: object | None = None) -> httpx.Response:
    return http.post("/v1/zof/link", json=body or {}, headers=ORIGIN)


def back(http: TestClient, code: str = CODE, state_hint: str = NONCE) -> httpx.Response:
    return http.get("/v1/zof/link/callback", params={"code": code, "state_hint": state_hint})


def result(answer: httpx.Response) -> str:
    assert answer.status_code == 303
    assert answer.headers["location"].startswith("/tests?")
    return parse_qs(urlsplit(answer.headers["location"]).query)["zof_link"][0]


def test_a_member_links_their_own_account() -> None:
    cp = ControlPlane()
    http = client(cp)
    answer = start(http)
    assert answer.status_code == 200
    assert answer.json()["console_url"] == CREATED["console_url"]
    [request] = [r for r in cp.seen if r.url.path == START]
    assert request.headers["Authorization"] == f"Bearer {CREDENTIAL}"
    assert json.loads(request.content) == {
        "neutral_user_id": "member-1",
        "neutral_user_label": "member-1",
        "return_url": f"{PUBLIC}/v1/zof/link/callback",
    }
    assert result(back(http)) == "linked"
    assert cp.bodies(FINISH) == [{"code": CODE, "neutral_user_id": "member-1"}]


def test_a_long_user_id_is_shortened_for_the_consent_page_label() -> None:
    cp = ControlPlane()
    user = "m" * 150 + "@example.test"
    assert start(client(cp, user)).status_code == 200
    [body] = cp.bodies(START)
    assert body["neutral_user_id"] == user
    label = body["neutral_user_label"]
    assert isinstance(label, str)
    assert len(label) == 100
    assert label.endswith("…")


def test_the_body_cannot_name_someone_else() -> None:
    cp = ControlPlane()
    http = client(cp)
    assert start(http, {"neutral_user_id": "admin"}).status_code == 422
    assert cp.seen == []


def test_another_person_cannot_finish_my_link() -> None:
    cp = ControlPlane()
    http = client(cp, "member-1")
    start(http)
    http.headers["X-Test-User"] = "member-2"
    assert result(back(http)) == "couldnt_link"
    assert cp.bodies(FINISH) == []


@pytest.mark.parametrize("hint", ["x" * 22, "é", ""])
def test_a_wrong_state_hint_never_calls_the_control_plane(hint: str) -> None:
    cp = ControlPlane()
    http = client(cp)
    start(http)
    assert result(back(http, state_hint=hint)) == "couldnt_link"
    assert cp.bodies(FINISH) == []


def test_another_browser_cannot_finish_the_link() -> None:
    cp = ControlPlane()
    http = client(cp)
    start(http)
    http.cookies.clear()
    assert result(back(http)) == "couldnt_link"
    assert cp.bodies(FINISH) == []


def test_the_callback_is_single_use() -> None:
    cp = ControlPlane()
    http = client(cp)
    start(http)
    cookie = http.cookies.get(COOKIE)
    assert result(back(http)) == "linked"
    http.cookies.set(COOKIE, cookie or "")
    assert result(back(http)) == "couldnt_link"
    assert len(cp.bodies(FINISH)) == 1


@pytest.mark.parametrize(
    "handler",
    [
        reply(409, {"code": "neutral_user_mismatch"}),
        reply(409, {"code": "invalid_code"}),
        reply(410, {"code": "intent_expired"}),
        reply(503, {"code": "unavailable"}),
        reply(500, {}),
        reply(201, {**LINKED, "workspace_id": "9"}),
        reply(201, {**LINKED, "schema_version": 2}),
        reply(201, {"schema_version": 1}),
        lambda request: httpx.Response(201, content=b"not json"),
    ],
)
def test_any_other_finish_answer_is_couldnt_link(handler: Handler) -> None:
    http = client(ControlPlane(**{FINISH: handler}))
    start(http)
    assert result(back(http)) == "couldnt_link"


@pytest.mark.parametrize(
    ("handler", "code"),
    [
        (reply(404, {"code": "workspace_not_bound"}), "workspace_not_bound"),
        (reply(409, {"code": "instance_credential_required"}), "instance_credential_required"),
        (reply(429, {"code": "rate_limited"}, {"Retry-After": "30"}), "rate_limited"),
        (reply(201, {**CREATED, "console_url": "https://elsewhere.example.test/x"}), None),
        (reply(201, {**CREATED, "nonce": "short"}), None),
    ],
)
def test_a_refused_start_is_couldnt_link(handler: Handler, code: str | None) -> None:
    http = client(ControlPlane(**{START: handler}))
    answer = start(http)
    assert answer.status_code in (409, 503)
    assert "console_url" not in answer.json()
    if code is not None:
        assert answer.json()["code"] == code
    assert http.get("/v1/zof/link").json()["pending"] is False


def test_a_signed_out_request_is_refused() -> None:
    cp = ControlPlane()
    http = client(cp, user=None)
    assert start(http).status_code == 401
    assert result(back(http)) == "couldnt_link"
    assert cp.seen == []


def test_cancel_clears_the_pending_link() -> None:
    cp = ControlPlane()
    http = client(cp)
    start(http)
    assert http.get("/v1/zof/link").json()["pending"] is True
    cookie = http.cookies.get(COOKIE)
    http.post("/v1/zof/link/cancel", json={}, headers=ORIGIN)
    http.cookies.set(COOKIE, cookie or "")
    assert http.get("/v1/zof/link").json()["pending"] is False
    assert result(back(http)) == "couldnt_link"


def test_linking_forgets_only_that_person_s_badges() -> None:
    zof_test_availability._cache[(CP, 0, "company-a", CONSOLE, "member-1")] = (
        float("inf"),
        {},
        "not_linked",
    )
    zof_test_availability._cache[(CP, 0, "company-a", CONSOLE, "member-2")] = (
        float("inf"),
        {},
        "not_linked",
    )
    http = client(ControlPlane())
    start(http)
    assert result(back(http)) == "linked"
    assert [key[4] for key in zof_test_availability._cache] == ["member-2"]


def test_a_cross_site_start_is_refused() -> None:
    cp = ControlPlane()
    answer = client(cp).post(
        "/v1/zof/link",
        json={},
        headers={"Origin": "https://attacker.example.test", "Content-Type": "application/json"},
    )
    assert answer.status_code == 403
    assert cp.seen == []
