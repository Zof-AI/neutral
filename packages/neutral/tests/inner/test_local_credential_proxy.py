"""The local credential proxy: routing, session auth, fail-closed refusals and no secret leaks."""

from __future__ import annotations

import base64
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest

from zof_neutral.inner.local_credential_proxy import (
    CredentialProxyApp,
    LocalCredentialProxy,
    Upstream,
    anthropic,
    bind_loopback,
    bind_unix,
    git_https,
    openai_compatible,
)

REAL = "real-upstream-secret-4f9c"
SESSION = "s" * 40


def _static(value: str) -> Callable[[], str]:
    return lambda: value


class _Upstream:
    """Records what reached the upstream so tests can check headers and URLs."""

    def __init__(self, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._status = status
        self._headers = headers or {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        # A stream, as on the wire; bytes content would arrive pre-read.
        return httpx.Response(self._status, headers=self._headers, stream=_Body(b'{"ok":true}'))


class _Body(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._data


def _client(
    upstreams: list[Upstream], recorder: Callable[[httpx.Request], httpx.Response]
) -> httpx.AsyncClient:
    app = CredentialProxyApp(
        upstreams, session_token=SESSION, transport=httpx.MockTransport(recorder)
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://proxy")


async def test_openai_compatible_gets_bearer_and_keeps_path_and_query() -> None:
    upstream = _Upstream()
    async with _client(
        [openai_compatible("model", "https://models.example/v1", _static(REAL))], upstream
    ) as client:
        response = await client.post(
            "/model/chat/completions?stream=true",
            headers={"authorization": f"Bearer {SESSION}", "cookie": "a=b"},
            json={"model": "m"},
        )
    assert response.status_code == 200
    (sent,) = upstream.requests
    assert str(sent.url) == "https://models.example/v1/chat/completions?stream=true"
    assert sent.headers["authorization"] == f"Bearer {REAL}"
    assert "cookie" not in sent.headers
    assert json.loads(sent.content) == {"model": "m"}


async def test_anthropic_gets_x_api_key_and_no_client_authorization() -> None:
    upstream = _Upstream()
    async with _client([anthropic("claude", _static(REAL))], upstream) as client:
        response = await client.post(
            "/claude/v1/messages",
            headers={"x-api-key": SESSION, "anthropic-version": "2023-06-01"},
            content=b"{}",
        )
    assert response.status_code == 200
    (sent,) = upstream.requests
    assert str(sent.url) == "https://api.anthropic.com/v1/messages"
    assert sent.headers["x-api-key"] == REAL
    assert sent.headers["anthropic-version"] == "2023-06-01"
    assert "authorization" not in sent.headers


async def test_git_gets_basic_auth_and_accepts_the_token_as_a_password() -> None:
    upstream = _Upstream()
    presented = base64.b64encode(f"git:{SESSION}".encode()).decode()
    async with _client([git_https("git", _static(REAL))], upstream) as client:
        response = await client.get(
            "/git/acme/app.git/info/refs?service=git-upload-pack",
            headers={"authorization": f"Basic {presented}"},
        )
    assert response.status_code == 200
    (sent,) = upstream.requests
    assert str(sent.url) == "https://github.com/acme/app.git/info/refs?service=git-upload-pack"
    expected = base64.b64encode(f"x-access-token:{REAL}".encode()).decode()
    assert sent.headers["authorization"] == f"Basic {expected}"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": "Bearer wrong-token"},
        {"x-api-key": "wrong"},
        {"authorization": "Basic !!notbase64"},
        {"authorization": f"Token {SESSION}"},
    ],
)
async def test_missing_or_wrong_session_token_is_refused(headers: dict[str, str]) -> None:
    upstream = _Upstream()
    async with _client(
        [openai_compatible("model", "https://models.example", _static(REAL))], upstream
    ) as client:
        response = await client.get("/model/models", headers=headers)
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "session_token_invalid"}}
    assert upstream.requests == []


