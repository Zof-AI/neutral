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
import secrets
import select
import socket
import socketserver
import struct
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from urllib.parse import urlsplit

_HEAD_LIMIT = 64 * 1024
_IDLE_TIMEOUT_S = 3600.0
_CONNECT_TIMEOUT_S = 15.0
_MAX_CONNECTIONS = 512


Network = ipaddress.IPv4Network | ipaddress.IPv6Network

# Denied even where ``is_global`` would allow them: NAT64, 6to4 and Teredo can
# carry an internal IPv4 address, and the rest are spelled out so the policy
# doesn't hinge on one Python version's registry.
_DENIED_NETWORKS: tuple[Network, ...] = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "224.0.0.0/4",
        "240.0.0.0/4",
        "::/96",
        "::ffff:0:0/96",
        "64:ff9b::/96",
        "64:ff9b:1::/48",
        "2001::/32",
        "2002::/16",
        "fc00::/7",
        "fe80::/10",
        "fec0::/10",
        "ff00::/8",
    )
)


def parse_networks(values: Iterable[str]) -> tuple[Network, ...]:
    """Parse addresses or CIDRs to deny on top of the built-in list."""
    return tuple(ipaddress.ip_network(value.strip(), strict=False) for value in values if value)


class BlockedDestination(Exception):
    """The destination is not a public internet address."""


def address_allowed(address: str, extra_denied: Sequence[Network] = ()) -> bool:
    """Allow only globally routable unicast: no loopback, private, link-local or CGNAT."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if any(ip in net for net in (*_DENIED_NETWORKS, *extra_denied) if net.version == ip.version):
        return False
    return ip.is_global and not ip.is_multicast


def _system_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


_DNS_PORT = 53
_DNS_TIMEOUT_S = 5.0
_DNS_TYPES = (1, 28)  # A, then AAAA


def _dns_question(name: str, qtype: int) -> tuple[bytes, bytes]:
    labels = name.rstrip(".").encode("idna").split(b".")
    if not all(0 < len(label) < 64 for label in labels) or sum(map(len, labels)) > 253:
        raise OSError(f"not a host name: {name}")
    qid = secrets.token_bytes(2)
    qname = b"".join(bytes([len(label)]) + label for label in labels) + b"\0"
    header = qid + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00"
    return qid, header + qname + struct.pack(">HH", qtype, 1)


def _skip_name(reply: bytes, at: int) -> int:
    while True:
        length = reply[at]
        if length >= 0xC0:
            return at + 2
        if length == 0:
            return at + 1
        at += length + 1


def _dns_addresses(reply: bytes, qid: bytes, qtype: int) -> list[str]:
    """The A or AAAA records in a reply, in order; other records (CNAMEs) are skipped."""
    if len(reply) < 12 or reply[:2] != qid or not reply[2] & 0x80:
        raise OSError("bad DNS reply")
    rcode = reply[3] & 0x0F
    if rcode == 3:
        return []
    if rcode != 0:
        raise OSError(f"DNS error {rcode}")
    questions, answers = struct.unpack(">HH", reply[4:8])
    at = 12
    for _ in range(questions):
        at = _skip_name(reply, at) + 4
    found = []
    for _ in range(answers):
        at = _skip_name(reply, at)
        rtype, _, _, size = struct.unpack(">HHIH", reply[at : at + 10])
        data = reply[at + 10 : at + 10 + size]
        at += 10 + size
        if rtype == qtype and len(data) == (4 if qtype == 1 else 16):
            family = socket.AF_INET if qtype == 1 else socket.AF_INET6
            found.append(socket.inet_ntop(family, data))
    return found


def _dns_exchange(server: str, port: int, query: bytes) -> bytes:
    family = socket.AF_INET6 if ":" in server else socket.AF_INET
    with socket.socket(family, socket.SOCK_DGRAM) as udp:
        udp.sendto(query, (server, port))
        reply = _udp_reply(udp, ipaddress.ip_address(server), port, query[:2])
    if len(reply) > 2 and reply[2] & 0x02:  # truncated: ask again over TCP
        with socket.create_connection((server, port), timeout=_DNS_TIMEOUT_S) as tcp:
            tcp.sendall(struct.pack(">H", len(query)) + query)
            data = b""
            while len(data) < 2 or len(data) < 2 + struct.unpack(">H", data[:2])[0]:
                chunk = tcp.recv(65536)
                if not chunk:
                    raise OSError("short DNS reply")
                data += chunk
            reply = data[2 : 2 + struct.unpack(">H", data[:2])[0]]
    return reply


def _udp_reply(
    udp: socket.socket,
    server: ipaddress.IPv4Address | ipaddress.IPv6Address,
    port: int,
    qid: bytes,
) -> bytes:
    """The first reply from the resolver asked, with our id; anything else is dropped."""
    deadline = time.monotonic() + _DNS_TIMEOUT_S
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("no DNS reply")
        udp.settimeout(left)
        reply, peer = udp.recvfrom(4096)
        try:
            same_source = ipaddress.ip_address(peer[0].split("%")[0]) == server and peer[1] == port
        except ValueError:
            same_source = False
        if same_source and reply[:2] == qid:
            return reply


def dns_resolver(
    servers: Sequence[str], *, port: int = _DNS_PORT
) -> Callable[[str, int], list[str]]:
    """Resolve by asking *servers* directly: gVisor can't reach Docker's embedded DNS."""

    def resolve(host: str, _port: int) -> list[str]:
        try:
            ipaddress.ip_address(host.strip("[]"))
        except ValueError:
            pass
        else:
            return [host.strip("[]")]
        last: OSError = OSError(f"no resolver answered for {host}")
        for server in servers:
            try:
                addresses = []
                for qtype in _DNS_TYPES:
                    qid, query = _dns_question(host, qtype)
                    addresses += _dns_addresses(_dns_exchange(server, port, query), qid, qtype)
            except (OSError, IndexError, struct.error) as exc:
                last = OSError(str(exc) or "bad DNS reply")
                continue
            if not addresses:
                raise OSError(f"{host} has no address")
            return addresses
        raise last

    return resolve


def resolver_from_args(servers: Sequence[str]) -> Callable[[str, int], list[str]]:
    """The proxy's resolver: the given servers, else the system's (Docker DNS under runc)."""
    return dns_resolver(servers) if servers else _system_resolver


def resolve_public(
    host: str,
    port: int,
    *,
    resolver: Callable[[str, int], list[str]] = _system_resolver,
    deny: Sequence[Network] = (),
) -> str:
    """Resolve once and pin a public address, so a later DNS answer can't redirect inside."""
    try:
        addresses = resolver(host, port)
    except OSError as exc:
        raise BlockedDestination(f"cannot resolve {host}: {exc}") from None
    for address in addresses:
        if address_allowed(address, deny):
            return address
    raise BlockedDestination(f"{host} does not resolve to a public address")


