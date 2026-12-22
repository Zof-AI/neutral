"""The live view of a Zof test run, relayed from the Zof Console with a person's token."""

import json
from collections.abc import Callable
from typing import cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.db.db_models import workspace_scope
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.identity import ORCHESTRATION_SOURCE_HEADER
from zof_neutral.server import zof_live_view, zof_status
from zof_neutral.server.routes import zof_live_view as live_routes
from zof_neutral.server.routes.zof_live_view import create_zof_live_view_router
from zof_neutral.server.zof_live_view import relay
from zof_neutral.server.zof_repository_binding import ControlPlaneRepositories
from zof_neutral.server.zof_room_runs import RoomRuns
from zof_neutral.stores import ConversationStore

INSTANCE_CREDENTIAL = "instance-credential-value"
WORKSPACE_TOKEN = "workspace-token-value"
CONSOLE = "https://console.example.test"
RUN = "run_example"
JPEG = b"\xff\xd8\xff\xe0frame-bytes"
BOUND = {
    "schema_version": 1,
    "workspace_id": "17",
    "company_id": "company-a",
    "company_name": "Example Co",
    "connected_at": "2026-12-01T00:00:00Z",
}
MINTED = {
    "schema_version": 1,
    "token": WORKSPACE_TOKEN,
    "token_type": "Bearer",
    "audience": "zof-console-mcp",
    "expires_at": "2026-12-12T00:10:00Z",
    "expires_in": 600,
    "jti": "6f2b8e4e-0c1d-4c55-9a43-2d1f0a7f3b11",
    "kid": "k1",
    "actor_status": "linked",
}
LEASE = {"renewEveryS": 5, "fps": 2, "viewport": {"width": 1280, "height": 800}}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    zof_status.clear_cache()
    zof_live_view.clear_cache()
    for name in ("ZOF_CONTROL_PLANE_URL", "ZOF_CONTROL_PLANE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", CONSOLE)


def _frame(request: httpx.Request) -> httpx.Response:
    if request.method == "PUT":
        return httpx.Response(200, json=LEASE)
    if request.method == "DELETE":
        return httpx.Response(204)
    if request.headers.get("if-none-match") == '"7"':
        return httpx.Response(304, headers={"etag": '"7"'})
    return httpx.Response(
        200,
        content=JPEG,
        headers={"content-type": "image/jpeg", "etag": '"7"', "x-zof-step-index": "2"},
    )


class Recorder:
    """Plays the Control Plane and the console, recording every request."""

    def __init__(
        self,
        *,
        status: tuple[int, object] = (200, BOUND),
        token: tuple[int, object] = (201, MINTED),
        console: Callable[[httpx.Request], httpx.Response] = _frame,
    ) -> None:
        self.status, self.token, self.console = status, token, console
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.host == "console.example.test":
            return self.console(request)
        if request.url.path.endswith("/tokens"):
            return httpx.Response(self.token[0], json=self.token[1])
        return httpx.Response(self.status[0], json=self.status[1])

    def console_calls(self) -> list[httpx.Request]:
        return [r for r in self.seen if r.url.host == "console.example.test"]

    def mints(self) -> list[httpx.Request]:
        return [r for r in self.seen if r.url.path.endswith("/tokens")]

    def lookup(self) -> ControlPlaneRepositories:
        return ControlPlaneRepositories(
            "https://cp.example.test", INSTANCE_CREDENTIAL, transport=httpx.MockTransport(self)
        )


async def _relay(
    recorder: Recorder, method: str, *, width: int | None = None, if_none_match: str | None = None
) -> zof_live_view.LiveAnswer:
    with workspace_scope(17):
        return await relay(
            method,
            RUN,
            "person-1",
            width=width,
            if_none_match=if_none_match,
            lookup=recorder.lookup(),
        )


