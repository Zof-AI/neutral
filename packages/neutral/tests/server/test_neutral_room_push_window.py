"""Land in a sandbox: the server opens the box's push window for that Land's one push only."""

import asyncio
import json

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
    LAND_PUSH_APP_SUSPENDED,
    LAND_PUSH_BUSY,
    LAND_PUSH_FIX_APP,
    LAND_PUSH_NO_PERMISSION,
    LAND_PUSH_NO_ROUTE,
    LAND_PUSH_NOT_AVAILABLE,
    LAND_PUSH_NOT_CONNECTED,
    LAND_PUSH_RATE_LIMITED,
    LAND_PUSH_UNAVAILABLE,
    LandPush,
    land_push_gate,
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

    async def write_token(self, repository: str, *, reason: str) -> GitToken:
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


COMMIT = "c" * 40


def test_a_host_without_a_proxy_pushes_with_its_own_git(proxies):
    assert land_push_gate(None, REPO) is None
    assert land_push_gate("a-laptop", REPO) is None


def test_a_box_without_a_route_for_the_repo_says_so(proxies):
    # Also what a sandbox started before Zof was connected gets, so it says how to fix that.
    _box(proxies, _ReadOnly())
    assert land_push_gate(HOST, REPO) == LAND_PUSH_NO_ROUTE
    assert "stop it and start it again" in LAND_PUSH_NO_ROUTE
    _box(proxies, _Writes())
    assert land_push_gate(HOST, None) == LAND_PUSH_NO_ROUTE


async def test_the_window_is_for_this_land_room_ref_lease_and_commit(proxies):
    source = _Writes()
    _box(proxies, source)
    gate = land_push_gate(HOST, REPO)
    assert gate is not None and not isinstance(gate, str)
    push = await open_land_push(gate, "room-1", "land-1", LEASE, COMMIT)
    assert isinstance(push, LandPush)
    assert gate.is_open("land-1")
    assert source.writes == 1
    assert await open_land_push(gate, "room-1", "land-2", LEASE, COMMIT) == LAND_PUSH_BUSY
    push.close()
    assert not gate.is_open("land-1")


@pytest.mark.parametrize(
    ("status", "code", "sentence"),
    [
        (409, "fix_app_not_installed", LAND_PUSH_FIX_APP),
        (409, "git_permission_not_granted", LAND_PUSH_NO_PERMISSION),
        (409, "installation_not_active", LAND_PUSH_APP_SUSPENDED),
        (503, "not_configured", LAND_PUSH_NOT_AVAILABLE),
        (429, "rate_limited", LAND_PUSH_RATE_LIMITED),
        (404, "workspace_not_bound", LAND_PUSH_NOT_CONNECTED),
        (409, "repository_not_connected", LAND_PUSH_NOT_CONNECTED),
        (503, "unavailable", LAND_PUSH_UNAVAILABLE),
    ],
)
async def test_each_control_plane_refusal_has_its_own_sentence(proxies, status, code, sentence):
    async def post(path, body):
        return status, {"code": code}, None

    _box(proxies, ControlPlaneGitTokens(post, 7))
    gate = land_push_gate(HOST, REPO)
    assert await open_land_push(gate, "room-1", "land-1", None, COMMIT) == sentence


async def test_a_zof_connected_server_pushes_with_a_zof_fix_token_for_this_land(proxies):
    calls = []

    async def post(path, body):
        calls.append(json.loads(body))
        answer = {
            "schema_version": 1,
            "token": "ghs_fake_fix_token_0001",
            "git_username": "x-access-token",
            "repository": REPO,
            "access": "write",
            "expires_in": 3600,
        }
        return 201, answer, None

    _box(proxies, ControlPlaneGitTokens(post, 7))
    gate = land_push_gate(HOST, REPO)
    push = await open_land_push(gate, "room-1", "land-1", None, COMMIT)
    assert isinstance(push, LandPush)
    assert calls == [
        {
            "repository": REPO,
            "access": "write",
            "reason": {"kind": "land", "ref": "land-1#refs/heads/neutral/room-1/combined"},
        }
    ]
    push.close()


