"""The one-push write window: one Land, one repo, one ref, one push, an expiry."""

from __future__ import annotations

import asyncio
import base64
import logging
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from zof_neutral.inner.git_push_inspect import PushUnreadable
from zof_neutral.inner.git_token_sources import (
    ControlPlaneGitTokens,
    GitToken,
    GitTokenUnavailable,
    OwnerGitTokens,
    repository_upstream,
)
from zof_neutral.inner.git_write_window import (
    ZERO_SHA,
    GitWriteGate,
    Inspect,
    land_ref,
    receive_pack_commands,
)
from zof_neutral.inner.local_credential_proxy import CredentialProxyApp

READ = "read-token-7c1e5a"
WRITE = "write-token-9b2d4f"
SESSION = "s" * 40
REPO = "acme/app"
REF = "refs/heads/neutral/room-1/combined"
OLD = "a" * 40
NEW = "b" * 40
LAND = "land-1"


def _pkt(text: bytes) -> bytes:
    return f"{len(text) + 4:04x}".encode() + text


def _push_body(
    *commands: tuple[str, str, str], caps: bytes = b"report-status side-band-64k"
) -> bytes:
    lines = []
    for index, (old, new, ref) in enumerate(commands):
        line = f"{old} {new} {ref}".encode()
        lines.append(_pkt(line + (b"\0" + caps if index == 0 else b"") + b"\n"))
    return b"".join(lines) + b"0000" + b"PACK" + b"\x00" * 64


class _Tokens:
    def __init__(self) -> None:
        self.writes = 0
        self.reasons: list[str] = []

    async def token(self, repository: str) -> GitToken:
        return GitToken(READ, 1e12)

    async def write_token(self, repository: str, *, reason: str) -> GitToken:
        self.writes += 1
        self.reasons.append(reason)
        return GitToken(WRITE, 1e12)


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class _Upstream:
    def __init__(self, status: int = 200) -> None:
        self.requests: list[httpx.Request] = []
        self.status = status

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        return httpx.Response(self.status, stream=_Body(b"ok"))


class _Body(httpx.AsyncByteStream):
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._data


def _basic(token: str) -> str:
    return "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()


def _client(gate: GitWriteGate, tokens: _Tokens, recorder: _Upstream) -> httpx.AsyncClient:
    upstream = repository_upstream("repo-1", REPO, tokens, gate=gate)
    app = CredentialProxyApp(
        [upstream], session_token=SESSION, transport=httpx.MockTransport(recorder)
    )
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://proxy",
        headers={"authorization": f"Bearer {SESSION}"},
    )


async def _push(client: httpx.AsyncClient, body: bytes, **headers: str) -> httpx.Response:
    return await client.post(
        "/repo-1/git-receive-pack",
        content=body,
        headers={"content-type": "application/x-git-receive-pack-request", **headers},
    )


async def _clean(body: bytes, remote: str, token: str) -> list[str]:
    return []


def _gate(
    tokens: _Tokens,
    clock: Callable[[], float] | None = None,
    inspect: Inspect = _clean,
    **kw: int,
) -> GitWriteGate:
    return GitWriteGate(
        REPO, tokens, sandbox_id="sbx-1", clock=clock or _Clock(), inspect=inspect, **kw
    )


# --- pkt-line parsing ---


def test_commands_are_read_from_the_first_pkt_lines() -> None:
    parsed = receive_pack_commands(_push_body((OLD, NEW, REF)))
    assert parsed is not None
    commands, caps = parsed
    assert [(c.old, c.new, c.ref) for c in commands] == [(OLD, NEW, REF)]
    assert "report-status" in caps


@pytest.mark.parametrize(
    "head",
    [
        b"",
        b"zzzz",
        b"0003",
        _pkt(f"{OLD} {NEW} {REF}\0report-status\n".encode()),  # no flush yet
        _pkt(b"push-cert\0report-status\n") + b"0000",
        _pkt(f"{OLD} {NEW}\0report-status\n".encode()) + b"0000",
        _pkt(f"{OLD[:39]} {NEW} {REF}\0x\n".encode()) + b"0000",
        _pkt(f"shallow {OLD}\n".encode()) + _pkt(f"{OLD} {NEW} {REF}\0x\n".encode()) + b"0000",
    ],
)
def test_anything_unreadable_parses_to_none(head: bytes) -> None:
    assert receive_pack_commands(head) is None


