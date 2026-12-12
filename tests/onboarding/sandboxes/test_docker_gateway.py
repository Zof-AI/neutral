"""The Docker sandbox gateway: public-only egress proxy and fixed server relay."""

from __future__ import annotations

import socket
import threading
from collections.abc import Iterator

import pytest

from zof_neutral.onboarding.sandboxes import docker_gateway as gw


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.17.0.1",  # the default Docker bridge gateway (the host)
        "192.168.1.10",
        "169.254.169.254",  # cloud metadata
        "100.64.0.1",  # carrier-grade NAT
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fd00::1",
        "::ffff:169.254.169.254",
        "::ffff:10.0.0.1",
    ],
)
def test_private_link_local_and_loopback_are_blocked(address: str) -> None:
    assert gw.address_allowed(address) is False


@pytest.mark.parametrize("address", ["1.1.1.1", "93.184.215.14", "2606:4700:4700::1111"])
def test_public_addresses_are_allowed(address: str) -> None:
    assert gw.address_allowed(address) is True


def test_resolve_refuses_a_name_that_points_inside() -> None:
    def resolver(host: str, port: int) -> list[str]:
        return ["10.0.0.5"]

    with pytest.raises(gw.BlockedDestination):
        gw.resolve_public("internal.example.com", 443, resolver=resolver)


def test_resolve_skips_private_answers_and_pins_a_public_one() -> None:
    def resolver(host: str, port: int) -> list[str]:
        return ["127.0.0.1", "1.1.1.1"]

    assert gw.resolve_public("mixed.example.com", 443, resolver=resolver) == "1.1.1.1"


def test_parse_proxy_target() -> None:
    assert gw.parse_target(b"CONNECT example.com:443 HTTP/1.1") == (
        "CONNECT",
        "example.com",
        443,
        None,
    )
    method, host, port, rewritten = gw.parse_target(b"GET http://example.com/a?b=1 HTTP/1.1")
    assert (method, host, port) == ("GET", "example.com", 80)
    assert rewritten == b"GET /a?b=1 HTTP/1.1"
    assert gw.parse_target(b"CONNECT [2606:4700::1]:443 HTTP/1.1")[1:3] == ("2606:4700::1", 443)
    with pytest.raises(ValueError):
        gw.parse_target(b"GET /relative HTTP/1.1")


@pytest.fixture
def echo_server() -> Iterator[int]:
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            data = conn.recv(1024)
            conn.sendall(b"echo:" + data)
            conn.close()

    threading.Thread(target=serve, daemon=True).start()
    yield listener.getsockname()[1]
    listener.close()


def _start(server: gw.ThreadedServer) -> int:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1]


def _ask(port: int, request: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(request)
        chunks = []
        while chunk := conn.recv(4096):
            chunks.append(chunk)
            if b"echo:" in b"".join(chunks):
                break
        return b"".join(chunks)


def test_proxy_refuses_metadata_and_loopback_before_connecting() -> None:
    server = gw.make_proxy_server("127.0.0.1", 0)
    port = _start(server)
    try:
        assert b" 403 " in _ask(port, b"CONNECT 169.254.169.254:80 HTTP/1.1\r\n\r\n")
        assert b" 403 " in _ask(port, b"GET http://127.0.0.1:2375/info HTTP/1.1\r\n\r\n")
    finally:
        server.shutdown()
        server.server_close()


def test_proxy_tunnels_to_an_allowed_destination(echo_server: int) -> None:
    server = gw.make_proxy_server("127.0.0.1", 0, allow=lambda _host, _port: "127.0.0.1")
    port = _start(server)
    try:
        reply = _ask(port, f"CONNECT echo.test:{echo_server} HTTP/1.1\r\n\r\nping".encode())
        assert b" 200 " in reply
        assert b"echo:ping" in reply
    finally:
        server.shutdown()
        server.server_close()


def test_relay_forwards_only_to_its_fixed_target(echo_server: int) -> None:
    server = gw.make_relay_server("127.0.0.1", 0, ("127.0.0.1", echo_server))
    port = _start(server)
    try:
        assert _ask(port, b"hello") == b"echo:hello"
    finally:
        server.shutdown()
        server.server_close()


def test_gateway_source_runs_standalone() -> None:
    compile(gw.gateway_source(), "<gateway>", "exec")
    assert "zof_neutral" not in gw.gateway_source()