async def test_lease_mints_a_token_naming_the_person_and_answers_only_the_rates() -> None:
    recorder = Recorder()
    answer = await _relay(recorder, "PUT", width=960)
    assert answer.status == 200
    assert json.loads(answer.body) == LEASE
    mint = recorder.mints()[0]
    assert json.loads(mint.read()) == {
        "audience": "zof-console-mcp",
        "neutral_user_id": "person-1",
    }
    put = recorder.console_calls()[0]
    assert put.url.path == f"/api/neutral/v1/runs/{RUN}/live"
    assert put.headers["Authorization"] == f"Bearer {WORKSPACE_TOKEN}"
    assert json.loads(put.read()) == {"width": 960}
    assert WORKSPACE_TOKEN not in answer.body.decode()


async def test_an_unknown_width_is_not_sent() -> None:
    recorder = Recorder()
    await _relay(recorder, "PUT", width=777)
    assert json.loads(recorder.console_calls()[0].read()) == {}


async def test_the_token_is_reused_for_frames() -> None:
    recorder = Recorder()
    await _relay(recorder, "PUT")
    await _relay(recorder, "GET")
    await _relay(recorder, "GET")
    assert len(recorder.mints()) == 1


async def test_a_frame_passes_through_as_jpeg_with_its_headers() -> None:
    answer = await _relay(Recorder(), "GET")
    assert answer.status == 200
    assert answer.media_type == "image/jpeg"
    assert answer.body == JPEG
    assert answer.headers["etag"] == '"7"'
    assert answer.headers["x-zof-step-index"] == "2"


async def test_if_none_match_gives_304() -> None:
    answer = await _relay(Recorder(), "GET", if_none_match='"7"')
    assert answer.status == 304
    assert answer.body == b""


async def test_an_unlinked_person_gets_no_frames() -> None:
    recorder = Recorder(token=(201, {**MINTED, "actor_status": "not_linked"}))
    answer = await _relay(recorder, "GET")
    assert answer.status == 403
    assert json.loads(answer.body)["error"] == "link_zof_account"
    assert recorder.console_calls() == []


@pytest.mark.parametrize(
    "token",
    [
        (500, {"code": "unavailable"}),
        (503, None),
        (201, {**MINTED, "audience": "other"}),
        (201, {**MINTED, "token": ""}),
    ],
)
async def test_a_failed_mint_is_paused_never_link_your_account(token: tuple[int, object]) -> None:
    recorder = Recorder(token=token)
    answer = await _relay(recorder, "GET")
    assert answer.status == 503
    assert json.loads(answer.body)["error"] == "live_paused"
    assert answer.headers["Retry-After"] == "2"
    assert recorder.console_calls() == []


async def test_the_console_saying_link_required_is_link_your_account() -> None:
    response = httpx.Response(403, json={"error": "link_required", "message": "x", "next": "y"})
    answer = await _relay(Recorder(console=lambda _r: response), "GET")
    assert answer.status == 403
    assert json.loads(answer.body)["error"] == "link_zof_account"


@pytest.mark.parametrize(
    ("reason", "code", "message"),
    [
        (
            "link_too_old",
            "link_zof_account",
            "Zof needs a fresher sign-in for your company. Link your Zof account again.",
        ),
        (
            "two_factor_required",
            "forbidden",
            "Your company requires two-step sign-in. Turn it on in Zof, then try again.",
        ),
        (
            "ip_allowlist",
            "forbidden",
            "Your company only allows Zof from approved networks. Ask your Zof admin.",
        ),
        (
            "suspended",
            "forbidden",
            "Your Zof account isn't an active member of this company. Ask your Zof admin.",
        ),
        (
            "no_membership",
            "forbidden",
            "Your Zof account isn't an active member of this company. Ask your Zof admin.",
        ),
    ],
)
async def test_a_not_member_answer_says_why_and_stops(
    reason: str, code: str, message: str
) -> None:
    response = httpx.Response(403, json={"error": "actor_not_member", "reason": reason})
    answer = await _relay(Recorder(console=lambda _r: response), "GET")
    assert answer.status == 403
    assert json.loads(answer.body) == {"error": code, "message": message, "reason": reason}


