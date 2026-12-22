"""The Docker sandbox gateway: public-only egress proxy and fixed server relay."""

from __future__ import annotations

import socket
import threading
import time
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


@pytest.mark.parametrize(
    "address",
    [
        "64:ff9b::a9fe:a9fe",  # NAT64 of 169.254.169.254
        "64:ff9b:1::1",  # local-use NAT64
        "::a9fe:a9fe",  # IPv4-compatible metadata
        "fec0::1",  # site-local
        "2002:a9fe:a9fe::1",  # 6to4 of metadata
        "2001:0:a9fe:a9fe::1",  # Teredo
        "0.1.2.3",
        "100.127.255.254",
        "198.18.0.1",
        "198.19.255.255",
        "239.1.1.1",
        "240.0.0.1",
        "255.255.255.255",
        "ff02::1",
    ],
)
def test_explicit_denylist_ranges_are_blocked(address: str) -> None:
    assert gw.address_allowed(address) is False


def test_extra_denied_networks_are_blocked() -> None:
    extra = gw.parse_networks(["203.0.113.7", "198.51.100.0/24"])
    assert gw.address_allowed("1.1.1.1", extra) is True
    assert gw.address_allowed("203.0.113.7", extra) is False
    assert gw.address_allowed("198.51.100.9", extra) is False


def test_resolve_refuses_a_denied_host_address() -> None:
    extra = gw.parse_networks(["1.1.1.1"])
    with pytest.raises(gw.BlockedDestination):
        gw.resolve_public("host.example.com", 443, resolver=lambda _h, _p: ["1.1.1.1"], deny=extra)


def test_default_route_gateway_is_read_from_proc(tmp_path: object) -> None:
    from pathlib import Path

    route = Path(str(tmp_path)) / "route"
    route.write_text(
        "Iface\tDestination\tGateway \tFlags\n"
        "eth0\t00000000\t010011AC\t0003\n"
        "eth0\t000011AC\t00000000\t0001\n"
    )
    assert gw.default_gateways(route) == ["172.17.0.1"]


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


# ── egress allow-list ──────────────────────────────────


@pytest.mark.parametrize(
    ("host", "allowed"),
    [
        ("github.com", True),
        ("GitHub.com.", True),
        ("api.github.com", False),
        ("registry.npmjs.org", True),
        ("deep.mirror.pypi.org", True),
        ("pypi.org", False),
        ("evilgithub.com", False),
        ("github.com.evil.example", False),
        ("1.1.1.1", False),
    ],
)
def test_host_allowed_matches_exact_names_and_wildcard_subdomains(
    host: str, allowed: bool
) -> None:
    patterns = ("github.com", "*.npmjs.org", "*.pypi.org")
    assert gw.host_allowed(host, patterns) is allowed


def test_no_allow_list_allows_every_public_host() -> None:
    assert gw.host_allowed("anything.example", None) is True


def test_allow_list_refuses_before_resolving() -> None:
    asked: list[str] = []

    def resolver(host: str, port: int) -> list[str]:
        asked.append(host)
        return ["1.1.1.1"]

    allow = gw.make_allow(deny=(), allow_hosts=("github.com",), resolver=resolver)
    with pytest.raises(gw.BlockedDestination):
        allow("example.com", 443)
    assert asked == []
    assert allow("github.com", 443) == "1.1.1.1"


def test_allow_list_never_lifts_the_private_address_block() -> None:
    allow = gw.make_allow(
        deny=(), allow_hosts=("internal.example",), resolver=lambda _h, _p: ["10.0.0.5"]
    )
    with pytest.raises(gw.BlockedDestination):
        allow("internal.example", 443)


