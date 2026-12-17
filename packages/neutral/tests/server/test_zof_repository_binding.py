"""A commit's repository is checked only when the Control Plane answers 200 for it."""

import asyncio

import httpx
import pytest

from zof_neutral.db.db_models import workspace_scope
from zof_neutral.server import zof_repository_binding
from zof_neutral.server.zof_repository_binding import (
    NOT_CONFIGURED,
    WORKSPACE_NOT_BOUND,
    Allowed,
    ControlPlaneRepositories,
    CouldntCheck,
    FixedRepositories,
    NotBound,
    NotConnected,
    lookup_from_env,
    parse_answer,
    repository_binding,
    repository_path,
    session_repository,
)

REPO = "Acme/Checkout"
CONNECTED = {
    "schema_version": 1,
    "workspace_id": "17",
    "company_id": "company-a",
    "repository": "acme/checkout",
}


def _couldnt(reason: str, retry_after: float | None = None) -> CouldntCheck:
    return CouldntCheck(reason, REPO, retry_after)  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    zof_repository_binding.clear_cache()
    for name in (
        "ZOF_CONTROL_PLANE_URL",
        "ZOF_CONTROL_PLANE_TOKEN",
        "ZOF_DEV_ONLY_VERIFICATION_REPO",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    ("status", "payload", "expected"),
    [
        (200, CONNECTED, Allowed("acme/checkout", "company-a")),
        (
            200,
            {k: v for k, v in CONNECTED.items() if k != "schema_version"},
            Allowed("acme/checkout", "company-a"),
        ),
        (404, {"code": "workspace_not_bound", "detail": "x"}, NotBound()),
        (404, {"code": "repository_not_connected", "detail": "x"}, NotConnected(REPO)),
        # Only the two 404 refusals mean "not connected". Everything else is couldn't check.
        (404, {"code": "invalid_request"}, _couldnt("invalid_request")),
        (422, {"code": "invalid_request"}, _couldnt("invalid_request")),
        (401, {"code": "unauthorized"}, _couldnt("unauthorized")),
        (403, {"code": "forbidden"}, _couldnt("forbidden")),
        (429, {"code": "rate_limited"}, _couldnt("rate_limited")),
        (503, {"code": "unavailable"}, _couldnt("unavailable")),
        (404, {"code": "room_not_bound"}, _couldnt("unexpected_status")),
        (404, None, _couldnt("unexpected_status")),
        (500, CONNECTED, _couldnt("unexpected_status")),
        (204, None, _couldnt("unexpected_status")),
        (302, None, _couldnt("unexpected_status")),
        (200, None, _couldnt("invalid_answer")),
        (200, [CONNECTED], _couldnt("invalid_answer")),
        (200, {**CONNECTED, "workspace_id": "18"}, _couldnt("invalid_answer")),
        (200, {**CONNECTED, "workspace_id": 17}, _couldnt("invalid_answer")),
        (200, {**CONNECTED, "schema_version": 2}, _couldnt("invalid_answer")),
        (200, {**CONNECTED, "repository": "acme/other"}, _couldnt("invalid_answer")),
        (200, {**CONNECTED, "repository": None}, _couldnt("invalid_answer")),
        (200, {**CONNECTED, "repository": "a/b/c"}, _couldnt("invalid_answer")),
        (200, {**CONNECTED, "company_id": "a:b"}, _couldnt("invalid_answer")),
        (200, {"code": "workspace_not_bound"}, _couldnt("invalid_answer")),
    ],
)
def test_parse_answer(status: int, payload: object, expected: object) -> None:
    assert parse_answer(status, payload, 17, REPO) == expected


@pytest.mark.parametrize("status", [429, 503])
def test_retry_after_is_kept_for_429_and_503(status: int) -> None:
    answer = parse_answer(status, {"code": "x"}, 17, REPO, retry_after=42.0)
    assert isinstance(answer, CouldntCheck) and answer.retry_after == 42.0
    assert answer.message == (
        "Zof couldn't check whether Acme/Checkout is connected right now, so Zof is waiting. "
        "Try again in 42 seconds."
    )


def test_messages_say_plainly_what_happened() -> None:
    assert NotBound().message == WORKSPACE_NOT_BOUND
    assert NotConnected(REPO).message == "Acme/Checkout isn't connected to Zof for this workspace."
    assert _couldnt("unavailable").message == (
        "Zof couldn't check whether Acme/Checkout is connected right now, so Zof is waiting. "
        "Try again in a minute."
    )
    assert _couldnt("rate_limited", 90).message.endswith("Try again in 2 minutes.")
    assert _couldnt("invalid_request").message == (
        "Zof couldn't check Acme/Checkout: it isn't a repository name Zof accepts."
    )
    assert CouldntCheck("not_configured").message == NOT_CONFIGURED


