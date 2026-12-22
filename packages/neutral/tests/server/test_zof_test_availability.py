"""The home Tests cards' availability badges, read from the Zof Console with a workspace token."""

import logging
from collections.abc import Callable

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.db.db_models import workspace_scope
from zof_neutral.server import zof_status, zof_test_availability
from zof_neutral.server.routes.zof_status import create_zof_status_router
from zof_neutral.server.zof_repository_binding import ControlPlaneRepositories
from zof_neutral.server.zof_test_availability import (
    ZofTestAvailability,
    ZofTestBadge,
    parse_availability,
    read_test_availability,
)

INSTANCE_CREDENTIAL = "instance-credential-value"
WORKSPACE_TOKEN = "workspace-token-value"
CONSOLE = "https://console.example.test"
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
    "actor_status": "not_requested",
}
AVAILABLE = {
    "schema_version": 1,
    "company_id": "company-a",
    "checked_at": "2026-12-12T00:00:00Z",
    "tests": {
        "website": {"state": "ready", "reason": None, "link": "/routines/new"},
        "mobile": {"state": "needs_setup", "reason": "no_app", "link": "/mobile-tests"},
        "desktop": {"state": "off", "reason": "switch_off", "link": "/settings/features"},
        "security": {"state": "coming_soon", "reason": "staff_only", "link": None},
        "agent": {"state": "paused", "reason": "cap", "link": "/settings/billing"},
    },
}


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    zof_status.clear_cache()
    zof_test_availability.clear_cache()
    for name in ("ZOF_CONTROL_PLANE_URL", "ZOF_CONTROL_PLANE_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", CONSOLE)


class Recorder:
    """Plays the Control Plane and the console, recording every request."""

    def __init__(
        self,
        *,
        status: tuple[int, object] = (200, BOUND),
        token: tuple[int, object] = (201, MINTED),
        console: tuple[int, object] | Callable[[httpx.Request], httpx.Response] = (
            200,
            AVAILABLE,
        ),
    ) -> None:
        self.status, self.token, self.console = status, token, console
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.host == "console.example.test":
            if isinstance(self.console, tuple):
                return httpx.Response(self.console[0], json=self.console[1])
            return self.console(request)
        if request.url.path.endswith("/tokens"):
            return httpx.Response(self.token[0], json=self.token[1])
        return httpx.Response(self.status[0], json=self.status[1])

    def paths(self) -> list[str]:
        return [f"{r.method} {r.url.host}{r.url.path}" for r in self.seen]

    def lookup(self) -> ControlPlaneRepositories:
        return ControlPlaneRepositories(
            "https://cp.example.test", INSTANCE_CREDENTIAL, transport=httpx.MockTransport(self)
        )


async def _read(recorder: Recorder, user: str = "user-1") -> ZofTestAvailability:
    with workspace_scope(17):
        return await read_test_availability(user, recorder.lookup())


async def test_connected_reads_badges_with_a_console_workspace_token() -> None:
    recorder = Recorder()
    answer = await _read(recorder)
    assert answer.tests == {
        "website": ZofTestBadge(state="ready", reason=None, link="/routines/new"),
        "mobile": ZofTestBadge(state="needs_setup", reason="no_app", link="/mobile-tests"),
        "desktop": ZofTestBadge(state="off", reason="switch_off", link="/settings/features"),
        "security": ZofTestBadge(state="coming_soon", reason="staff_only", link=None),
        "agent": ZofTestBadge(state="paused", reason="cap", link="/settings/billing"),
    }
    assert recorder.paths() == [
        "GET cp.example.test/internal/neutral/workspaces/17",
        "POST cp.example.test/internal/neutral/workspaces/17/tokens",
        "GET console.example.test/api/neutral/v1/test-availability",
    ]
    mint, console = recorder.seen[1], recorder.seen[2]
    assert mint.headers["Authorization"] == f"Bearer {INSTANCE_CREDENTIAL}"
    assert mint.read() == b'{"audience":"zof-console-mcp","neutral_user_id":"user-1"}'
    assert console.headers["Authorization"] == f"Bearer {WORKSPACE_TOKEN}"
    assert not console.url.query
    assert INSTANCE_CREDENTIAL not in str(console.headers)


