"""Land from a sandbox box: its origin is the box's own credential-proxy route, over plain http."""

from __future__ import annotations

import asyncio
import os
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from zof_neutral.host.identity_env import GIT_PROXY_URL_ENV_VAR, MANAGED_SANDBOX_ENV_VAR
from zof_neutral.inner.git_token_sources import GitToken, repository_upstream
from zof_neutral.inner.git_write_window import GitWriteGate
from zof_neutral.inner.local_credential_proxy import LocalCredentialProxy
from zof_neutral.runner.neutral_room_git import RoomGitError, publish, push_combined

REPO = "acme/app"
BRANCH = "neutral/room-1/combined"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class _GitBackend(BaseHTTPRequestHandler):
    """A fake upstream: Git smart HTTP served by ``git http-backend`` over a folder of repos."""

    root: Path

    def _serve(self) -> None:
        path, _, query = self.path.partition("?")
        length = int(self.headers.get("content-length") or 0)
        body = self.rfile.read(length) if length else b""
        env = {
            "PATH": os.environ["PATH"],
            "GIT_PROJECT_ROOT": str(self.root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "REMOTE_USER": "fake",
            "REQUEST_METHOD": self.command,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_TYPE": self.headers.get("content-type") or "",
            "CONTENT_LENGTH": str(len(body)),
            "HTTP_CONTENT_ENCODING": self.headers.get("content-encoding") or "",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        done = subprocess.run(
            ["git", "http-backend"], input=body, env=env, capture_output=True, check=False
        )
        head, _, payload = done.stdout.partition(b"\r\n\r\n")
        status = 200
        headers = []
        for line in head.decode().split("\r\n"):
            name, _, value = line.partition(":")
            if name.lower() == "status":
                status = int(value.strip().split()[0])
            elif name:
                headers.append((name, value.strip()))
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _serve
    do_POST = _serve

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def upstream(tmp_path) -> Iterator[tuple[str, Path]]:
    root = tmp_path / "upstream"
    bare = root / f"{REPO}.git"
    bare.parent.mkdir(parents=True)
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    handler = type("Backend", (_GitBackend,), {"root": root})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", bare
    finally:
        server.shutdown()
        server.server_close()


class _Tokens:
    async def token(self, repository: str) -> GitToken:
        return GitToken("fake-read", 1e12)

    async def write_token(self, repository: str, *, reason: str) -> GitToken:
        return GitToken("fake-write", 1e12)


async def _clean(body: bytes, remote: str, token: str) -> list[str]:
    return []


@pytest.fixture
def box(tmp_path, upstream, monkeypatch):
    """A box: global git config routes github.com through its proxy, as the launcher sets it."""
    origin, bare = upstream
    gate = GitWriteGate(REPO, _Tokens(), sandbox_id="sbx-1", origin=origin, inspect=_clean)
    route = repository_upstream("repo-1", REPO, _Tokens(), origin=origin, gate=gate)
    proxy = LocalCredentialProxy([route])
    proxy.start()
    base = proxy.base_url
    config = tmp_path / "global.gitconfig"
    config.write_text(
        f'[url "{base}/repo-1"]\n\tinsteadOf = https://github.com/{REPO}.git\n'
        f'[http "{base}/"]\n\textraHeader = Authorization: Bearer {proxy.session_token}\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv(MANAGED_SANDBOX_ENV_VAR, "1")
    monkeypatch.setenv(GIT_PROXY_URL_ENV_VAR, base)
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "app.py").write_text("print('hi')\n")
    _git(work, "add", "app.py")
    _git(work, "commit", "-q", "-m", "first")
    _git(work, "remote", "add", "origin", f"https://github.com/{REPO}.git")
    try:
        yield work.resolve(), gate, bare, base
    finally:
        proxy.stop()


def test_land_pushes_through_the_box_proxy_in_its_write_window(box):
    work, gate, bare, _ = box
    commit = _git(work, "rev-parse", "HEAD")
    asyncio.run(gate.open("land-1", f"refs/heads/{BRANCH}", None, commit))

    result = asyncio.run(push_combined(work, commit, BRANCH))

    assert result == {"pushed": True, "reason": None}
    assert _git(bare, "rev-parse", f"refs/heads/{BRANCH}") == commit


def test_with_no_window_the_proxy_refuses_and_nothing_lands(box):
    work, _, bare, _ = box
    commit = _git(work, "rev-parse", "HEAD")

    result = asyncio.run(push_combined(work, commit, BRANCH))

    assert result["pushed"] is False
    assert (
        subprocess.run(
            ["git", "rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}"], cwd=bare, check=False
        ).returncode
        != 0
    )


@pytest.mark.parametrize(
    "origin",
    [
        "http://example.invalid/acme/app.git",
        "{base}/repo-1/../other",
        "{base}/other",
        "{base}x/repo-1",
        "{base}/repo-1.git",
    ],
)
def test_any_other_http_origin_is_still_refused(box, origin):
    work, _, _, base = box
    _git(work, "remote", "set-url", "origin", origin.format(base=base))

    with pytest.raises(RoomGitError, match="isn't a network remote"):
        asyncio.run(publish(work, _git(work, "rev-parse", "HEAD"), "neutral-wip/room/one"))


@pytest.mark.parametrize("unset", [GIT_PROXY_URL_ENV_VAR, MANAGED_SANDBOX_ENV_VAR])
def test_the_proxy_route_is_refused_outside_a_box_that_names_it(box, monkeypatch, unset):
    work, _, _, _ = box
    monkeypatch.delenv(unset)

    with pytest.raises(RoomGitError, match="isn't a network remote"):
        asyncio.run(publish(work, _git(work, "rev-parse", "HEAD"), "neutral-wip/room/one"))


@pytest.mark.parametrize(
    "named", ["http://127.0.0.1", "http://user@127.0.0.1:1", "http://127.0.0.1:1/x?y", "/"]
)
def test_a_malformed_proxy_setting_names_no_route(box, monkeypatch, named):
    work, _, _, _ = box
    monkeypatch.setenv(GIT_PROXY_URL_ENV_VAR, named)
    _git(work, "remote", "set-url", "origin", f"{named}/repo-1")

    with pytest.raises(RoomGitError, match="isn't a network remote"):
        asyncio.run(publish(work, _git(work, "rev-parse", "HEAD"), "neutral-wip/room/one"))