def test_land_ref_names_the_room_combined_branch() -> None:
    assert land_ref("room-1") == REF
    with pytest.raises(ValueError):
        land_ref("../main")


# --- the gate, through the proxy ---


async def test_no_window_means_push_is_refused_and_no_write_token_is_fetched() -> None:
    tokens, upstream = _Tokens(), _Upstream()
    async with _client(_gate(tokens), tokens, upstream) as client:
        refs = await client.get("/repo-1/info/refs?service=git-receive-pack")
        pushed = await _push(client, _push_body((OLD, NEW, REF)))
    assert refs.status_code == pushed.status_code == 403
    assert pushed.json() == {"error": {"code": "request_not_permitted"}}
    assert upstream.requests == []
    assert tokens.writes == 0


async def test_an_open_window_admits_one_push_to_its_ref_with_the_write_token() -> None:
    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        refs = await client.get("/repo-1/info/refs?service=git-receive-pack")
        probe = await _push(client, b"0000")
        pushed = await _push(client, _push_body((OLD, NEW, REF)))
        again = await _push(client, _push_body((OLD, NEW, REF)))
    assert (refs.status_code, probe.status_code, pushed.status_code) == (200, 200, 200)
    assert again.status_code == 403
    assert [r.headers["authorization"] for r in upstream.requests] == [_basic(WRITE)] * 3
    # The whole body reaches the upstream, not only the part the gate read.
    assert upstream.requests[2].content == _push_body((OLD, NEW, REF))
    assert str(upstream.requests[2].url) == "https://github.com/acme/app.git/git-receive-pack"


async def test_reads_still_use_the_read_token_while_a_window_is_open() -> None:
    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        response = await client.get("/repo-1/info/refs?service=git-upload-pack")
    assert response.status_code == 200
    assert upstream.requests[0].headers["authorization"] == _basic(READ)


@pytest.mark.parametrize(
    "commands",
    [
        [(OLD, NEW, "refs/heads/main")],
        [(OLD, NEW, REF + "x")],
        [(OLD, NEW, "refs/tags/neutral/room-1/combined")],
        [("c" * 40, NEW, REF)],
        [(OLD, ZERO_SHA, REF)],
        # Another commit, even to the right ref from the right lease: an agent racing Land.
        [(OLD, "e" * 40, REF)],
        [(OLD, NEW, REF), (ZERO_SHA, NEW, "refs/heads/other")],
    ],
)
async def test_another_ref_old_value_delete_or_extra_command_is_refused(
    commands: list[tuple[str, str, str]],
) -> None:
    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        refused = await _push(client, _push_body(*commands))
        # A refused attempt doesn't use the window up for the real push.
        allowed = await _push(client, _push_body((OLD, NEW, REF)))
    assert refused.status_code == 403
    assert allowed.status_code == 200
    assert len(upstream.requests) == 1


async def test_a_new_branch_or_a_deleted_leased_one_may_be_created() -> None:
    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        created = await _push(client, _push_body((ZERO_SHA, NEW, REF)))
    assert created.status_code == 200

    fresh = _gate(tokens)
    await fresh.open(LAND, REF, None, NEW)
    async with _client(fresh, tokens, _Upstream()) as client:
        leased = await _push(client, _push_body((OLD, NEW, REF)))
        new = await _push(client, _push_body((ZERO_SHA, NEW, REF)))
    assert (leased.status_code, new.status_code) == (403, 200)


@pytest.mark.parametrize(
    ("caps", "headers"),
    [
        (b"report-status push-options", {}),
        (b"report-status", {"content-encoding": "gzip"}),
    ],
)
async def test_push_options_and_encoded_bodies_are_refused(
    caps: bytes, headers: dict[str, str]
) -> None:
    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        response = await _push(client, _push_body((OLD, NEW, REF), caps=caps), **headers)
    assert response.status_code == 403
    assert upstream.requests == []