def host_allowed(host: str, patterns: Sequence[str] | None) -> bool:
    """Whether ``host`` is on the allow-list (``None``: no list; empty: nothing allowed)."""
    if patterns is None:
        return True
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        return False  # A list names hosts; an address literal never matches one.
    name = host.lower().rstrip(".")
    for pattern in patterns:
        pattern = pattern.lower()
        if pattern.startswith("*."):
            if name.endswith(pattern[1:]):
                return True
        elif name == pattern:
            return True
    return False


def make_allow(
    *,
    deny: Sequence[Network],
    allow_hosts: Sequence[str] | None,
    resolver: Callable[[str, int], list[str]] = _system_resolver,
) -> Callable[[str, int], str]:
    """The proxy's destination check: on the allow-list first, then a public address."""

    def allow(host: str, port: int) -> str:
        if not host_allowed(host, allow_hosts):
            raise BlockedDestination(f"{host} is not on the egress allow-list")
        return resolve_public(host, port, resolver=resolver, deny=deny)

    return allow


def allow_hosts_from_args(*, restrict: bool, allow_host: Sequence[str]) -> tuple[str, ...] | None:
    """The allow-list the flags give: ``None`` without ``--restrict-hosts``."""
    return tuple(allow_host) if restrict else None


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


def default_gateways(route_file: Path = Path("/proc/net/route")) -> list[str]:
    """IPv4 default-route gateways of this container: the Docker host's bridge address."""
    try:
        lines = route_file.read_text().splitlines()[1:]
    except OSError:
        return []
    gateways = []
    for line in lines:
        fields = line.split()
        if len(fields) >= 3 and fields[1] == "00000000" and fields[2] != "00000000":
            gateways.append(str(ipaddress.IPv4Address(bytes.fromhex(fields[2])[::-1])))
    return gateways


def host_addresses() -> list[str]:
    """Addresses of the Docker host as seen from here, to deny alongside the configured ones."""
    found = default_gateways()
    for name in ("host.docker.internal", "gateway.docker.internal"):
        try:
            found += _system_resolver(name, 0)
        except OSError:
            continue
    return found


def gateway_source() -> str:
    """This module's source, run in the gateway container as ``python3 -c``."""
    return Path(__file__).read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="gateway")
    parser.add_argument("--relay-port", type=int, required=True)
    parser.add_argument("--relay-target", required=True, help="host:port of the server")
    parser.add_argument(
        "--extra-relay",
        action="append",
        default=[],
        help="port=host:port, another fixed relay (the server's credential proxy)",
    )
    parser.add_argument("--proxy-port", type=int, default=0)
    parser.add_argument("--deny", action="append", default=[], help="address or CIDR to refuse")
    parser.add_argument(
        "--restrict-hosts", action="store_true", help="refuse hosts not given by --allow-host"
    )
    parser.add_argument(
        "--allow-host", action="append", default=[], help="host or *.domain the proxy may reach"
    )
    parser.add_argument(
        "--dns", action="append", default=[], help="resolver the proxy asks (under gVisor)"
    )
    args = parser.parse_args(argv)
    target_host, _, target_port = args.relay_target.rpartition(":")
    servers = [make_relay_server("0.0.0.0", args.relay_port, (target_host, int(target_port)))]
    for relay in args.extra_relay:
        port, _, target = relay.partition("=")
        extra_host, _, extra_port = target.rpartition(":")
        servers.append(make_relay_server("0.0.0.0", int(port), (extra_host, int(extra_port))))
    if args.proxy_port:
        deny = parse_networks([*args.deny, *host_addresses()])
        allow = make_allow(
            deny=deny,
            allow_hosts=allow_hosts_from_args(
                restrict=args.restrict_hosts, allow_host=args.allow_host
            ),
            resolver=resolver_from_args(args.dns),
        )
        servers.append(make_proxy_server("0.0.0.0", args.proxy_port, allow=allow))
    threads = [threading.Thread(target=server.serve_forever) for server in servers]
    for thread in threads:
        thread.start()
    print("gateway ready", flush=True)
    for thread in threads:
        thread.join()


if __name__ == "__main__":
    main()