async def test_unknown_upstream_fails_closed() -> None:
    upstream = _Upstream()
    async with _client(
        [openai_compatible("model", "https://models.example", _static(REAL))], upstream
    ) as client:
        named = await client.get("/other/x", headers={"authorization": f"Bearer {SESSION}"})
        root = await client.get("/", headers={"authorization": f"Bearer {SESSION}"})
        anonymous = await client.get("/other/x")
    assert named.status_code == 404 and named.json()["error"]["code"] == "unknown_upstream"
    assert root.status_code == 404
    # Without a token the table stays private.
    assert anonymous.status_code == 401
    assert upstream.requests == []


async def test_dot_segments_are_refused() -> None:
    upstream = _Upstream()
    async with _client(
        [openai_compatible("model", "https://models.example/v1", _static(REAL))], upstream
    ) as client:
        response = await client.get(
            "/model/a/%2E%2E/b", headers={"authorization": f"Bearer {SESSION}"}
        )
    assert response.status_code in (400, 404)
    assert upstream.requests == []


@pytest.mark.parametrize("value", ["", "  ", "two\nlines"])
async def test_unusable_secret_is_a_503(value: str) -> None:
    upstream = _Upstream()
    async with _client(
        [openai_compatible("model", "https://models.example", _static(value))], upstream
    ) as client:
        response = await client.get("/model/m", headers={"authorization": f"Bearer {SESSION}"})
    assert response.status_code == 503
    assert response.headers["retry-after"]
    assert upstream.requests == []


async def test_a_failing_source_is_a_503_that_quotes_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken() -> str:
        raise RuntimeError(f"could not read {REAL}")

    upstream = _Upstream()
    caplog.set_level(logging.DEBUG)
    async with _client(
        [openai_compatible("model", "https://models.example", broken)], upstream
    ) as client:
        response = await client.get("/model/m", headers={"authorization": f"Bearer {SESSION}"})
    assert response.status_code == 503
    assert response.json() == {"error": {"code": "credential_unavailable"}}
    assert REAL not in response.text and REAL not in caplog.text
    assert upstream.requests == []


async def test_unreachable_upstream_is_a_502() -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    async with _client(
        [openai_compatible("model", "https://models.example", _static(REAL))], down
    ) as client:
        response = await client.get("/model/m", headers={"authorization": f"Bearer {SESSION}"})
    assert response.status_code == 502
    assert response.headers["retry-after"]


async def test_upstream_cookies_do_not_reach_the_harness() -> None:
    upstream = _Upstream(headers={"set-cookie": "s=1", "x-request-id": "r1"})
    async with _client(
        [openai_compatible("model", "https://models.example", _static(REAL))], upstream
    ) as client:
        response = await client.get("/model/m", headers={"authorization": f"Bearer {SESSION}"})
    assert "set-cookie" not in response.headers
    assert response.headers["x-request-id"] == "r1"


async def test_logs_hold_neither_the_key_nor_the_session_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    upstream = _Upstream()
    async with _client(
        [openai_compatible("model", "https://models.example", _static(REAL))], upstream
    ) as client:
        await client.post(
            "/model/responses?key=q", headers={"authorization": f"Bearer {SESSION}"}, content=b"{}"
        )
        await client.get("/nope", headers={"authorization": f"Bearer {SESSION}"})
    assert caplog.records
    assert REAL not in caplog.text and SESSION not in caplog.text


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"name": "m", "base_url": "http://models.example"}, "https"),
        ({"name": "m", "base_url": "https://u:p@models.example"}, "plain origin"),
        ({"name": "m", "base_url": "https://models.example?x=1"}, "plain origin"),
        ({"name": "Bad_Name", "base_url": "https://models.example"}, "name"),
        ({"name": "m", "base_url": "https://models.example", "auth": "basic"}, "username"),
    ],
)
def test_upstream_config_is_validated(kwargs: dict[str, str], message: str) -> None:
    fields = {"auth": "bearer", "secret": _static(REAL), **kwargs}
    with pytest.raises(ValueError, match=message):
        Upstream(**fields)  # type: ignore[arg-type]