async def test_not_connected_never_calls_the_console_or_mints_a_token() -> None:
    recorder = Recorder(status=(404, {"code": "workspace_not_bound"}))
    assert (await _read(recorder)).tests == {}
    assert recorder.paths() == ["GET cp.example.test/internal/neutral/workspaces/17"]


async def test_self_hosted_without_zof_makes_no_call() -> None:
    with workspace_scope(17):
        assert (await read_test_availability("user-1")).tests == {}


async def test_no_console_origin_means_no_badges(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZOF_CONSOLE_ORIGIN")
    recorder = Recorder()
    assert (await _read(recorder)).tests == {}
    assert not any("tokens" in p or "console" in p for p in recorder.paths())


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def _refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "console",  # a (status, body) pair, or a transport failure
    [
        (401, {"code": "invalid_token"}),
        (404, {"code": "company_not_found"}),
        (503, {"code": "unavailable"}),
        (500, AVAILABLE),
        (200, None),
        _timeout,
        _refused,
    ],
    ids=["401", "404", "503", "500", "not-json", "timeout", "down"],
)
async def test_console_refusing_or_down_means_no_badges(
    console: tuple[int, object] | Callable[[httpx.Request], httpx.Response],
) -> None:
    assert (await _read(Recorder(console=console))).tests == {}


@pytest.mark.parametrize(
    "token",
    [
        (403, {"code": "instance_credential_required"}),
        (503, {"code": "not_configured"}),
        (201, {**MINTED, "audience": "zof-sandbox"}),
        (201, {**MINTED, "token": ""}),
        (201, {**MINTED, "schema_version": 2}),
    ],
)
async def test_no_usable_token_means_no_badges_and_no_console_call(
    token: tuple[int, object],
) -> None:
    recorder = Recorder(token=token)
    assert (await _read(recorder)).tests == {}
    assert not any("console" in p for p in recorder.paths())


def _with(**changes: object) -> dict[str, object]:
    return {**AVAILABLE, **changes}


def _test(**fields: object) -> dict[str, object]:
    return _with(tests={"website": {"state": "ready", "reason": None, "link": "/x", **fields}})


@pytest.mark.parametrize(
    "payload",
    [
        _with(schema_version=2),
        _with(schema_version="1"),
        {k: v for k, v in AVAILABLE.items() if k != "schema_version"},
        _with(company_id="company-b"),
        _with(company_id=None),
        _with(tests=[]),
        _with(checked_at=None),
        _test(state="maybe"),
        _test(state="paused", reason=None),
        _test(state="paused", reason="no_app"),
        _test(reason="something_new"),
        _test(link="https://evil.example.test/routines/new"),
        _test(link="//evil.example.test/x"),
        _test(link="/\\evil.example.test"),
        _test(link="routines/new"),
        _test(link="/routines/\nnew"),
        _test(link="/" + "a" * 600),
        _test(link=7),
        "not an object",
    ],
)
def test_parser_rejects_a_bad_answer_whole(payload: object) -> None:
    assert parse_availability(payload, "company-a") is None


def test_parser_drops_only_an_unknown_test_kind() -> None:
    payload = _with(tests={**AVAILABLE["tests"], "quantum": {"state": "ready", "link": "/q"}})  # type: ignore[dict-item]
    parsed = parse_availability(payload, "company-a")
    assert parsed is not None
    assert set(parsed) == {"website", "mobile", "desktop", "security", "agent"}


@pytest.mark.parametrize("reason", ["credits", "cap", "overdue"])
def test_parser_accepts_each_paused_reason(reason: str) -> None:
    parsed = parse_availability(_test(state="paused", reason=reason), "company-a")
    expected = ZofTestBadge.model_validate({"state": "paused", "reason": reason, "link": "/x"})
    assert parsed == {"website": expected}


