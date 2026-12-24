"""Git token sources for the credential proxy: one-repo, cached, and refused when unsure."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from zof_neutral.inner.git_token_sources import (
    ControlPlaneGitTokens,
    GitToken,
    GitTokenUnavailable,
    LateGitTokens,
    OwnerGitTokens,
    repository_upstream,
)
from zof_neutral.inner.local_credential_proxy import CredentialProxyApp

REPO = "acme/widgets"
MINTED = "ghs_fake_minted_token_0001"
SESSION = "s" * 40


def _answer(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "schema_version": 1,
        "token": MINTED,
        "git_username": "x-access-token",
        "repository": REPO,
        "repository_id": 7,
        "access": "read",
        "permissions": {"contents": "read", "metadata": "read"},
        "expires_at": "2026-12-21T12:00:00Z",
        "expires_in": 3600,
        "issue_id": "00000000-0000-0000-0000-000000000001",
    }
    body.update(overrides)
    return body


class _ControlPlane:
    """A fake broker that records each call and answers from a queue."""

    def __init__(self, *answers: tuple[int, object]) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._answers = list(answers)

    async def post(self, path: str, body: bytes) -> tuple[int, object, float | None]:
        self.calls.append((path, json.loads(body)))
        status, payload = self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]
        return status, payload, None


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_mints_a_read_token_for_one_repo_of_the_bound_workspace() -> None:
    broker = _ControlPlane((201, _answer()))
    source = ControlPlaneGitTokens(broker.post, 42, clock=_Clock())
    token = await source.token(REPO)
    assert token.token == MINTED
    assert broker.calls == [
        ("/internal/neutral/workspaces/42/git-tokens", {"repository": REPO, "access": "read"})
    ]


async def test_reuses_a_token_until_five_minutes_before_it_expires() -> None:
    clock = _Clock()
    broker = _ControlPlane((201, _answer()))
    source = ControlPlaneGitTokens(broker.post, 42, clock=clock)
    await source.token(REPO)
    clock.now += 3600 - 301
    await source.token("ACME/widgets")
    assert len(broker.calls) == 1
    clock.now += 2
    await source.token(REPO)
    assert len(broker.calls) == 2


async def test_concurrent_requests_for_one_repo_mint_once() -> None:
    broker = _ControlPlane((201, _answer()))
    source = ControlPlaneGitTokens(broker.post, 42, clock=_Clock())
    await asyncio.gather(*(source.token(REPO) for _ in range(5)))
    assert len(broker.calls) == 1


@pytest.mark.parametrize(
    ("status", "payload", "code"),
    [
        (404, {"code": "workspace_not_bound", "detail": "x"}, "workspace_not_bound"),
        (404, {"code": "repository_not_connected", "detail": "x"}, "repository_not_connected"),
        (409, {"code": "git_permission_not_granted", "detail": "x"}, "git_permission_not_granted"),
        (429, {"code": "rate_limited", "detail": "x"}, "rate_limited"),
        (503, {"code": "not_configured", "detail": "x"}, "unavailable"),
        (500, None, "unavailable"),
        (200, _answer(), "unavailable"),
    ],
)
async def test_refusals_carry_only_a_known_code(status: int, payload: object, code: str) -> None:
    source = ControlPlaneGitTokens(_ControlPlane((status, payload)).post, 42, clock=_Clock())
    with pytest.raises(GitTokenUnavailable) as caught:
        await source.token(REPO)
    assert caught.value.code == code


@pytest.mark.parametrize(
    "answer",
    [
        _answer(repository="acme/other"),
        _answer(expires_in=7200),
        _answer(expires_in=0),
        _answer(expires_in="3600"),
        _answer(git_username="someone"),
        _answer(schema_version=2),
        _answer(token="has space"),
        _answer(token=None),
        ["not", "a", "mapping"],
    ],
)
async def test_an_answer_for_another_repo_or_too_long_a_life_is_never_used(answer: object) -> None:
    source = ControlPlaneGitTokens(_ControlPlane((201, answer)).post, 42, clock=_Clock())
    with pytest.raises(GitTokenUnavailable):
        await source.token(REPO)


async def test_a_transport_fault_is_a_refusal_that_quotes_nothing() -> None:
    async def broken(path: str, body: bytes) -> tuple[int, object, float | None]:
        raise httpx.ConnectError(f"boom {MINTED}")

    with pytest.raises(GitTokenUnavailable) as caught:
        await ControlPlaneGitTokens(broken, 42).token(REPO)
    assert MINTED not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(
    "repository", ["acme", "acme/../x", "acme/..", "acme/.", "acme/w idgets", "/acme/w", ""]
)
async def test_a_malformed_repository_is_refused_before_any_call(repository: str) -> None:
    broker = _ControlPlane((201, _answer()))
    with pytest.raises(GitTokenUnavailable):
        await ControlPlaneGitTokens(broker.post, 42).token(repository)
    assert broker.calls == []


async def test_owner_source_uses_the_owner_connection_and_refuses_without_one() -> None:
    assert (await OwnerGitTokens(lambda: {"token": "gho_owner_token"}).token(REPO)).token == (
        "gho_owner_token"
    )
    with pytest.raises(GitTokenUnavailable) as caught:
        await OwnerGitTokens(lambda: None).token(REPO)
    assert caught.value.code == "github_not_connected"


class _Body(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"001e# service=git-upload-pack\n"


async def test_the_proxy_reaches_only_its_repo_with_the_minted_token() -> None:
    seen: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, stream=_Body())

    class _Fixed:
        async def token(self, repository: str) -> GitToken:
            assert repository == REPO
            return GitToken(token=MINTED, expires_at=1e12)

    app = CredentialProxyApp(
        [repository_upstream("repo-1", REPO, _Fixed())],
        session_token=SESSION,
        transport=httpx.MockTransport(github),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy"
    ) as client:
        ok = await client.get(
            "/repo-1/info/refs?service=git-upload-pack",
            headers={"authorization": f"Bearer {SESSION}"},
        )
        escape = await client.get(
            "/repo-1/%2E%2E/other.git/info/refs", headers={"authorization": f"Bearer {SESSION}"}
        )
        other = await client.get(
            "/repo-2/info/refs", headers={"authorization": f"Bearer {SESSION}"}
        )
    assert ok.status_code == 200
    assert escape.status_code == 400
    assert other.status_code == 404
    (sent,) = seen
    assert str(sent.url) == (
        "https://github.com/acme/widgets.git/info/refs?service=git-upload-pack"
    )
    expected = base64.b64encode(f"x-access-token:{MINTED}".encode()).decode()
    assert sent.headers["authorization"] == f"Basic {expected}"


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (409, {"code": "installation_not_active"}),
        (409, {"code": "git_permission_not_granted"}),
        (429, {"code": "rate_limited"}),
        (503, {"code": "unavailable"}),
        (401, {"code": "unauthorized"}),
        (403, {"code": "instance_credential_required"}),
        (500, None),
        (404, None),
        # Only a 404 says "not connected"; the same word on another answer is not trusted.
        (503, {"code": "repository_not_connected"}),
        (500, {"code": "workspace_not_bound"}),
    ],
)
async def test_a_refused_mint_is_a_503_at_the_proxy_without_the_cause(
    status: int, payload: object
) -> None:
    source = ControlPlaneGitTokens(_ControlPlane((status, payload)).post, 42)
    app = CredentialProxyApp(
        [repository_upstream("repo-1", REPO, source)],
        session_token=SESSION,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy"
    ) as client:
        response = await client.get(
            "/repo-1/info/refs", headers={"authorization": f"Bearer {SESSION}"}
        )
    assert response.status_code == 503
    assert response.headers["retry-after"]
    assert response.json() == {"error": {"code": "credential_unavailable"}}


async def _through_proxy(
    source: Any, github: Any, *, method: str = "GET", path: str = "/repo-1/info/refs"
) -> httpx.Response:
    app = CredentialProxyApp(
        [repository_upstream("repo-1", REPO, source)],
        session_token=SESSION,
        transport=httpx.MockTransport(github),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy"
    ) as client:
        return await client.request(
            method, path, headers={"authorization": f"Bearer {SESSION}", "cookie": "a=b"}
        )


async def _never_connected() -> Any:
    raise GitTokenUnavailable("zof_not_connected")


async def _setup_incomplete() -> Any:
    raise GitTokenUnavailable("zof_setup_incomplete")


_NOT_CONNECTED = [
    pytest.param(
        lambda: ControlPlaneGitTokens(
            _ControlPlane((404, {"code": "repository_not_connected"})).post, 42
        ),
        "Check its name",
        id="repository",
    ),
    pytest.param(
        lambda: ControlPlaneGitTokens(
            _ControlPlane((404, {"code": "workspace_not_bound"})).post, 42
        ),
        "press Connect to Zof on the Tests page",
        id="workspace",
    ),
    pytest.param(
        lambda: LateGitTokens(_never_connected),
        "press Connect to Zof on the Tests page",
        id="server",
    ),
    pytest.param(
        lambda: LateGitTokens(_setup_incomplete),
        "ZOF_NEUTRAL_CREDENTIAL_CIPHER",
        id="setup",
    ),
    pytest.param(lambda: OwnerGitTokens(lambda: None), "Connect GitHub in Settings", id="owner"),
]


@pytest.mark.parametrize(("source", "_says"), _NOT_CONNECTED)
async def test_a_repo_that_isnt_connected_is_read_without_any_credential(source, _says) -> None:
    seen: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, stream=_Body())

    response = await _through_proxy(source(), github)
    assert response.status_code == 200
    assert response.content == b"001e# service=git-upload-pack\n"
    (sent,) = seen
    assert not {"authorization", "cookie", "proxy-authorization"} & set(sent.headers)
    assert SESSION not in str(sent.headers) and sent.url.userinfo == b""


@pytest.mark.parametrize("answer", [401, 403, 404])
@pytest.mark.parametrize(("source", "says"), _NOT_CONNECTED)
async def test_a_repo_github_wont_open_says_what_to_connect(source, says, answer) -> None:
    def github(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            answer, headers={"www-authenticate": "Basic"}, text=f"GitHub's own words {answer}"
        )

    response = await _through_proxy(source(), github)
    # The same answer whatever GitHub said, and no 401: git would ask the box for a password.
    assert response.status_code == 403
    assert "www-authenticate" not in response.headers
    assert response.headers["content-type"].startswith("text/plain")
    assert says in response.text
    assert "GitHub's own words" not in response.text and REPO not in response.text


async def test_a_credentialed_answer_from_github_is_passed_on_as_it_is() -> None:
    response = await _through_proxy(
        OwnerGitTokens(lambda: {"token": "gho_owner_token"}),
        lambda _request: httpx.Response(404, stream=_Body()),
    )
    assert response.status_code == 404
    assert response.content == b"001e# service=git-upload-pack\n"


@pytest.mark.parametrize(("source", "_says"), _NOT_CONNECTED)
async def test_nothing_is_pushed_without_a_credential(source, _says) -> None:
    def github(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("no push may leave the server")

    response = await _through_proxy(
        source(), github, method="POST", path="/repo-1/git-receive-pack"
    )
    assert response.status_code == 403


async def test_not_connected_is_asked_once_for_the_requests_of_one_clone() -> None:
    broker = _ControlPlane((404, {"code": "repository_not_connected"}), (201, _answer()))
    clock = _Clock()
    source = ControlPlaneGitTokens(broker.post, 42, clock=clock)
    for _ in range(3):
        with pytest.raises(GitTokenUnavailable):
            await source.token(REPO)
    assert len(broker.calls) == 1
    # Connecting it applies soon after, with no restart.
    clock.now += 31
    assert (await source.token(REPO)).token == MINTED


async def test_a_late_source_connects_without_a_restart() -> None:
    answers: list[Any] = [
        GitTokenUnavailable("zof_not_connected"),
        ControlPlaneGitTokens(_ControlPlane((201, _answer())).post, 42),
    ]

    async def resolve() -> Any:
        found = answers.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    source = LateGitTokens(resolve)
    with pytest.raises(GitTokenUnavailable):
        await source.token(REPO)
    assert (await source.token(REPO)).token == MINTED
    # Found once, kept: a third resolve would have nothing to pop.
    assert (await source.token(REPO)).token == MINTED


def _github_down() -> None:
    raise RuntimeError("refresh failed")


@pytest.mark.parametrize("resolve", [_github_down, lambda: {"token": None}, dict])
async def test_a_linked_github_that_cant_answer_is_a_503_not_unlinked(resolve) -> None:
    def github(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("an outage is refused, not read without a credential")

    response = await _through_proxy(OwnerGitTokens(resolve), github)
    assert response.status_code == 503
    assert response.headers["retry-after"]
    assert response.json() == {"error": {"code": "credential_unavailable"}}


def test_no_answer_offers_connect_where_connect_is_blocked() -> None:
    from zof_neutral.inner.git_token_sources import _UNSIGNED

    assert "press Connect" not in _UNSIGNED["zof_setup_incomplete"]


async def test_a_broken_zof_connection_says_so_and_never_reaches_github() -> None:
    async def broken() -> Any:
        raise GitTokenUnavailable("zof_connection_broken")

    def github(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("a broken connection is refused, not read without a credential")

    response = await _through_proxy(LateGitTokens(broken), github)
    assert response.status_code == 503
    assert "Zof connection isn't working" in response.text
    assert "files already here are safe" in response.text


def test_repository_upstream_refuses_a_malformed_repository() -> None:
    with pytest.raises(ValueError, match="owner/name"):
        repository_upstream("repo-1", "acme/../x", ControlPlaneGitTokens(_ControlPlane().post, 1))


@pytest.mark.parametrize(
    ("method", "path", "allowed"),
    [
        ("GET", "/repo-1/info/refs?service=git-upload-pack", True),
        ("POST", "/repo-1/git-upload-pack", True),
        ("GET", "/repo-1/objects/info/packs", True),
        ("GET", "/repo-1/info/refs?service=git-receive-pack", False),
        ("POST", "/repo-1/git-receive-pack", False),
        ("PUT", "/repo-1/objects/ab/cdef", False),
        ("DELETE", "/repo-1/info/refs", False),
    ],
)
async def test_a_repo_route_is_read_only_so_a_box_cannot_push(
    method: str, path: str, allowed: bool
) -> None:
    seen: list[httpx.Request] = []

    def github(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, stream=_Body())

    class _Fixed:
        async def token(self, repository: str) -> GitToken:
            return GitToken(token=MINTED, expires_at=1e12)

    app = CredentialProxyApp(
        [repository_upstream("repo-1", REPO, _Fixed())],
        session_token=SESSION,
        transport=httpx.MockTransport(github),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://proxy"
    ) as client:
        response = await client.request(
            method, path, headers={"authorization": f"Bearer {SESSION}"}
        )
    if allowed:
        assert response.status_code == 200
        assert len(seen) == 1
    else:
        assert response.status_code == 403
        assert response.json() == {"error": {"code": "request_not_permitted"}}
        assert seen == []


async def test_write_is_allowed_only_when_asked_for() -> None:
    upstream = repository_upstream("repo-1", REPO, OwnerGitTokens(lambda: None), write=True)
    assert upstream.permits is None


LAND_REASON = "0123456789abcdef0123456789abcdef#refs/heads/neutral/room-1/combined"


async def test_a_write_token_is_minted_for_one_land_and_never_cached() -> None:
    broker = _ControlPlane((201, _answer(access="write")))
    source = ControlPlaneGitTokens(broker.post, 42, clock=_Clock())
    first = await source.write_token(REPO, reason=LAND_REASON)
    await source.write_token(REPO, reason=LAND_REASON)
    assert first.token == MINTED
    assert len(broker.calls) == 2
    path, body = broker.calls[0]
    assert path == "/internal/neutral/workspaces/42/git-tokens"
    assert body == {
        "repository": REPO,
        "access": "write",
        "reason": {"kind": "land", "ref": LAND_REASON},
    }


async def test_a_read_token_is_never_used_to_write() -> None:
    broker = _ControlPlane((201, _answer(access="read")))
    source = ControlPlaneGitTokens(broker.post, 42, clock=_Clock())
    with pytest.raises(GitTokenUnavailable) as raised:
        await source.write_token(REPO, reason=LAND_REASON)
    assert raised.value.code == "unavailable"


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (409, "fix_app_not_installed"),
        (409, "git_permission_not_granted"),
        (503, "not_configured"),
        (429, "rate_limited"),
        (404, "workspace_not_bound"),
        (422, "write_reason_required"),
        (500, "something_new"),
    ],
)
async def test_a_refused_write_names_only_known_codes(status: int, code: str) -> None:
    source = ControlPlaneGitTokens(_ControlPlane((status, {"code": code})).post, 42)
    with pytest.raises(GitTokenUnavailable) as raised:
        await source.write_token(REPO, reason=LAND_REASON)
    known = code not in ("write_reason_required", "something_new")
    assert raised.value.code == (code if known else "unavailable")


@pytest.mark.parametrize("reason", ["", "x" * 201, "land id with spaces", "a\nb"])
async def test_a_reason_the_control_plane_would_refuse_is_never_sent(reason: str) -> None:
    broker = _ControlPlane((201, _answer(access="write")))
    source = ControlPlaneGitTokens(broker.post, 42)
    with pytest.raises(GitTokenUnavailable) as raised:
        await source.write_token(REPO, reason=reason)
    assert raised.value.code == "unavailable"
    assert broker.calls == []