def _lookup(handle) -> ControlPlaneRepositories:
    return ControlPlaneRepositories(
        "https://cp.example.test", "secret-token", transport=httpx.MockTransport(handle)
    )


async def test_lookup_asks_for_the_commits_repository_in_its_workspace() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=CONNECTED)

    lookup = _lookup(handle)
    with workspace_scope(17):
        assert await repository_binding(REPO, lookup) == Allowed("acme/checkout", "company-a")
        # The cache key is (workspace, repository), whatever the link's letter case.
        assert await repository_binding("acme/checkout", lookup) == Allowed(
            "acme/checkout", "company-a"
        )
        assert len(seen) == 1
        # A fresh read before a receipt always asks again.
        await repository_binding(REPO, lookup, fresh=True)
        assert len(seen) == 2
    assert seen[0].method == "GET"
    assert seen[0].url.path == "/internal/neutral/workspaces/17/repositories/Acme/Checkout"
    assert seen[0].headers["Authorization"] == "Bearer secret-token"
    assert "secret-token" not in repr(lookup)


@pytest.mark.parametrize(
    ("repo", "raw_path"),
    [
        ("Acme/Checkout", "/internal/neutral/workspaces/17/repositories/Acme/Checkout"),
        ("my.org/web.js", "/internal/neutral/workspaces/17/repositories/my.org/web.js"),
        ("a_b-c/.github", "/internal/neutral/workspaces/17/repositories/a_b-c/.github"),
        ("acme/...", "/internal/neutral/workspaces/17/repositories/acme/..."),
    ],
)
async def test_owner_and_name_are_each_one_path_segment(repo: str, raw_path: str) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(404, json={"code": "repository_not_connected"})

    assert repository_path(17, repo) == raw_path
    assert await _lookup(handle).lookup(17, repo) == NotConnected(repo)
    assert seen[0].url.raw_path.decode() == raw_path


@pytest.mark.parametrize(
    "repo",
    [
        "a/b/c",
        "a/../c",
        "../b",
        "a/..",
        "./b",
        "a/.",
        "a b/c",
        "a/b?x",
        "a/b#x",
        "a%2Fb/c",
        "",
        "a",
    ],
)
async def test_a_name_that_is_not_one_owner_and_name_is_never_sent(repo: str) -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        raise AssertionError("sent")

    assert repository_path(17, repo) is None
    answer = await _lookup(unreachable).lookup(17, repo)
    assert answer == CouldntCheck("invalid_request", repo)


async def test_cache_is_per_workspace_and_per_repository_and_keeps_only_allowed() -> None:
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        workspace = request.url.path.split("/")[4]
        if workspace == "17" and request.url.path.endswith("/acme/checkout"):
            return httpx.Response(200, json=CONNECTED)
        if workspace == "17":
            return httpx.Response(404, json={"code": "repository_not_connected"})
        return httpx.Response(404, json={"code": "workspace_not_bound"})

    lookup = _lookup(handle)
    for _ in range(2):
        with workspace_scope(17):
            assert isinstance(await repository_binding("acme/checkout", lookup), Allowed)
            assert await repository_binding("acme/other", lookup) == NotConnected("acme/other")
        with workspace_scope(18):
            assert await repository_binding("acme/checkout", lookup) == NotBound()
    # The allowed answer is reused; refusals are asked again (the Control Plane sends no-store).
    assert len(seen) == 5


async def test_a_disconnect_replaces_a_cached_allowed_answer_on_a_fresh_read() -> None:
    answers = [
        httpx.Response(200, json=CONNECTED),
        httpx.Response(404, json={"code": "repository_not_connected"}),
    ]
    lookup = _lookup(lambda request: answers.pop(0))
    with workspace_scope(17):
        assert isinstance(await repository_binding(REPO, lookup), Allowed)
        assert await repository_binding(REPO, lookup, fresh=True) == NotConnected(REPO)
        assert not answers


