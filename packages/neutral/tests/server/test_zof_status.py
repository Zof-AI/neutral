"""The home Tests section reads whether this workspace is connected to a Zof company."""

import logging
from collections.abc import Iterator

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.db.db_models import workspace_scope
from zof_neutral.server import zof_instance_credential as instance
from zof_neutral.server import zof_status
from zof_neutral.server.routes.zof_status import create_zof_status_router
from zof_neutral.server.zof_repository_binding import ControlPlaneRepositories
from zof_neutral.server.zof_status import ZofState, ZofStatus, workspace_status

TOKEN = "secret-token-value"
CONNECTED = {
    "schema_version": 1,
    "workspace_id": "17",
    "company_id": "company-a",
    "company_name": "Example Co",
    "connected_at": "2026-12-01T00:00:00Z",
}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    zof_status.clear_cache()
    for name in (
        "ZOF_CONTROL_PLANE_URL",
        "ZOF_CONTROL_PLANE_TOKEN",
        "ZOF_CONSOLE_ORIGIN",
        "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL",
    ):
        monkeypatch.delenv(name, raising=False)


def _lookup(handle) -> ControlPlaneRepositories:
    return ControlPlaneRepositories(
        "https://cp.example.test", TOKEN, transport=httpx.MockTransport(handle)
    )


def _answer(status: int, payload: object = None, headers: dict[str, str] | None = None):
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=payload, headers=headers)

    return _lookup(handle)


async def test_connected_names_the_company_and_reads_this_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", "https://console.example.test/")
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=CONNECTED)

    with workspace_scope(17):
        status = await workspace_status(_lookup(handle))
    assert status == ZofStatus(
        connected=True,
        state="connected",
        company_name="Example Co",
        console_origin="https://console.example.test",
    )
    assert seen[0].url.path == "/internal/neutral/workspaces/17"
    assert seen[0].headers["Authorization"] == f"Bearer {TOKEN}"


async def test_not_bound_is_not_connected() -> None:
    with workspace_scope(17):
        status = await workspace_status(
            _answer(404, {"code": "workspace_not_bound", "detail": "x"})
        )
    assert status == ZofStatus(
        connected=False, state="not_connected", reason="workspace_not_bound"
    )


@pytest.mark.parametrize(
    ("code", "state"),
    [("credential_revoked", "revoked"), ("credential_expired", "expired")],
)
@pytest.mark.parametrize("status", [401, 403, 404, 410])
async def test_an_explicit_revoked_or_expired_answer_says_so(
    status: int, code: str, state: ZofState
) -> None:
    with workspace_scope(17):
        answer = await workspace_status(_answer(status, {"code": code}))
    assert answer == ZofStatus(connected=False, state=state, reason=code)


@pytest.mark.parametrize(
    ("status", "payload", "reason"),
    [
        (401, {"code": "unauthorized"}, "unauthorized"),
        (403, {"code": "forbidden"}, "forbidden"),
        (429, {"code": "rate_limited"}, "rate_limited"),
        (503, {"code": "unavailable"}, "unavailable"),
        (500, CONNECTED, "unexpected_status"),
        (404, {"code": "other"}, "unexpected_status"),
        (200, None, "invalid_answer"),
        (200, {**CONNECTED, "workspace_id": "18"}, "invalid_answer"),
        (200, {**CONNECTED, "company_name": 7}, "invalid_answer"),
    ],
)
async def test_every_other_answer_is_couldnt_check_never_not_connected(
    status: int, payload: object, reason: str
) -> None:
    with workspace_scope(17):
        answer = await workspace_status(_answer(status, payload))
    assert answer == ZofStatus(connected=False, state="couldnt_check", reason=reason, retry_in=30)