async def test_answers_are_cached_for_60_seconds_per_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(zof_status.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(zof_test_availability.time, "monotonic", lambda: clock[0])
    recorder = Recorder()
    first = await _read(recorder)
    await _read(recorder)
    console_calls = lambda: sum("console" in p for p in recorder.paths())  # noqa: E731
    assert console_calls() == 1
    assert first.expires_in == 60
    clock[0] += 45
    assert (await _read(recorder)).expires_in == 15
    clock[0] += 16
    await _read(recorder)
    assert console_calls() == 2


def test_route_returns_badges_and_never_a_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fake(user: str, lookup=None) -> ZofTestAvailability:
        assert user == "local"
        return ZofTestAvailability(
            tests={"website": ZofTestBadge(state="ready", reason=None, link="/routines/new")},
            expires_in=60,
        )

    monkeypatch.setattr("zof_neutral.server.routes.zof_status.read_test_availability", fake)
    app = FastAPI()
    app.include_router(create_zof_status_router(None))
    caplog.set_level(logging.DEBUG)
    response = TestClient(app).get("/v1/zof/test-availability")
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json() == {
        "tests": {"website": {"state": "ready", "reason": None, "link": "/routines/new"}},
        "expires_in": 60,
        "actor_status": None,
    }


async def test_tokens_never_reach_the_answer_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    answer = await _read(Recorder(console=(401, {"detail": f"bad {WORKSPACE_TOKEN}"})))
    assert WORKSPACE_TOKEN not in answer.model_dump_json()
    assert WORKSPACE_TOKEN not in caplog.text
    assert INSTANCE_CREDENTIAL not in caplog.text


def test_route_requires_a_signed_in_user() -> None:
    class NoUser:
        def get_user_id(self, request) -> None:
            return None

    app = FastAPI()
    app.include_router(create_zof_status_router(NoUser()))  # type: ignore[arg-type]
    response = TestClient(app, raise_server_exceptions=False).get("/v1/zof/test-availability")
    assert response.status_code != 200


@pytest.mark.parametrize(
    ("minted", "shown"),
    [("linked", "linked"), ("not_linked", "not_linked"), ("not_requested", None), (7, None)],
)
async def test_the_person_s_link_comes_from_their_own_mint(minted: object, shown: object) -> None:
    answer = await _read(Recorder(token=(201, {**MINTED, "actor_status": minted})))
    assert answer.actor_status == shown


async def test_a_refused_console_still_says_whether_the_person_linked() -> None:
    recorder = Recorder(
        token=(201, {**MINTED, "actor_status": "linked"}), console=(503, {"code": "x"})
    )
    answer = await _read(recorder)
    assert (answer.tests, answer.actor_status) == ({}, "linked")


async def test_each_person_gets_their_own_answer_and_mint() -> None:
    recorder = Recorder()
    await _read(recorder, "user-1")
    await _read(recorder, "user-2")
    mints = [r.read() for r in recorder.seen if r.url.path.endswith("/tokens")]
    assert mints == [
        b'{"audience":"zof-console-mcp","neutral_user_id":"user-1"}',
        b'{"audience":"zof-console-mcp","neutral_user_id":"user-2"}',
    ]


async def test_an_id_the_control_plane_would_refuse_is_not_sent() -> None:
    recorder = Recorder()
    await _read(recorder, "x" * 201)
    [mint] = [r for r in recorder.seen if r.url.path.endswith("/tokens")]
    assert mint.read() == b'{"audience":"zof-console-mcp"}'


async def test_clearing_one_person_keeps_the_others(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder()
    await _read(recorder, "user-1")
    await _read(recorder, "user-2")
    zof_test_availability.clear_cache("user-1")
    await _read(recorder, "user-1")
    await _read(recorder, "user-2")
    assert sum(r.url.path.endswith("/tokens") for r in recorder.seen) == 3