@pytest.mark.parametrize(
    "overtaking",
    [
        httpx.Response(404, json={"code": "repository_not_connected"}),
        httpx.Response(404, json={"code": "workspace_not_bound"}),
        httpx.Response(503, json={"code": "unavailable"}),
    ],
    ids=["not-connected", "not-bound", "couldnt-check"],
)
async def test_a_slow_allow_overtaken_by_a_newer_refusal_is_not_cached(
    overtaking: httpx.Response,
) -> None:
    release_a = asyncio.Event()
    a_asked = asyncio.Event()
    calls = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:  # A: allowed, but slow
            a_asked.set()
            await release_a.wait()
            return httpx.Response(200, json=CONNECTED)
        if calls == 2:  # B: a fresh refusal that answers first
            return overtaking
        return httpx.Response(404, json={"code": "repository_not_connected"})

    lookup = _lookup(handle)
    with workspace_scope(17):
        a = asyncio.create_task(repository_binding(REPO, lookup))
        await a_asked.wait()
        b = await repository_binding(REPO, lookup, fresh=True)
        assert not isinstance(b, Allowed)
        release_a.set()
        assert isinstance(await a, Allowed)  # A's own caller asked before the refusal
        # C, not fresh: A's allow must not be reused, so the Control Plane is asked again.
        assert await repository_binding(REPO, lookup) == NotConnected(REPO)
        assert calls == 3


async def test_a_slow_allow_with_no_newer_refusal_is_still_cached() -> None:
    release = asyncio.Event()
    calls = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await release.wait()
        return httpx.Response(200, json=CONNECTED)

    lookup = _lookup(handle)
    with workspace_scope(17):
        a = asyncio.create_task(repository_binding(REPO, lookup))
        other = asyncio.create_task(repository_binding("acme/other", lookup))
        await asyncio.sleep(0)
        release.set()
        assert isinstance(await a, Allowed)
        await other  # another repository's answer never blocks this one's cache
        assert isinstance(await repository_binding(REPO, lookup), Allowed)
        assert calls == 2


