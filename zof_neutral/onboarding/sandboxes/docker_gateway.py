"""
Per-sandbox gateway for the Docker provider: a fixed relay to the server and
an optional egress proxy that reaches only public internet addresses.

The sandbox sits on an internal network with no route out, so this gateway is
its only way off that network. Stdlib only: the launcher ships this file's
source to the container as ``python3 -c``, so it must not import the package.
"""

from __future__ import annotations

import argparse
import ipaddress
import select
import socket
import socketserver
import threading
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

_HEAD_LIMIT = 64 * 1024
_IDLE_TIMEOUT_S = 3600.0
_CONNECT_TIMEOUT_S = 15.0
_MAX_CONNECTIONS = 512


class BlockedDestination(Exception):
    """The destination is not a public internet address."""


def address_allowed(address: str) -> bool:
    """Allow only globally routable unicast: no loopback, private, link-local or CGNAT."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


def resolve_public(
    host: str, port: int, *, resolver: Callable[[str, int], list[str]] = _system_resolver
) -> str:
    """Resolve once and pin a public address, so a later DNS answer can't redirect inside."""
    try:
        addresses = resolver(host, port)
    except OSError as exc:
        raise BlockedDestination(f"cannot resolve {host}: {exc}") from None
    for address in addresses:
        if address_allowed(address):
            return address
    raise BlockedDestination(f"{host} does not resolve to a public address")


def parse_target(request_line: bytes) -> tuple[str, str, int, bytes | None]:
    """Return method, host, port and (for plain HTTP) the origin-form request line."""
    parts = request_line.decode("latin-1").split(" ")
    if len(parts) != 3:
        raise ValueError("malformed request line")
    method, target, version = parts
    if method.upper() == "CONNECT":
        host, sep, port_text = target.rpartition(":")
        if not sep or not port_text.isdigit():
            raise ValueError("CONNECT needs host:port")
        return "CONNECT", host.strip("[]"), int(port_text), None
    url = urlsplit(target)
    if url.scheme != "http" or not url.hostname:
        raise ValueError("only absolute http:// URLs can be proxied")
    path = url.path or "/"
    if url.query:
        path += f"?{url.query}"
    rewritten = f"{method} {path} {version}".encode("latin-1")
    return method, url.hostname, url.port or 80, rewritten


def _pipe(left: socket.socket, right: socket.socket) -> None:
    sockets = [left, right]
    try:
        while True:
            readable, _, _ = select.select(sockets, [], [], _IDLE_TIMEOUT_S)
            if not readable:
                return
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                (right if source is left else left).sendall(data)
    except OSError:
        return


class ThreadedServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], handler: type[socketserver.BaseRequestHandler]):
        self.slots = threading.BoundedSemaphore(_MAX_CONNECTIONS)
        super().__init__(address, handler)


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server = self.server
        assert isinstance(server, ThreadedServer)
        if not server.slots.acquire(blocking=False):
            return
        try:
            self.serve()
        finally:
            server.slots.release()

    def serve(self) -> None:
        raise NotImplementedError


def make_relay_server(host: str, port: int, target: tuple[str, int]) -> ThreadedServer:
    """Forward every connection to one fixed address: the server's session port."""

    class Relay(_Handler):
        def serve(self) -> None:
            try:
                upstream = socket.create_connection(target, timeout=_CONNECT_TIMEOUT_S)
            except OSError:
                return
            with upstream:
                upstream.settimeout(None)
                _pipe(self.request, upstream)

    return ThreadedServer((host, port), Relay)


def make_proxy_server(
    host: str, port: int, *, allow: Callable[[str, int], str] = resolve_public
) -> ThreadedServer:
    """HTTP CONNECT and plain-HTTP proxy to public addresses only."""

    class Proxy(_Handler):
        def reply(self, status: str) -> None:
            self.request.sendall(f"HTTP/1.1 {status}\r\nConnection: close\r\n\r\n".encode())

        def serve(self) -> None:
            self.request.settimeout(_CONNECT_TIMEOUT_S)
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = self.request.recv(4096)
                if not chunk:
                    return
                head += chunk
                if len(head) > _HEAD_LIMIT:
                    self.reply("431 Request Header Fields Too Large")
                    return
            header_block, _, rest = head.partition(b"\r\n\r\n")
            request_line, _, headers = header_block.partition(b"\r\n")
            try:
                method, target_host, target_port, rewritten = parse_target(request_line)
            except ValueError:
                self.reply("400 Bad Request")
                return
            try:
                address = allow(target_host, target_port)
            except BlockedDestination:
                self.reply("403 Forbidden")
                return
            try:
                upstream = socket.create_connection(
                    (address, target_port), timeout=_CONNECT_TIMEOUT_S
                )
            except OSError:
                self.reply("502 Bad Gateway")
                return
            with upstream:
                upstream.settimeout(None)
                self.request.settimeout(None)
                if method == "CONNECT":
                    self.request.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    if rest:
                        upstream.sendall(rest)
                else:
                    assert rewritten is not None
                    upstream.sendall(rewritten + b"\r\n" + headers + b"\r\n\r\n" + rest)
                _pipe(self.request, upstream)

    return ThreadedServer((host, port), Proxy)


def gateway_source() -> str:
    """This module's source, run in the gateway container as ``python3 -c``."""
    return Path(__file__).read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="gateway")
    parser.add_argument("--relay-port", type=int, required=True)
    parser.add_argument("--relay-target", required=True, help="host:port of the server")
    parser.add_argument("--proxy-port", type=int, default=0)
    args = parser.parse_args(argv)
    target_host, _, target_port = args.relay_target.rpartition(":")
    servers = [make_relay_server("0.0.0.0", args.relay_port, (target_host, int(target_port)))]
    if args.proxy_port:
        servers.append(make_proxy_server("0.0.0.0", args.proxy_port))
    threads = [threading.Thread(target=server.serve_forever) for server in servers]
    for thread in threads:
        thread.start()
    print("gateway ready", flush=True)
    for thread in threads:
        thread.join()


if __name__ == "__main__":
    main()