@pytest.mark.parametrize(
    "body", [{"error": "actor_not_member"}, {"error": "actor_not_member", "reason": "new"}]
)
async def test_a_not_member_answer_without_a_known_reason_is_denied(body: dict[str, str]) -> None:
    response = httpx.Response(403, json=body)
    answer = await _relay(Recorder(console=lambda _r: response), "GET")
    assert answer.status == 403
    assert json.loads(answer.body) == {
        "error": "forbidden",
        "message": "You can't watch this run.",
    }


async def test_a_not_member_answer_mints_a_fresh_token_next_time() -> None:
    answers = [httpx.Response(403, json={"error": "actor_not_member", "reason": "link_too_old"})]
    recorder = Recorder(console=lambda r: answers.pop(0) if answers else _frame(r))
    assert (await _relay(recorder, "GET")).status == 403
    assert (await _relay(recorder, "GET")).status == 200
    assert len(recorder.mints()) == 2


async def test_not_connected_never_mints_or_calls_the_console() -> None:
    recorder = Recorder(status=(404, {"code": "workspace_not_bound"}))
    answer = await _relay(recorder, "GET")
    assert answer.status == 404
    assert recorder.mints() == [] and recorder.console_calls() == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(
            200, content=b"not a jpeg", headers={"content-type": "image/jpeg", "etag": '"1"'}
        ),
        httpx.Response(200, content=JPEG, headers={"content-type": "image/png", "etag": '"1"'}),
        httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"}),
        httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg", "etag": "weird"}),
        httpx.Response(500, text="stack trace"),
        httpx.Response(503, json={"error": "something_new", "message": "x"}),
    ],
)
async def test_anything_unexpected_is_paused_never_a_frame(response: httpx.Response) -> None:
    answer = await _relay(Recorder(console=lambda _r: response), "GET")
    assert answer.status == 503
    assert json.loads(answer.body)["error"] == "live_paused"
    assert answer.headers["Retry-After"] == "2"


async def test_a_too_large_frame_is_refused() -> None:
    big = b"\xff\xd8" + b"0" * (2 * 1024 * 1024)
    response = httpx.Response(
        200, content=big, headers={"content-type": "image/jpeg", "etag": '"1"'}
    )
    answer = await _relay(Recorder(console=lambda _r: response), "GET")
    assert answer.status == 503


async def test_a_hidden_frame_keeps_its_words_and_retry_after() -> None:
    response = httpx.Response(
        503,
        json={
            "error": "live_hidden",
            "message": "Hidden while a secret is on screen.",
            "next": "x",
        },
        headers={"retry-after": "1"},
    )
    answer = await _relay(Recorder(console=lambda _r: response), "GET")
    assert answer.status == 503
    assert json.loads(answer.body) == {
        "error": "live_hidden",
        "message": "Hidden while a secret is on screen.",
    }
    assert answer.headers["Retry-After"] == "1"


async def test_a_console_401_drops_the_token() -> None:
    recorder = Recorder(console=lambda _r: httpx.Response(401, json={"code": "invalid_token"}))
    assert (await _relay(recorder, "GET")).status == 503
    await _relay(recorder, "GET")
    assert len(recorder.mints()) == 2