@pytest.mark.parametrize(("status", "reason"), [(429, "rate_limited"), (503, "unavailable")])
async def test_retry_after_is_carried_and_honoured(
    monkeypatch: pytest.MonkeyPatch, status: int, reason: str
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(zof_status.time, "monotonic", lambda: clock[0])
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(status, json={"code": reason}, headers={"Retry-After": "90"})

    lookup = _lookup(handle)
    with workspace_scope(17):
        first = await workspace_status(lookup)
        assert first == ZofStatus(
            connected=False, state="couldnt_check", reason=reason, retry_after=90, retry_in=90
        )
        clock[0] += 60
        waiting = await workspace_status(lookup)
        assert (waiting.retry_after, waiting.retry_in) == (30, 30)
        assert len(calls) == 1
        clock[0] += 31
        await workspace_status(lookup)
    assert len(calls) == 2


async def test_a_short_retry_after_lets_retry_ask_again_sooner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(zof_status.time, "monotonic", lambda: clock[0])
    lookup = _answer(429, {"code": "rate_limited"}, {"Retry-After": "5"})
    with workspace_scope(17):
        assert (await workspace_status(lookup)).retry_after == 5
        clock[0] += 6
        assert (await workspace_status(lookup)).retry_after == 5


async def test_timeout_and_unreachable_are_couldnt_check() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    def refused(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with workspace_scope(17):
        assert await workspace_status(_lookup(timeout)) == ZofStatus(
            connected=False, state="couldnt_check", reason="timeout", retry_in=30
        )
        zof_status.clear_cache()
        assert await workspace_status(_lookup(refused)) == ZofStatus(
            connected=False, state="couldnt_check", reason="unreachable", retry_in=30
        )


async def test_bad_json_is_couldnt_check() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"{not json")

    with workspace_scope(17):
        answer = await workspace_status(_lookup(handle))
    assert answer == ZofStatus(
        connected=False, state="couldnt_check", reason="invalid_answer", retry_in=30
    )


async def test_a_cached_couldnt_check_counts_down_to_the_next_ask(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(zof_status.time, "monotonic", lambda: clock[0])
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(500)

    lookup = _lookup(handle)
    with workspace_scope(17):
        assert (await workspace_status(lookup)).retry_in == 30
        clock[0] += 20.5
        waiting = await workspace_status(lookup)
        assert (waiting.retry_in, waiting.retry_after) == (10, None)
        assert len(calls) == 1
        clock[0] += 10
        assert (await workspace_status(lookup)).retry_in == 30
    assert len(calls) == 2


async def test_only_couldnt_check_says_when_to_retry() -> None:
    with workspace_scope(17):
        assert (await workspace_status(_answer(200, CONNECTED))).retry_in is None
        zof_status.clear_cache()
        not_bound = _answer(404, {"code": "workspace_not_bound"})
        assert (await workspace_status(not_bound)).retry_in is None


async def test_unconfigured_is_not_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = ZofStatus(connected=False, state="not_configured", reason="not_configured")
    assert await workspace_status() == expected
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://cp.example.test")
    zof_status.clear_cache()
    assert await workspace_status() == expected
    monkeypatch.delenv("ZOF_CONTROL_PLANE_URL")
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", "https://console.example.test")
    assert await workspace_status() == expected


class _EmptyStore:
    """A credential store with nothing saved yet."""

    def read(self) -> None:
        return None


@pytest.fixture
def empty_store() -> Iterator[None]:
    instance.configure(_EmptyStore())  # type: ignore[arg-type]  # a stand-in store
    yield
    instance.configure(None)


@pytest.mark.usefixtures("empty_store")
async def test_set_up_without_a_credential_is_not_connected_so_an_admin_can_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://cp.example.test")
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", "https://console.example.test")
    with workspace_scope(17):
        assert await workspace_status() == ZofStatus(
            connected=False, state="not_connected", reason="instance_not_connected"
        )


async def test_set_up_without_a_credential_store_says_so_instead_of_offering_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    instance.configure(None)
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://cp.example.test")
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", "https://console.example.test")
    with workspace_scope(17):
        assert await workspace_status() == ZofStatus(
            connected=False, state="not_connected", reason="credential_store_not_configured"
        )


@pytest.mark.parametrize(
    ("url", "console"),
    [("not a url", "https://console.example.test"), ("https://cp.example.test", "http://x.test")],
)
async def test_an_invalid_url_or_console_origin_stays_not_configured(
    monkeypatch: pytest.MonkeyPatch, url: str, console: str
) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", url)
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", console)
    assert (await workspace_status()).state == "not_configured"


async def test_an_invalid_credential_override_stays_not_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://cp.example.test")
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", "https://console.example.test")
    monkeypatch.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", "not-a-credential")
    assert (await workspace_status()).state == "not_configured"


async def test_an_invalid_console_origin_shows_no_links(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", "http://console.example.test")
    with workspace_scope(17):
        status = await workspace_status(_answer(200, CONNECTED))
    assert status.connected is True
    assert status.console_origin is None


async def test_answers_are_cached_per_workspace_for_30_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(zof_status.time, "monotonic", lambda: clock[0])
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={**CONNECTED, "workspace_id": request.url.path[-2:]})

    lookup = _lookup(handle)
    with workspace_scope(17):
        await workspace_status(lookup)
        await workspace_status(lookup)
    with workspace_scope(18):
        await workspace_status(lookup)
    assert len(calls) == 2
    clock[0] += 31
    with workspace_scope(17):
        await workspace_status(lookup)
    assert len(calls) == 3


def test_route_returns_the_status_and_never_the_credential(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://cp.example.test")
    monkeypatch.setenv("ZOF_CONTROL_PLANE_TOKEN", TOKEN)

    async def fake(lookup=None) -> ZofStatus:
        return ZofStatus(connected=False, state="couldnt_check", reason="unauthorized")

    monkeypatch.setattr("zof_neutral.server.routes.zof_status.workspace_status", fake)
    app = FastAPI()
    app.include_router(create_zof_status_router(None))
    caplog.set_level(logging.DEBUG)
    response = TestClient(app).get("/v1/zof/status")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "connected": False,
        "state": "couldnt_check",
        "company_name": None,
        "console_origin": None,
        "reason": "unauthorized",
        "retry_after": None,
        "retry_in": None,
    }
    assert TOKEN not in response.text
    assert TOKEN not in caplog.text


async def test_credential_never_reaches_logs_or_the_answer(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    lookup = _answer(401, {"code": "unauthorized", "detail": f"bad {TOKEN}"})
    with workspace_scope(17):
        status = await workspace_status(lookup)
    assert TOKEN not in status.model_dump_json()
    assert TOKEN not in repr(lookup)
    assert TOKEN not in caplog.text


def test_route_requires_a_signed_in_user() -> None:
    class NoUser:
        def get_user_id(self, request) -> None:
            return None

    app = FastAPI()
    app.include_router(create_zof_status_router(NoUser()))  # type: ignore[arg-type]
    response = TestClient(app, raise_server_exceptions=False).get("/v1/zof/status")
    assert response.status_code != 200


# What `GET /v1/zof/status` sent before `state` existed, per Control Plane answer.
_BEFORE_STATE = [
    ((200, CONNECTED), {"connected": True, "reason": None, "company_name": "Example Co"}),
    (
        (404, {"code": "workspace_not_bound"}),
        {"connected": False, "reason": "workspace_not_bound"},
    ),
    ((401, {"code": "unauthorized"}), {"connected": False, "reason": "unauthorized"}),
    ((429, {"code": "rate_limited"}), {"connected": False, "reason": "rate_limited"}),
    ((503, {"code": "unavailable"}), {"connected": False, "reason": "unavailable"}),
    ((500, None), {"connected": False, "reason": "unexpected_status"}),
    ((200, {"x": 1}), {"connected": False, "reason": "invalid_answer"}),
]


@pytest.mark.parametrize(("answer", "before"), _BEFORE_STATE)
def test_contract_existing_fields_are_unchanged_for_callers_without_state(
    monkeypatch: pytest.MonkeyPatch, answer: tuple[int, object], before: dict[str, object]
) -> None:
    lookup = _answer(*answer)

    async def status(_lookup=None) -> ZofStatus:
        with workspace_scope(17):
            return await workspace_status(lookup)

    monkeypatch.setattr("zof_neutral.server.routes.zof_status.workspace_status", status)
    app = FastAPI()
    app.include_router(create_zof_status_router(None))
    body = TestClient(app).get("/v1/zof/status").json()
    assert {key: body[key] for key in before} == before
    assert body["connected"] is (body["state"] == "connected")
    assert {"connected", "company_name", "console_origin", "reason"} <= body.keys()
