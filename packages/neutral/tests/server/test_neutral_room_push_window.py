"""Land in a sandbox: the server opens the box's push window for that Land's one push only."""

import asyncio

import pytest

from tests.server.test_neutral_room_land import (
    _land_calls,
    _LandRoom,
    _room,
    _runner,
    _start,
)
from tests.server.test_neutral_rooms import _bind, _room_texts
from zof_neutral.inner.git_token_sources import (
    ControlPlaneGitTokens,
    GitToken,
    OwnerGitTokens,
)
from zof_neutral.onboarding.sandboxes.credential_proxy_sessions import (
    SandboxCredentialProxies,
    repository_upstreams,
)
from zof_neutral.server import neutral_room_push_window as push_window
from zof_neutral.server.neutral_room_push_window import (
    LAND_PUSH_BUSY,
    LAND_PUSH_NO_ROUTE,
    LAND_PUSH_NOT_AVAILABLE,
    LandPush,
    open_land_push,
)
from zof_neutral.server.neutral_rooms import COMBINED_LABEL
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

REPO = "example/payments-demo"
HOST = "host-1"
LEASE = "d" * 40


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'push.db'}")


class _Writes:
    def __init__(self) -> None:
        self.writes = 0

    async def token(self, repository: str) -> GitToken:
        return GitToken("read-token-123", 1e12)

    async def write_token(self, repository: str) -> GitToken:
        self.writes += 1
        return GitToken("write-token-456", 1e12)


class _ReadOnly:
    async def token(self, repository: str) -> GitToken:
        return GitToken("read-token-123", 1e12)


@pytest.fixture
def proxies(monkeypatch):
    registry = SandboxCredentialProxies()
    monkeypatch.setattr(push_window, "PROXIES", registry)
    yield registry
    for sandbox_id in registry.sandbox_ids():
        registry.stop(sandbox_id)


def _box(proxies, source, repositories=(REPO,), host_id=HOST):
    pairs = repository_upstreams(list(repositories), source, sandbox_id="sbx-1")
    proxies.start(
        "sbx-1", [upstream for _, upstream in pairs], bind_host="127.0.0.1", host_id=host_id
    )


def test_each_repo_route_of_a_box_has_its_own_gate_until_the_box_stops(proxies):
    _box(proxies, _Writes(), (REPO, "example/other"))
    assert proxies.proxied_host(HOST)
    gate = proxies.push_gate(HOST, "Example/Payments-Demo")
    assert gate is not None and gate.repository == REPO
    assert proxies.push_gate(HOST, "example/other") is not gate
    assert proxies.push_gate(HOST, "example/unknown") is None
    proxies.stop("sbx-1")
    assert not proxies.proxied_host(HOST)
    assert proxies.push_gate(HOST, REPO) is None


def test_a_source_that_cannot_write_gets_no_gate(proxies):
    _box(proxies, _ReadOnly())
    assert proxies.push_gate(HOST, REPO) is None


async def test_a_host_without_a_proxy_pushes_with_its_own_git(proxies):
    assert await open_land_push("room-1", None, REPO, "land-1", None) is None
    assert await open_land_push("room-1", "a-laptop", REPO, "land-1", None) is None


async def test_a_box_without_a_route_for_the_repo_says_so(proxies):
    _box(proxies, _ReadOnly())
    assert await open_land_push("room-1", HOST, REPO, "land-1", None) == LAND_PUSH_NO_ROUTE
    _box(proxies, _Writes())
    assert await open_land_push("room-1", HOST, None, "land-1", None) == LAND_PUSH_NO_ROUTE


async def test_the_window_is_for_this_land_room_ref_and_lease(proxies):
    source = _Writes()
    _box(proxies, source)
    push = await open_land_push("room-1", HOST, REPO, "land-1", LEASE)
    assert isinstance(push, LandPush)
    gate = proxies.push_gate(HOST, REPO)
    assert gate is not None and gate.is_open("land-1")
    assert source.writes == 1
    assert await open_land_push("room-1", HOST, REPO, "land-2", LEASE) == LAND_PUSH_BUSY
    push.close()
    assert not gate.is_open("land-1")


async def test_a_zof_connected_server_cannot_push_from_a_sandbox_yet(proxies):
    async def post(path, body):
        raise AssertionError("no write token is asked for")

    _box(proxies, ControlPlaneGitTokens(post, 7))
    answer = await open_land_push("room-1", HOST, REPO, "land-1", None)
    assert answer == LAND_PUSH_NOT_AVAILABLE


async def test_the_owner_connection_opens_a_window(proxies):
    _box(proxies, OwnerGitTokens(lambda: {"token": "owner-token-789"}))
    assert isinstance(await open_land_push("room-1", HOST, REPO, "land-1", None), LandPush)


class _BoxRoom(_LandRoom):
    """The room's main lane runs in a docker sandbox on *HOST*."""

    async def _session_host(self, session):
        return HOST if session == "main-session" else None


def _watching_runner(room, gates):
    """Records whether the push window was open, and for which Land, when combine ran."""
    inner = _runner(room)

    def runner(session, step, payload):
        if step == "combine":
            gate = gates.push_gate(HOST, REPO)
            gates.seen.append(
                (payload["lease"], [land for land in gates.lands if gate.is_open(land)])
            )
        return inner(session, step, payload)

    return runner


def test_land_opens_the_window_only_around_its_own_push(store, monkeypatch, proxies):
    _bind(monkeypatch, repo=REPO)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    _box(proxies, _Writes())
    room = _room(store)
    store.set_labels(room, {COMBINED_LABEL: LEASE})
    proxies.seen, proxies.lands = [], []
    opened = []
    real_open = push_window.GitWriteGate.open

    async def spy(gate, land_id, ref, lease, **kw):
        opened.append((land_id, ref, lease))
        proxies.lands.append(land_id)
        await real_open(gate, land_id, ref, lease, **kw)

    monkeypatch.setattr(push_window.GitWriteGate, "open", spy)
    service = _BoxRoom(store, _watching_runner(room, proxies), ["passed"])
    _start(service, store, room)
    ((land_id, ref, lease),) = opened
    assert ref == f"refs/heads/neutral/{room}/combined"
    assert lease == LEASE
    assert proxies.seen == [(LEASE, [land_id])]
    assert not proxies.push_gate(HOST, REPO).is_open(land_id)
    assert len(_land_calls(service)) == 1


def test_a_retest_outside_land_never_opens_the_window(store, monkeypatch, proxies):
    _bind(monkeypatch, repo=REPO)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    source = _Writes()
    _box(proxies, source)
    room = _room(store)
    service = _BoxRoom(store, _runner(room), ["passed"])
    conv = store.get_conversation(room)
    asyncio.run(service.combined_check(None, room, service.room_agents(conv)))
    assert source.writes == 0


def test_a_sandbox_that_cannot_push_never_lands_and_says_why(store, monkeypatch, proxies):
    _bind(monkeypatch, repo=REPO)

    async def post(path, body):
        raise AssertionError("no write token is asked for")

    _box(proxies, ControlPlaneGitTokens(post, 7))
    room = _room(store)
    service = _BoxRoom(store, _runner(room), [])
    _start(service, store, room)
    assert [step for _, step, _ in service.calls if step in ("combine", "land")] == []
    texts = _room_texts(store, room)
    assert LAND_PUSH_NOT_AVAILABLE in texts
    assert (
        texts[-1]
        == "Land didn't run because Zof couldn't check the work. See Zof's message above."
    )