async def test_the_window_expires() -> None:
    tokens, upstream, clock = _Tokens(), _Upstream(), _Clock()
    gate = _gate(tokens, clock)
    await gate.open(LAND, REF, OLD, NEW, ttl=30)
    clock.now += 31
    async with _client(gate, tokens, upstream) as client:
        refs = await client.get("/repo-1/info/refs?service=git-receive-pack")
        pushed = await _push(client, _push_body((OLD, NEW, REF)))
    assert refs.status_code == pushed.status_code == 403
    assert upstream.requests == []


async def test_a_closed_window_refuses_and_only_its_own_land_closes_it() -> None:
    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    gate.close("another-land")
    assert gate.is_open(LAND)
    gate.close(LAND)
    assert not gate.is_open(LAND)
    async with _client(gate, tokens, upstream) as client:
        pushed = await _push(client, _push_body((OLD, NEW, REF)))
    assert pushed.status_code == 403


async def test_a_second_land_cannot_open_a_window_while_one_is_open() -> None:
    tokens = _Tokens()
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    with pytest.raises(GitTokenUnavailable) as raised:
        await gate.open("land-2", REF, OLD, NEW)
    assert raised.value.code == "push_window_busy"


async def test_a_bad_lease_or_ref_never_opens_a_window() -> None:
    gate = _gate(_Tokens())
    with pytest.raises(ValueError):
        await gate.open(LAND, "refs/heads/main\n", OLD, NEW)
    with pytest.raises(ValueError):
        await gate.open(LAND, REF, "not-a-sha", NEW)
    with pytest.raises(ValueError):
        await gate.open(LAND, REF, OLD, "not-a-sha")
    with pytest.raises(ValueError):
        await gate.open(LAND, REF, OLD, ZERO_SHA)
    assert not gate.is_open(LAND)


async def test_the_window_asks_for_a_token_for_this_land_and_ref() -> None:
    tokens = _Tokens()
    await _gate(tokens).open(LAND, REF, OLD, NEW)
    assert tokens.reasons == [f"{LAND}#{REF}"]


async def test_a_refused_write_token_never_opens_a_window() -> None:
    async def post(path: str, body: bytes) -> tuple[int, object, float | None]:
        return 409, {"code": "fix_app_not_installed"}, None

    gate = GitWriteGate(REPO, ControlPlaneGitTokens(post, 7))
    with pytest.raises(GitTokenUnavailable) as raised:
        await gate.open(LAND, REF, OLD, NEW)
    assert raised.value.code == "fix_app_not_installed"
    assert not gate.is_open(LAND)


async def test_the_window_never_outlives_its_token() -> None:
    clock = _Clock()

    class _ShortLived(_Tokens):
        async def write_token(self, repository: str, *, reason: str) -> GitToken:
            return GitToken(WRITE, clock.now + 10)

    gate = _gate(_ShortLived(), clock)
    await gate.open(LAND, REF, OLD, NEW)
    clock.now += 11
    assert not gate.is_open(LAND)


async def test_the_owner_source_writes_with_the_owner_connection() -> None:
    tokens = OwnerGitTokens(lambda: {"token": WRITE})
    assert (await tokens.write_token(REPO, reason=f"{LAND}#{REF}")).token == WRITE


async def test_an_upstream_failure_still_uses_the_window_up() -> None:
    tokens, upstream = _Tokens(), _Upstream(status=500)
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        first = await _push(client, _push_body((OLD, NEW, REF)))
        second = await _push(client, _push_body((OLD, NEW, REF)))
    assert (first.status_code, second.status_code) == (500, 403)