async def _slow(request: httpx.Request) -> httpx.Response:
    await asyncio.sleep(10)
    return httpx.Response(200, json=CONNECTED)


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def _down(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("down", request=request)


@pytest.mark.parametrize(
    ("handle", "reason"),
    [
        (lambda request: httpx.Response(503, json={"code": "unavailable"}), "unavailable"),
        (lambda request: httpx.Response(429, json={"code": "rate_limited"}), "rate_limited"),
        (lambda request: httpx.Response(401, json={"code": "unauthorized"}), "unauthorized"),
        (lambda request: httpx.Response(403, json={"code": "forbidden"}), "forbidden"),
        (lambda request: httpx.Response(422, json={"code": "invalid_request"}), "invalid_request"),
        (lambda request: httpx.Response(500, text="oops"), "unexpected_status"),
        (lambda request: httpx.Response(200, content=b"not json"), "invalid_answer"),
        (lambda request: httpx.Response(200, content=b"\xff\xfe"), "invalid_answer"),
        (lambda request: httpx.Response(200, json={"repository": REPO}), "invalid_answer"),
        (lambda request: httpx.Response(200, content=b"x" * 20_000), "invalid_answer"),
        (
            lambda request: httpx.Response(302, headers={"Location": "https://elsewhere.test"}),
            "unexpected_status",
        ),
        (_timeout, "timeout"),
        (_down, "unreachable"),
    ],
    ids=[
        "503",
        "429-no-retry-after",
        "401",
        "403",
        "422",
        "500",
        "not-json",
        "not-utf8",
        "malformed-body",
        "too-large",
        "redirect",
        "timeout",
        "unreachable",
    ],
)
async def test_couldnt_check_is_never_allowed_never_not_connected_and_not_cached(
    handle, reason: str
) -> None:
    calls = 0

    def counted(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return handle(request)

    lookup = _lookup(counted)
    for _ in range(2):
        assert await repository_binding(REPO, lookup) == _couldnt(reason)
    assert calls == 2


async def test_a_lookup_slower_than_its_budget_is_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(zof_repository_binding, "_TIMEOUT_SECONDS", 0.05)
    assert await _lookup(_slow).lookup(17, REPO) == _couldnt("timeout")


@pytest.mark.parametrize("status", [429, 503])
async def test_retry_after_is_honoured_before_asking_again(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = [1000.0]
    monkeypatch.setattr(zof_repository_binding.time, "monotonic", lambda: clock[0])
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(status, json={"code": "x"}, headers={"Retry-After": "30"})
        return httpx.Response(200, json=CONNECTED)

    lookup = _lookup(handle)
    with workspace_scope(17):
        first = await repository_binding(REPO, lookup)
        assert isinstance(first, CouldntCheck) and first.retry_after == 30.0
        clock[0] += 10
        # Still waiting, even for a fresh read: the Control Plane isn't asked again yet.
        waiting = await repository_binding(REPO, lookup, fresh=True)
        assert isinstance(waiting, CouldntCheck) and waiting.retry_after == 20.0
        assert waiting.message.endswith("Try again in 20 seconds.")
        assert calls == 1
        clock[0] += 21
        assert await repository_binding(REPO, lookup) == Allowed("acme/checkout", "company-a")
        assert calls == 2


@pytest.mark.parametrize("value", ["", "soon", "-5", "0", "nan"])
async def test_an_unusable_retry_after_still_couldnt_check_and_is_not_cached(value: str) -> None:
    calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, json={"code": "rate_limited"}, headers={"Retry-After": value})

    lookup = _lookup(handle)
    for _ in range(2):
        assert await repository_binding(REPO, lookup) == _couldnt("rate_limited")
    assert calls == 2


async def test_dev_only_repository_is_ignored_once_a_control_plane_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", "dev/only")
    assert await (await lookup_from_env()).lookup(0, "Dev/Only") == Allowed("dev/only", None)
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://cp.example.test")
    monkeypatch.setenv("ZOF_CONTROL_PLANE_TOKEN", "t")
    assert isinstance(await lookup_from_env(), ControlPlaneRepositories)
    monkeypatch.delenv("ZOF_CONTROL_PLANE_TOKEN")
    assert await (await lookup_from_env()).lookup(0, "dev/only") == CouldntCheck("not_configured")


@pytest.mark.parametrize(
    ("env", "repo", "expected"),
    [
        ({}, "dev/only", NotBound()),
        ({"ZOF_DEV_ONLY_VERIFICATION_REPO": "dev/only"}, "dev/only", Allowed("dev/only", None)),
        ({"ZOF_DEV_ONLY_VERIFICATION_REPO": "dev/only"}, "dev/other", NotConnected("dev/other")),
        (
            {"ZOF_CONTROL_PLANE_URL": "https://cp.example.test"},
            "dev/only",
            CouldntCheck("not_configured"),
        ),
        (
            {"ZOF_CONTROL_PLANE_URL": "http://cp.example.test", "ZOF_CONTROL_PLANE_TOKEN": "t"},
            "dev/only",
            CouldntCheck("not_configured"),
        ),
    ],
    ids=["nothing-connected", "dev-only", "dev-only-other-repo", "missing-token", "plain-http"],
)
async def test_server_configuration(
    env: dict[str, str], repo: str, expected: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert await repository_binding(repo) == expected


async def test_dev_only_repository_never_serves_another_workspace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", "dev/only")
    assert await repository_binding("dev/only") == Allowed("dev/only", None)
    lookup = await lookup_from_env()
    assert isinstance(lookup, FixedRepositories) and lookup.workspace_problem(0) is None
    with workspace_scope(17):
        assert await repository_binding("dev/only") == NotBound()
    assert lookup.workspace_problem(17) == NotBound()


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        ({}, None),
        ({"zof_neutral.sandbox.repo.0": "https://github.com/Acme/Checkout"}, "acme/checkout"),
        (
            {"zof_neutral.sandbox.repo.0": "https://github.com/acme/checkout.git#main"},
            "acme/checkout",
        ),
        ({"zof_neutral.sandbox.repo.0": "git@github.com:acme/checkout.git"}, "acme/checkout"),
        ({"zof_neutral.sandbox.repo": "https://github.com/acme/checkout"}, "acme/checkout"),
        (
            {
                "zof_neutral.sandbox.repo.0": "https://github.com/acme/checkout",
                "zof_neutral.sandbox.repo.1": "https://github.com/acme/ledger",
            },
            None,
        ),
        (
            {
                "zof_neutral.sandbox.repo.0": "https://github.com/acme/checkout",
                "zof_neutral.sandbox.repo.1": "https://gitlab.com/acme/ledger",
            },
            "acme/checkout",
        ),
        ({"zof_neutral.sandbox.repo.0": "https://gitlab.com/acme/checkout"}, None),
    ],
    ids=["none", "https", "branch", "ssh", "legacy", "two-repos", "one-github", "gitlab"],
)
def test_session_repository_is_the_one_github_workspace_repo(
    labels: dict[str, str], expected: str | None
) -> None:
    assert session_repository(labels) == expected