async def test_the_console_down_is_paused() -> None:
    def down(_r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert (await _relay(Recorder(console=down), "GET")).status == 503


class _StartedIn:
    """Plays the room-run record: *run* was started in *room* only."""

    def __init__(self, room: str, run: str) -> None:
        self.room, self.run = room, run

    async def started_in(self, session_id: str, run_id: str) -> bool:
        return (session_id, run_id) == (self.room, self.run)


def _client(
    monkeypatch: pytest.MonkeyPatch,
    recorder: Recorder,
    *,
    rooms: bool = False,
    room_runs: _StartedIn | None = None,
) -> TestClient:
    async def fake_lookup() -> ControlPlaneRepositories:
        return recorder.lookup()

    monkeypatch.setattr(zof_live_view, "lookup_from_env", fake_lookup)
    app = FastAPI()
    # A stand-in store turns the room check on; require_access itself is faked per test.
    store = cast(ConversationStore, object()) if rooms else None
    app.include_router(
        create_zof_live_view_router(
            None, conversation_store=store, room_runs=cast(RoomRuns | None, room_runs)
        )
    )
    return TestClient(app)


def _room_access(monkeypatch: pytest.MonkeyPatch, level: str) -> list[str]:
    checked: list[str] = []

    async def fake_require_access(
        user_id: str | None, session_id: str, required: int, *_stores: object
    ) -> None:
        checked.append(session_id)
        if level == "view":
            raise ZofNeutralError("view only", code=ErrorCode.FORBIDDEN)
        if level == "none":
            raise ZofNeutralError("not found", code=ErrorCode.NOT_FOUND)

    monkeypatch.setattr(live_routes, "require_access", fake_require_access)
    return checked


# Routes run in the default workspace (0) of a single-workspace server.
def _bound_here() -> Recorder:
    return Recorder(status=(200, {**BOUND, "workspace_id": "0"}))


def test_route_relays_a_frame_with_no_store(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(monkeypatch, _bound_here())
    response = client.get(f"/v1/zof/runs/{RUN}/live/frame")
    assert response.status_code == 200
    assert response.content == JPEG
    assert "no-store" in response.headers["cache-control"]


def test_route_refuses_an_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _bound_here()
    client = _client(monkeypatch, recorder)
    response = client.get(
        f"/v1/zof/runs/{RUN}/live/frame", headers={ORCHESTRATION_SOURCE_HEADER: "conv-1"}
    )
    assert response.status_code == 403
    assert response.json()["error"] == "agents_cannot_watch"
    assert recorder.seen == []


def test_route_refuses_a_bad_run_id_and_a_body_naming_more_than_a_width(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch, _bound_here())
    assert client.get("/v1/zof/runs/a.b/live/frame").status_code == 404
    assert client.put(f"/v1/zof/runs/{RUN}/live", json={"company_id": "other"}).status_code == 422
    assert client.put(f"/v1/zof/runs/{RUN}/live", json={"width": 640}).status_code == 200
    assert client.delete(f"/v1/zof/runs/{RUN}/live").status_code == 204


def test_room_path_refuses_a_view_only_member(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _bound_here()
    _room_access(monkeypatch, "view")
    client = _client(monkeypatch, recorder, rooms=True)
    response = client.get(f"/v1/zof/runs/{RUN}/live/frame?session_id=room-1")
    assert response.status_code == 403
    assert response.json()["error"] == "view_only"
    assert recorder.seen == []


def test_room_path_refuses_a_run_not_started_in_that_room(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _bound_here()
    checked = _room_access(monkeypatch, "edit")
    client = _client(monkeypatch, recorder, rooms=True, room_runs=_StartedIn("room-2", RUN))
    response = client.put(f"/v1/zof/runs/{RUN}/live?session_id=room-1", json={})
    assert response.status_code == 404
    assert checked == ["room-1"]
    assert recorder.seen == []


def test_room_path_without_access_store_still_needs_the_run_in_the_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = _bound_here()
    client = _client(monkeypatch, recorder)
    assert client.get(f"/v1/zof/runs/{RUN}/live/frame?session_id=room-1").status_code == 404
    assert recorder.seen == []


def test_room_path_lets_an_editor_watch_a_run_started_in_the_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _room_access(monkeypatch, "edit")
    client = _client(monkeypatch, _bound_here(), rooms=True, room_runs=_StartedIn("room-1", RUN))
    response = client.get(f"/v1/zof/runs/{RUN}/live/frame?session_id=room-1")
    assert response.status_code == 200
    assert response.content == JPEG
    assert client.get(f"/v1/zof/runs/{RUN}/live/frame?session_id=room-2").status_code == 404