async def test_every_window_event_is_one_audit_line_with_no_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens)
    with caplog.at_level(logging.INFO, logger="zof_neutral.inner.git_write_window"):
        await gate.open(LAND, REF, OLD, NEW)
        async with _client(gate, tokens, upstream) as client:
            await _push(client, _push_body((OLD, NEW, "refs/heads/main")))
            await _push(client, _push_body((OLD, NEW, REF)))
        gate.close(LAND)
    lines = [r.getMessage() for r in caplog.records if r.name.endswith("git_write_window")]
    events = [line.split()[2] for line in lines]
    assert events == ["opened", "refused", "used", "closed"]
    assert all(f"land={LAND}" in line and "sandbox=sbx-1" in line for line in lines)
    assert all(WRITE not in line and READ not in line and SESSION not in line for line in lines)


# --- the server reads the pack itself ---


async def test_a_push_whose_pack_adds_a_secret_is_refused_and_uses_the_window() -> None:
    seen: list[tuple[bytes, str, str]] = []

    async def finds(body: bytes, remote: str, token: str) -> list[str]:
        seen.append((body, remote, token))
        return [".env"]

    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens, inspect=finds)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        refused = await _push(client, _push_body((OLD, NEW, REF)))
        again = await _push(client, _push_body((OLD, NEW, REF)))
    assert (refused.status_code, again.status_code) == (403, 403)
    assert upstream.requests == []
    # The whole body, the repo the pack builds on and the window's token, all server side.
    assert seen == [(_push_body((OLD, NEW, REF)), "https://github.com/acme/app.git", WRITE)]


async def test_a_pack_that_cant_be_read_is_refused() -> None:
    async def unreadable(body: bytes, remote: str, token: str) -> list[str]:
        raise PushUnreadable("bad pack")

    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens, inspect=unreadable)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        refused = await _push(client, _push_body((OLD, NEW, REF)))
    assert refused.status_code == 403
    assert upstream.requests == []


async def test_a_refused_pack_logs_why(caplog: pytest.LogCaptureFixture) -> None:
    async def no_git(body: bytes, remote: str, token: str) -> list[str]:
        raise PushUnreadable("git is not installed on this server")

    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens, inspect=no_git)
    await gate.open(LAND, REF, OLD, NEW)
    with caplog.at_level(logging.INFO):
        async with _client(gate, tokens, upstream) as client:
            await _push(client, _push_body((OLD, NEW, REF)))
    assert "unreadable_pack (git is not installed on this server)" in caplog.text


async def test_the_default_gate_reads_the_pack_and_refuses_garbage() -> None:
    tokens, upstream = _Tokens(), _Upstream()
    gate = GitWriteGate(REPO, tokens)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        refused = await _push(client, _push_body((OLD, NEW, REF)))
    assert refused.status_code == 403
    assert upstream.requests == []


async def test_a_push_bigger_than_the_limit_is_refused() -> None:
    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens, max_push_bytes=100)
    await gate.open(LAND, REF, OLD, NEW)
    async with _client(gate, tokens, upstream) as client:
        refused = await _push(client, _push_body((OLD, NEW, REF)) + b"\x00" * 200)
    assert refused.status_code == 403
    assert upstream.requests == []


# --- nothing is buffered without a window ---

PUSH = ("POST", "git-receive-pack", "")


def test_no_window_means_no_push_body_is_read() -> None:
    gate = _gate(_Tokens())
    assert gate.head_limit(*PUSH) == 0
    assert gate.head_limit("GET", "info/refs", "service=git-receive-pack") == 0


async def test_only_one_push_body_is_read_at_a_time_per_window() -> None:
    gate = _gate(_Tokens(), max_push_bytes=1000)
    await gate.open(LAND, REF, OLD, NEW)
    assert gate.head_limit(*PUSH) == 1001
    # A second push while the first is being read gets nothing buffered, and is refused.
    assert gate.head_limit(*PUSH) == 0
    assert await gate.admit(*PUSH, {}, b"") is None