def test_proxy_answers_403_for_a_host_off_the_allow_list() -> None:
    allow = gw.make_allow(deny=(), allow_hosts=("github.com",), resolver=lambda _h, _p: [])
    server = gw.make_proxy_server("127.0.0.1", 0, allow=allow)
    port = _start(server)
    try:
        assert b" 403 " in _ask(port, b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
    finally:
        server.shutdown()
        server.server_close()


def test_empty_allow_list_denies_every_host() -> None:
    assert gw.host_allowed("github.com", ()) is False
    allow = gw.make_allow(deny=(), allow_hosts=(), resolver=lambda _h, _p: ["1.1.1.1"])
    with pytest.raises(gw.BlockedDestination):
        allow("github.com", 443)


def test_ip_literals_never_match_an_allow_list() -> None:
    assert gw.host_allowed("1.1.1.1", ("*.1.1.1",)) is False
    assert gw.host_allowed("2606:4700::1111", ("*.1111",)) is False


def test_gateway_cli_restricts_with_an_empty_list() -> None:
    assert gw.allow_hosts_from_args(restrict=True, allow_host=[]) == ()
    assert gw.allow_hosts_from_args(restrict=False, allow_host=[]) is None


# ── the gateway's own DNS (gVisor can't reach Docker's embedded DNS) ──────────


def _dns_answer(query: bytes, records: dict[int, list[bytes]], *, rcode: int = 0) -> bytes:
    """A resolver's reply: the query echoed, a CNAME, then the records under a pointer."""
    qid, end = query[:2], 12
    while query[end]:
        end += query[end] + 1
    question = query[12 : end + 5]
    qtype = int.from_bytes(query[end + 1 : end + 3], "big")
    target = b"\x04edge\x07example\x04test\x00"
    answers = [b"\xc0\x0c" + (5).to_bytes(2, "big") + b"\x00\x01\x00\x00\x00\x3c"
               + len(target).to_bytes(2, "big") + target]  # fmt: skip
    cname_at = 12 + len(question) + 12
    for data in records.get(qtype, []):
        answers.append(
            (0xC000 | cname_at).to_bytes(2, "big") + qtype.to_bytes(2, "big")
            + b"\x00\x01\x00\x00\x00\x3c" + len(data).to_bytes(2, "big") + data
        )  # fmt: skip
    flags = (0x8180 | rcode).to_bytes(2, "big")
    count = len(answers) if rcode == 0 else 0
    header = qid + flags + b"\x00\x01" + count.to_bytes(2, "big") + b"\x00\x00\x00\x00"
    return header + question + (b"".join(answers) if count else b"")


@pytest.fixture
def dns_server() -> Iterator[tuple[int, dict[int, list[bytes]], dict[str, int]]]:
    """A UDP resolver on loopback; tests set its records and its rcode."""
    records: dict[int, list[bytes]] = {}
    state = {"rcode": 0, "spoof": 0}
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(0.2)
    # Another sender on the path that races the resolver with a forged answer.
    spoofer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    spoofer.bind(("127.0.0.1", 0))
    stop = threading.Event()

    def serve() -> None:
        while not stop.is_set():
            try:
                query, peer = sock.recvfrom(512)
            except OSError:
                continue
            if state["spoof"]:
                forged = {1: [bytes([1, 2, 3, 4])], 28: []}
                spoofer.sendto(_dns_answer(query, forged), peer)
                time.sleep(0.05)
            sock.sendto(_dns_answer(query, records, rcode=state["rcode"]), peer)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield sock.getsockname()[1], records, state
    stop.set()
    thread.join()
    sock.close()
    spoofer.close()


def test_the_gateway_resolves_through_its_own_resolver(dns_server) -> None:
    port, records, _ = dns_server
    records[1] = [bytes([93, 184, 216, 34])]
    records[28] = [bytes.fromhex("26062800021f00000000000000000001")]
    resolve = gw.dns_resolver(["127.0.0.1"], port=port)

    assert resolve("www.example.test", 443) == ["93.184.216.34", "2606:2800:21f::1"]


def test_a_name_its_resolver_cannot_find_is_refused(dns_server) -> None:
    port, _, state = dns_server
    state["rcode"] = 3  # NXDOMAIN
    allow = gw.make_allow(
        deny=(), allow_hosts=None, resolver=gw.dns_resolver(["127.0.0.1"], port=port)
    )

    with pytest.raises(gw.BlockedDestination):
        allow("missing.example.test", 443)


def test_the_gateway_resolver_never_lifts_the_private_address_block(dns_server) -> None:
    port, records, _ = dns_server
    records[1] = [bytes([10, 0, 0, 5])]
    allow = gw.make_allow(
        deny=(), allow_hosts=None, resolver=gw.dns_resolver(["127.0.0.1"], port=port)
    )

    with pytest.raises(gw.BlockedDestination):
        allow("inside.example.test", 443)


def test_the_gateway_cli_takes_its_resolvers() -> None:
    assert gw.resolver_from_args(["1.1.1.1"]) is not gw._system_resolver
    assert gw.resolver_from_args([]) is gw._system_resolver


def test_a_reply_from_another_address_is_ignored(dns_server) -> None:
    """Only the resolver asked may answer: a forged reply with the right id is dropped."""
    port, records, state = dns_server
    state["spoof"] = 1
    records[1] = [bytes([93, 184, 216, 34])]
    resolve = gw.dns_resolver(["127.0.0.1"], port=port)

    assert resolve("www.example.test", 443) == ["93.184.216.34"]