async def test_the_owner_connection_opens_a_window(proxies):
    _box(proxies, OwnerGitTokens(lambda: {"token": "owner-token-789"}))
    gate = land_push_gate(HOST, REPO)
    assert isinstance(await open_land_push(gate, "room-1", "land-1", None, COMMIT), LandPush)


class _BoxRoom(_LandRoom):
    """The room's main lane runs in a docker sandbox on *HOST*."""

    async def _session_host(self, session):
        return HOST if session == "main-session" else None


def _box_runner(room, proxies, pushed=None):
    """Records each step with which Lands had a window open, and pushes like a runner."""
    inner = _runner(room)
    proxies.seen = []

    def runner(session, step, payload):
        gate = proxies.push_gate(HOST, REPO)
        proxies.seen.append((step, [land for land in proxies.lands if gate.is_open(land)]))
        if step == "push_combined":
            return pushed or {"pushed": True, "reason": None}
        return inner(session, step, payload)

    return runner


@pytest.fixture
def spied(monkeypatch, proxies):
    proxies.lands, proxies.opened = [], []
    real_open = push_window.GitWriteGate.open

    async def spy(gate, land_id, ref, lease, new, **kw):
        proxies.opened.append((land_id, ref, lease, new))
        proxies.lands.append(land_id)
        await real_open(gate, land_id, ref, lease, new, **kw)

    monkeypatch.setattr(push_window.GitWriteGate, "open", spy)
    return proxies


def test_land_opens_the_window_for_the_reported_commit_only_around_its_push(
    store, monkeypatch, spied
):
    _bind(monkeypatch, repo=REPO)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    _box(spied, _Writes())
    room = _room(store)
    store.set_labels(room, {COMBINED_LABEL: LEASE})
    service = _BoxRoom(store, _box_runner(room, spied), ["passed"])
    _start(service, store, room)

    ((land_id, ref, lease, new),) = spied.opened
    assert (ref, lease, new) == (f"refs/heads/neutral/{room}/combined", LEASE, COMMIT)
    combine = next(p for _, step, p in service.calls if step == "combine")
    assert combine["branch"] is None
    push = next(p for _, step, p in service.calls if step == "push_combined")
    assert push == {"commit": COMMIT, "branch": f"neutral/{room}/combined", "lease": LEASE}
    windows = dict(spied.seen)
    assert windows["combine"] == [] and windows["push_combined"] == [land_id]
    assert not spied.push_gate(HOST, REPO).is_open(land_id)
    assert store.get_labels(room, (COMBINED_LABEL,))[COMBINED_LABEL] == COMMIT
    assert len(_land_calls(service)) == 1


def test_a_secret_refusal_in_the_box_never_lands(store, monkeypatch, spied):
    _bind(monkeypatch, repo=REPO)
    _box(spied, _Writes())
    room = _room(store)
    service = _BoxRoom(store, _box_runner(room, spied, {"pushed": False, "reason": "secrets"}), [])
    _start(service, store, room)
    assert _land_calls(service) == []
    assert not spied.push_gate(HOST, REPO).is_open(spied.lands[0])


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
    assert [step for _, step, _ in service.calls].count("push_combined") == 0


def test_a_sandbox_that_cannot_push_never_lands_and_says_why(store, monkeypatch, proxies):
    _bind(monkeypatch, repo=REPO)

    async def post(path, body):
        return 503, {"code": "not_configured"}, None

    _box(proxies, ControlPlaneGitTokens(post, 7))
    room = _room(store)
    service = _BoxRoom(store, _runner(room), [])
    _start(service, store, room)
    steps = [step for _, step, _ in service.calls]
    assert "push_combined" not in steps and "land" not in steps
    texts = _room_texts(store, room)
    assert LAND_PUSH_NOT_AVAILABLE in texts
    assert (
        texts[-1]
        == "Land didn't run because Zof couldn't check the work. See Zof's message above."
    )