async def test_a_refused_push_frees_the_window_for_the_real_one() -> None:
    gate = _gate(_Tokens(), max_push_bytes=1000)
    await gate.open(LAND, REF, OLD, NEW)
    assert gate.head_limit(*PUSH) == 1001
    assert await gate.admit(*PUSH, {}, _push_body((OLD, NEW, "refs/heads/main"))) is None
    assert gate.head_limit(*PUSH) == 1001
    assert await gate.admit(*PUSH, {}, _push_body((OLD, NEW, REF))) is not None
    assert gate.head_limit(*PUSH) == 0


async def test_an_expired_or_closed_window_reads_no_body() -> None:
    clock = _Clock()
    gate = _gate(_Tokens(), clock)
    await gate.open(LAND, REF, OLD, NEW, ttl=5)
    clock.now += 6
    assert gate.head_limit(*PUSH) == 0
    await gate.open("land-2", REF, OLD, NEW)
    gate.close("land-2")
    assert gate.head_limit(*PUSH) == 0


async def test_a_body_that_cant_be_read_frees_the_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zof_neutral.inner import local_credential_proxy

    async def broken(request: object, limit: int) -> tuple[bytes, AsyncIterator[bytes]]:
        raise OSError("the box hung up")

    tokens, upstream = _Tokens(), _Upstream()
    gate = _gate(tokens, max_push_bytes=1000)
    await gate.open(LAND, REF, OLD, NEW)
    monkeypatch.setattr(local_credential_proxy, "_read_head", broken)
    async with _client(gate, tokens, upstream) as client:
        failed = await _push(client, _push_body((OLD, NEW, REF)))
    assert failed.status_code == 400
    assert failed.json() == {"error": {"code": "body_unreadable"}}
    assert upstream.requests == []
    # Not stuck until expiry: the next push may be read.
    assert gate.head_limit(*PUSH) == 1001


def test_releasing_a_read_that_was_never_granted_changes_nothing() -> None:
    gate = _gate(_Tokens())
    gate.release_head(*PUSH)
    assert gate.head_limit(*PUSH) == 0


# --- the token ends with its window ---


class _Revoking(_Tokens):
    def __init__(self, fails: bool = False) -> None:
        super().__init__()
        self.revoked: list[str] = []
        self.fails = fails

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)
        if self.fails:
            raise RuntimeError("github said no")


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_closing_the_window_revokes_its_token_once() -> None:
    tokens = _Revoking()
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    gate.close(LAND)
    gate.close(LAND)
    await _settle()
    assert tokens.revoked == [WRITE]


async def test_an_expired_window_revokes_its_token() -> None:
    tokens, clock = _Revoking(), _Clock()
    gate = _gate(tokens, clock)
    await gate.open(LAND, REF, OLD, NEW, ttl=5)
    clock.now += 6
    assert not gate.is_open(LAND)
    gate.close(LAND)
    await _settle()
    assert tokens.revoked == [WRITE]


async def test_a_failed_revoke_is_logged_and_never_raised(
    caplog: pytest.LogCaptureFixture,
) -> None:
    tokens = _Revoking(fails=True)
    gate = _gate(tokens)
    await gate.open(LAND, REF, OLD, NEW)
    with caplog.at_level(logging.INFO, logger="zof_neutral.inner.git_write_window"):
        gate.close(LAND)
        await _settle()
    lines = [r.getMessage() for r in caplog.records if r.name.endswith("git_write_window")]
    assert any(line.startswith("push window revoke_failed") for line in lines)
    assert all(WRITE not in line for line in lines)


async def test_the_control_plane_source_revokes_at_github() -> None:
    calls: list[str] = []

    async def post(path: str, body: bytes) -> tuple[int, object, float | None]:
        raise AssertionError("not minted here")

    async def ok(token: str) -> int:
        calls.append(token)
        return 204

    async def gone(token: str) -> int:
        return 401

    await ControlPlaneGitTokens(post, 7, revoke_call=ok).revoke(WRITE)
    assert calls == [WRITE]
    with pytest.raises(GitTokenUnavailable):
        await ControlPlaneGitTokens(post, 7, revoke_call=gone).revoke(WRITE)


def test_the_owner_connection_is_never_revoked() -> None:
    assert not hasattr(OwnerGitTokens(lambda: {"token": WRITE}), "revoke")