def test_loopback_http_upstream_is_allowed_for_local_runs() -> None:
    assert openai_compatible("m", "http://127.0.0.1:8080/v1", _static(REAL)).name == "m"


def test_duplicate_names_and_short_tokens_are_refused() -> None:
    upstream = openai_compatible("m", "https://models.example", _static(REAL))
    with pytest.raises(ValueError, match="duplicate"):
        CredentialProxyApp([upstream, upstream], session_token=SESSION)
    with pytest.raises(ValueError, match="too short"):
        CredentialProxyApp([upstream], session_token="short")


def test_bind_loopback_listens_on_127_0_0_1_only() -> None:
    sock = bind_loopback()
    try:
        assert sock.getsockname()[0] == "127.0.0.1"
    finally:
        sock.close()


@pytest.fixture
def socket_path() -> Iterator[Path]:
    # macOS caps AF_UNIX paths near 104 bytes, and its per-user temp dir is long.
    directory = Path(tempfile.mkdtemp(dir="/tmp"))
    yield directory / "p.sock"
    shutil.rmtree(directory, ignore_errors=True)


def test_bind_unix_is_owner_only(socket_path: Path) -> None:
    path = socket_path
    sock = bind_unix(path)
    try:
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        sock.close()


class _RecordingHandler(BaseHTTPRequestHandler):
    seen: list[str] = []

    def do_POST(self) -> None:
        type(self).seen.append(self.headers.get("authorization", ""))
        length = int(self.headers.get("content-length", "0"))
        self.rfile.read(length)
        body = b'{"ok":true}'
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


_CHILD = r"""
import json, os, sys, urllib.request
request = urllib.request.Request(
    os.environ["OPENAI_BASE_URL"] + "/chat/completions",
    data=b"{}",
    headers={"authorization": "Bearer " + os.environ["OPENAI_API_KEY"],
             "content-type": "application/json"},
)
with urllib.request.urlopen(request, timeout=20) as response:
    status = response.status
with open("seen.json", "w") as out:
    json.dump({"status": status, "env": dict(os.environ), "argv": sys.argv}, out)
"""


def test_a_harness_process_reaches_the_upstream_without_holding_the_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _RecordingHandler.seen = []
    server = HTTPServer(("127.0.0.1", 0), _RecordingHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proxy = LocalCredentialProxy(
        [openai_compatible("model", f"http://127.0.0.1:{server.server_port}/v1", _static(REAL))]
    )
    proxy.start()
    try:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "OPENAI_BASE_URL": proxy.url_for("model"),
            "OPENAI_API_KEY": proxy.session_token,
        }
        argv = [sys.executable, "-I", "-c", _CHILD]
        completed = subprocess.run(
            argv, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, check=False
        )
    finally:
        proxy.stop()
        server.shutdown()

    assert completed.returncode == 0, completed.stderr
    seen = json.loads((tmp_path / "seen.json").read_text())
    assert seen["status"] == 200
    assert _RecordingHandler.seen == [f"Bearer {REAL}"]
    assert all(REAL not in value for value in seen["env"].values())
    assert all(REAL not in arg for arg in [*argv, *seen["argv"]])
    assert REAL not in completed.stdout + completed.stderr
    assert all(REAL not in p.read_text() for p in tmp_path.iterdir() if p.is_file())
    assert REAL not in caplog.text and proxy.session_token not in caplog.text


def test_serves_over_a_unix_socket(socket_path: Path) -> None:
    _RecordingHandler.seen = []
    server = HTTPServer(("127.0.0.1", 0), _RecordingHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    path = socket_path
    proxy = LocalCredentialProxy(
        [openai_compatible("model", f"http://127.0.0.1:{server.server_port}", _static(REAL))],
        sock=bind_unix(path),
    )
    proxy.start()
    try:
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(path)), timeout=20) as client:
            response = client.post(
                f"{proxy.base_url}/model/x",
                headers={"authorization": f"Bearer {proxy.session_token}"},
                content=b"{}",
            )
    finally:
        proxy.stop()
        server.shutdown()
    assert response.status_code == 200
    assert _RecordingHandler.seen == [f"Bearer {REAL}"]
