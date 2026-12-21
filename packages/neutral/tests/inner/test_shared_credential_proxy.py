"""One listener for many boxes: each box reaches only its own routes, with its own token."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from zof_neutral.inner.local_credential_proxy import (
    CredentialProxyRouter,
    SharedCredentialProxy,
    Upstream,
    bind_loopback,
    openai_compatible,
)

REAL_A = "real-key-for-box-a-7d1e"
REAL_B = "real-key-for-box-b-90c2"


class _Recorder:
    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, stream=_Body(b'{"ok":true}'))


class _Body(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._data


def _model(secret: str) -> list[Upstream]:
    value: Callable[[], str] = lambda: secret  # noqa: E731
    return [openai_compatible("model-1", "https://models.example/v1", value)]


def _client(router: CredentialProxyRouter) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=router), base_url="http://proxy")


async def test_each_box_reaches_its_upstream_with_its_own_key() -> None:
    recorder = _Recorder()
    router = CredentialProxyRouter(transport=httpx.MockTransport(recorder))
    box_a = router.add(_model(REAL_A))
    box_b = router.add(_model(REAL_B))
    async with _client(router) as client:
        response = await client.post(
            f"/{box_a.route}/model-1/chat/completions",
            headers={"authorization": f"Bearer {box_a.session_token}"},
            json={},
        )
        assert response.status_code == 200
        response = await client.post(
            f"/{box_b.route}/model-1/chat/completions",
            headers={"authorization": f"Bearer {box_b.session_token}"},
            json={},
        )
        assert response.status_code == 200
    assert [r.headers["authorization"] for r in recorder.requests] == [
        f"Bearer {REAL_A}",
        f"Bearer {REAL_B}",
    ]
    assert [r.url.path for r in recorder.requests] == ["/v1/chat/completions"] * 2


async def test_a_box_token_does_not_open_another_box_route() -> None:
    recorder = _Recorder()
    router = CredentialProxyRouter(transport=httpx.MockTransport(recorder))
    box_a = router.add(_model(REAL_A))
    box_b = router.add(_model(REAL_B))
    async with _client(router) as client:
        response = await client.post(
            f"/{box_b.route}/model-1/chat/completions",
            headers={"authorization": f"Bearer {box_a.session_token}"},
            json={},
        )
    assert response.status_code == 401
    assert recorder.requests == []


@pytest.mark.parametrize("path", ["/", "/nope/model-1/x", "/model-1/chat/completions"])
async def test_an_unknown_route_looks_like_a_bad_token(path: str) -> None:
    recorder = _Recorder()
    router = CredentialProxyRouter(transport=httpx.MockTransport(recorder))
    box = router.add(_model(REAL_A))
    async with _client(router) as client:
        response = await client.get(path, headers={"authorization": f"Bearer {box.session_token}"})
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "session_token_invalid"}}
    assert recorder.requests == []


async def test_a_stopped_box_route_is_gone() -> None:
    recorder = _Recorder()
    router = CredentialProxyRouter(transport=httpx.MockTransport(recorder))
    box = router.add(_model(REAL_A))
    box.stop()
    async with _client(router) as client:
        response = await client.get(
            f"/{box.route}/model-1/models",
            headers={"authorization": f"Bearer {box.session_token}"},
        )
    assert response.status_code == 401
    assert recorder.requests == []


async def test_the_path_after_the_route_is_still_checked() -> None:
    recorder = _Recorder()
    router = CredentialProxyRouter(transport=httpx.MockTransport(recorder))
    box = router.add(_model(REAL_A))
    async with _client(router) as client:
        response = await client.get(
            f"/{box.route}/model-1/%2e%2e/secret",
            headers={"authorization": f"Bearer {box.session_token}"},
        )
    assert response.status_code == 400
    assert recorder.requests == []


def test_routes_and_tokens_are_unguessable_and_distinct() -> None:
    router = CredentialProxyRouter()
    boxes = [router.add(_model(REAL_A)) for _ in range(3)]
    assert len({box.route for box in boxes}) == 3
    assert len({box.session_token for box in boxes}) == 3
    assert all(len(box.route) >= 32 and len(box.session_token) >= 32 for box in boxes)


def test_serves_boxes_on_one_listener() -> None:
    recorder = _Recorder()
    sock = bind_loopback()
    shared = SharedCredentialProxy(sock, transport=httpx.MockTransport(recorder))
    shared.start()
    try:
        box = shared.add(_model(REAL_A))
        host, port = sock.getsockname()[:2]
        response = httpx.get(
            f"http://{host}:{port}/{box.route}/model-1/models",
            headers={"authorization": f"Bearer {box.session_token}"},
            timeout=10,
        )
        assert response.status_code == 200
        assert recorder.requests[0].headers["authorization"] == f"Bearer {REAL_A}"
        box.stop()
        response = httpx.get(
            f"http://{host}:{port}/{box.route}/model-1/models",
            headers={"authorization": f"Bearer {box.session_token}"},
            timeout=10,
        )
        assert response.status_code == 401
    finally:
        shared.stop()
