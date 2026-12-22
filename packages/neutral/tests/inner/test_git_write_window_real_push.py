"""A real thin pack through the write window to an HTTPS upstream signed by a private CA."""

from __future__ import annotations

import base64
import os
import shutil
import ssl
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from zof_neutral.inner.git_token_sources import GitToken
from zof_neutral.inner.git_write_window import ZERO_SHA, GitWriteGate, land_ref

pytestmark = pytest.mark.skipif(
    shutil.which("openssl") is None or shutil.which("git") is None, reason="needs openssl and git"
)

WRITE = "write-token-real-push"
REPO = "acme/app"
ROOM = "room-1"


def _git(cwd: Path, *args: str, stdin: bytes | None = None) -> bytes:
    return subprocess.run(
        ["git", *args], cwd=cwd, input=stdin, check=True, capture_output=True
    ).stdout


def _private_ca(directory: Path) -> tuple[Path, Path, Path]:
    """A throwaway CA and a 127.0.0.1 leaf it signed, as a GitHub Enterprise or TLS proxy has."""

    def openssl(*args: str) -> None:
        subprocess.run(["openssl", *args], cwd=directory, check=True, capture_output=True)

    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out",
            "ca.pem", "-days", "1", "-subj", "/CN=test-ca")  # fmt: skip
    openssl("req", "-newkey", "rsa:2048", "-nodes", "-keyout", "leaf.key", "-out", "leaf.csr",
            "-subj", "/CN=127.0.0.1")  # fmt: skip
    (directory / "ext.cnf").write_text("subjectAltName=IP:127.0.0.1\n")
    openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key",
            "-CAcreateserial", "-out", "leaf.pem", "-days", "1",
            "-extfile", "ext.cnf")  # fmt: skip
    return directory / "ca.pem", directory / "leaf.pem", directory / "leaf.key"


def _upstream_server(root: Path, cert: Path, key: Path, seen: list[str]) -> ThreadingHTTPServer:
    """git smart HTTP over TLS for the write token only, like GitHub."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            pass

        def _serve(self, method: str) -> None:
            auth = self.headers.get("Authorization", "")
            if auth != "Basic " + base64.b64encode(f"x-access-token:{WRITE}".encode()).decode():
                self.send_response(401)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            url = urlsplit(self.path)
            seen.append(f"{method} {url.path}")
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            env = {
                **os.environ,
                "GIT_PROJECT_ROOT": str(root),
                "GIT_HTTP_EXPORT_ALL": "1",
                "PATH_INFO": url.path,
                "QUERY_STRING": url.query,
                "REQUEST_METHOD": method,
                "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(body)),
                "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
            }
            out = subprocess.run(
                ["git", "http-backend"], input=body, env=env, capture_output=True, check=False
            ).stdout
            head, _, payload = out.partition(b"\r\n\r\n")
            status = 200
            headers = []
            for line in head.decode().splitlines():
                name, _, value = line.partition(":")
                if name.lower() == "status":
                    status = int(value.split()[0])
                else:
                    headers.append((name, value.strip()))
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._serve("GET")

        def do_POST(self) -> None:
            self._serve("POST")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


class _Tokens:
    async def token(self, repository: str) -> GitToken:
        return GitToken(WRITE, 1e12)

    async def write_token(self, repository: str, *, reason: str) -> GitToken:
        return GitToken(WRITE, 1e12)


@pytest.fixture
def upstream(tmp_path: Path) -> Iterator[tuple[str, Path, Path, list[str]]]:
    """An HTTPS upstream (default upload-pack settings) and a clone with one commit on main."""
    ca, cert, key = _private_ca(tmp_path)
    root = tmp_path / "root"
    bare = root / f"{REPO}.git"
    bare.parent.mkdir(parents=True)
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(bare), str(work))
    _git(work, "config", "user.email", "dev@example.test")
    _git(work, "config", "user.name", "Dev")
    (work / "app.py").write_text("".join(f"line {n}\n" for n in range(400)))
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "start")
    _git(work, "push", "-q", "origin", "main")
    seen: list[str] = []
    server = _upstream_server(root, cert, key, seen)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"https://127.0.0.1:{server.server_address[1]}", ca, work, seen
    finally:
        server.shutdown()


async def test_a_real_thin_pack_is_read_from_an_upstream_behind_a_private_ca(
    upstream: tuple[str, Path, Path, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's own CA setting reaches the pack check, so a Land push is admitted."""
    origin, ca, work, seen = upstream
    monkeypatch.setenv("GIT_SSL_CAINFO", str(ca))
    base = _git(work, "rev-parse", "HEAD").decode().strip()
    text = (work / "app.py").read_text().replace("line 7\n", "line seven\n")
    (work / "app.py").write_text(text)
    _git(work, "commit", "-qam", "change")
    new = _git(work, "rev-parse", "HEAD").decode().strip()
    pack = _git(work, "pack-objects", "--stdout", "--thin", "--revs", "-q",
                stdin=f"{new}\n^{base}\n".encode())  # fmt: skip
    ref = land_ref(ROOM)
    command = f"{ZERO_SHA} {new} {ref}\0report-status side-band-64k\n".encode()
    body = f"{len(command) + 4:04x}".encode() + command + b"0000" + pack
    gate = GitWriteGate(REPO, _Tokens(), origin=origin)
    await gate.open("land-1", ref, None, new)
    head_limit = gate.head_limit("POST", "git-receive-pack", "")

    admission = await gate.admit("POST", "git-receive-pack", "", {}, body)

    assert head_limit > len(body)
    assert admission is not None
    assert admission.secret == WRITE
    # The delta base came from the upstream, read with the window's token.
    assert any(line.endswith("/git-upload-pack") for line in seen)
