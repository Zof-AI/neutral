"""A full sandbox provider frees the slot of its longest-idle sandbox, never a working one."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

from tests.server.helpers import FakeSandboxLauncher
from zof_neutral.db.db_models import SqlConversation, SqlConversationMetadata, workspace_scope
from zof_neutral.onboarding.sandboxes.types import SANDBOXES_BUSY_MESSAGE, SandboxCapacityError
from zof_neutral.server.idle_sandboxes import IdleSandboxes
from zof_neutral.server.managed_hosts import (
    ManagedLaunchTracker,
    ManagedSandboxConfig,
    ManagedSandboxDeployment,
    launch_managed_host,
    relaunch_managed_host,
    resume_managed_host,
    stop_archived_session_sandbox,
)
from zof_neutral.server.routes import sessions as sessions_facade
from zof_neutral.server.routes._sessions import orchestration
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.stores.host_store import HostStore

pytestmark = pytest.mark.asyncio

_OWNER = "alice@example.com"
_LONG_AGO = 1_700_000_000


class _SlotLauncher(FakeSandboxLauncher):
    """A provider with a fixed number of slots whose stopped sandboxes keep their files."""

    def __init__(self, slots: int, **kwargs: Any) -> None:
        super().__init__(can_resume=True, **kwargs)
        self.slots = slots
        self.running: set[str] = set()
        self.on_stop: Any = None

    @property
    def capabilities(self):
        return replace(super().capabilities, pauses_only_on_stop=True)

    def is_running(self, sandbox_id: str) -> bool | None:
        return sandbox_id in self.running

    def run(self, sandbox_id: str, command: str, *, check: bool = True):
        if "zof-neutral host" in command:
            if len(self.running - {sandbox_id}) >= self.slots:
                raise SandboxCapacityError("sandbox.docker.max_concurrent is 2")
            self.running.add(sandbox_id)
        return super().run(sandbox_id, command, check=check)

    def stop(self, sandbox_id: str) -> None:
        if self.on_stop is not None:
            self.on_stop()
        super().stop(sandbox_id)
        self.running.discard(sandbox_id)


class _Registry:
    """The host connections this server holds."""

    def __init__(self) -> None:
        self.connections: dict[str, Any] = {}

    def get(self, host_id: str) -> Any:
        return self.connections.get(host_id)

    def deregister(self, host_id: str) -> bool:
        return self.connections.pop(host_id, None) is not None


class _World:
    def __init__(self, db_uri: str, slots: int = 2) -> None:
        self.hosts = HostStore(db_uri)
        self.conversations = SqlAlchemyConversationStore(db_uri)
        self.registry = _Registry()

        def register(invocation) -> None:
            self.hosts.upsert_on_connect(
                host_id=invocation.host_id, name=invocation.host_name, user_id=_OWNER
            )
            self.registry.connections[invocation.host_id] = SimpleNamespace(
                host_id=invocation.host_id, pending_stats={}
            )

        self.launcher = _SlotLauncher(slots, on_host_start=register)
        config = ManagedSandboxDeployment.single(
            ManagedSandboxConfig(
                server_url="https://srv.example.com",
                launcher_factory=lambda: self.launcher,
                token_ttl_s=3600,
            )
        )
        self.state = SimpleNamespace(
            host_registry=self.registry,
            managed_launches=ManagedLaunchTracker(),
            runner_router=None,
        )
        self.idle = IdleSandboxes(self.state, self.conversations, self.hosts)
        self.state.idle_sandboxes = self.idle
        self.config = self.state.sandbox_config = replace(config, idle=self.idle)

    async def launch(self) -> str:
        launched = await launch_managed_host(
            config=self.config, owner=_OWNER, host_store=self.hosts
        )
        return launched.host_id

    async def session(self, *, used_at: int = _LONG_AGO, **fields: Any):
        host_id = await self.launch()
        conv = self.conversations.create_conversation(
            host_id=host_id, workspace="/workspace", **fields
        )
        self.used(conv.id, used_at)
        return self.conversations.get_conversation(conv.id)

    def used(self, session_id: str, at: int) -> None:
        with self.conversations._session("test_backdate") as db:
            db.query(SqlConversation).filter_by(id=session_id).update({"updated_at": at})

    def set_meta(self, session_id: str, **values: Any) -> None:
        with self.conversations._session("test_meta") as db:
            db.query(SqlConversationMetadata).filter_by(id=session_id).update(values)

    def connect_runner(self, monkeypatch, conv, answer, *, used_at: int = _LONG_AGO) -> None:
        """Bind *conv* to a connected runner whose requests *answer* handles."""
        self.conversations.replace_runner_id(conv.id, "runner-1")
        client = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://runner")
        monkeypatch.setattr(sessions_facade, "_get_runner_client", AsyncMock(return_value=client))
        monkeypatch.setattr(orchestration, "_stop_host_runner_intentionally", AsyncMock())
        self.used(conv.id, used_at)

    def sandbox(self, conv) -> str:
        return self.hosts.get_host(conv.host_id).sandbox_id


@pytest.fixture
def world(db_uri: str) -> _World:
    return _World(db_uri)


async def _refused(world: _World) -> None:
    with pytest.raises(HTTPException) as refusal:
        await world.launch()
    assert refusal.value.status_code == 503
    assert refusal.value.detail == SANDBOXES_BUSY_MESSAGE


async def test_a_new_launch_takes_the_slot_of_the_longest_idle_sandbox(world):
    newer = await world.session(used_at=_LONG_AGO + 100)
    older = await world.session(used_at=_LONG_AGO)
    older_sandbox = world.sandbox(older)

    await world.launch()

    assert world.launcher.stopped == [older_sandbox]
    assert older_sandbox not in world.launcher.terminated
    # The host keeps its sandbox, so the session's next message wakes it with its files.
    host = world.hosts.get_host(older.host_id)
    assert host.sandbox_id == older_sandbox and host.status == "offline"
    assert world.registry.get(older.host_id) is None
    assert world.sandbox(newer) in world.launcher.running


async def test_a_released_sandbox_wakes_by_releasing_another(world):
    first = await world.session(used_at=_LONG_AGO)
    second = await world.session(used_at=_LONG_AGO + 50)
    third = await world.session(used_at=_LONG_AGO + 100)
    assert world.launcher.stopped == [world.sandbox(first)]

    await resume_managed_host(first.host_id, world.hosts, world.config, force=True)

    assert world.launcher.stopped == [world.sandbox(first), world.sandbox(second)]
    assert world.launcher.running == {world.sandbox(first), world.sandbox(third)}


async def test_a_relaunch_also_frees_a_slot(world):
    lost = await world.session()
    idle = await world.session()
    await world.idle.stop_if_idle(world.hosts.get_host(lost.host_id))
    await world.session(used_at=_LONG_AGO + 100)
    world.launcher.stopped.clear()

    await relaunch_managed_host(
        config=world.config, host=world.hosts.get_host(lost.host_id), host_store=world.hosts
    )
    assert world.launcher.stopped == [world.sandbox(idle)]


async def test_a_sandbox_of_another_workspace_can_be_released(world):
    with workspace_scope(7):
        other = await world.session(used_at=_LONG_AGO)
        other_sandbox = world.sandbox(other)
    await world.session(used_at=_LONG_AGO + 100)

    await world.launch()

    assert world.launcher.stopped == [other_sandbox]


async def test_waking_hands_the_new_proxy_its_repositories_and_credentials(world, monkeypatch):
    # Stopping the sandbox ended its proxy and revoked what that one held.
    from zof_neutral.inner.git_token_sources import OwnerGitTokens
    from zof_neutral.onboarding.sandboxes.types import RepoWorkspace
    from zof_neutral.server import zof_repository_binding as binding
    from zof_neutral.server.claude_key import CLAUDE_KEY_CREDENTIAL

    async def no_control_plane():
        return binding.FixedRepositories(None)

    monkeypatch.setattr(binding, "lookup_from_env", no_control_plane)
    conv = await world.session()
    await world.idle.stop_if_idle(world.hosts.get_host(conv.host_id))
    capabilities = replace(world.launcher.capabilities, uses_credential_proxy=True)
    monkeypatch.setattr(_SlotLauncher, "capabilities", capabilities)
    started: list[dict[str, Any]] = []

    def start_host(_self, _sandbox_id, **kwargs):
        started.append(kwargs)
        world.hosts.upsert_on_connect(
            host_id=kwargs["host_id"], name=kwargs["host_name"], user_id=_OWNER
        )
        return "/workspace"

    monkeypatch.setattr(_SlotLauncher, "start_host", start_host)
    repo = RepoWorkspace(url="https://github.com/acme/widgets.git", branch=None, repo_name="w")
    config = replace(
        world.config,
        owner_credentials={
            "github": lambda _owner: {"token": "gho_fake"},
            CLAUDE_KEY_CREDENTIAL: lambda _owner: {"api_key": "sk-ant-fake"},
        },
    )
    await resume_managed_host(conv.host_id, world.hosts, config, repos=[repo], force=True)

    [start] = started
    assert list(start["repos"]) == [repo]
    assert isinstance(start["git_tokens"], OwnerGitTokens)
    assert start["claude_key"] is not None


async def test_a_sandbox_wakes_while_zof_cannot_be_used(world, monkeypatch):
    # Its files are already there, so a broken connection must not keep the person out.
    from zof_neutral.onboarding.sandboxes.types import RepoWorkspace
    from zof_neutral.server import zof_repository_binding as binding

    async def broken():
        return binding.FixedRepositories(None, binding.CouldntCheck("not_configured"))

    monkeypatch.setenv(binding.CONTROL_PLANE_URL_ENV, "https://cp.example")
    monkeypatch.setattr(binding, "lookup_from_env", broken)
    conv = await world.session()
    await world.idle.stop_if_idle(world.hosts.get_host(conv.host_id))
    capabilities = replace(world.launcher.capabilities, uses_credential_proxy=True)
    monkeypatch.setattr(_SlotLauncher, "capabilities", capabilities)
    started: list[dict[str, Any]] = []

    def start_host(_self, _sandbox_id, **kwargs):
        started.append(kwargs)
        world.hosts.upsert_on_connect(
            host_id=kwargs["host_id"], name=kwargs["host_name"], user_id=_OWNER
        )
        return "/workspace"

    monkeypatch.setattr(_SlotLauncher, "start_host", start_host)
    repo = RepoWorkspace(url="https://github.com/acme/widgets.git", branch=None, repo_name="w")
    await resume_managed_host(conv.host_id, world.hosts, world.config, repos=[repo], force=True)
    assert len(started) == 1 and started[0]["git_tokens"] is not None


def _running(world, conv, monkeypatch):
    world.conversations.set_session_live_status(conv.id, "running")


def _background(world, conv, monkeypatch):
    world.set_meta(conv.id, background_work_running=True)


def _approval(world, conv, monkeypatch):
    world.set_meta(conv.id, pending_elicitation_count=1)


def _just_used(world, conv, monkeypatch):
    from zof_neutral.db.utils import now_epoch

    world.used(conv.id, now_epoch())


def _host_call(world, conv, monkeypatch):
    world.registry.get(conv.host_id).pending_stats["r1"] = object()


def _connected_elsewhere(world, conv, monkeypatch):
    world.registry.connections.pop(conv.host_id)


def _launching(world, conv, monkeypatch):
    world.state.managed_launches.begin(conv.id)


def _working_child(world, conv, monkeypatch):
    child = world.conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=conv.id
    )
    world.conversations.set_session_live_status(child.id, "running")


def _working_side_chat(world, conv, monkeypatch):
    chat = world.conversations.create_conversation(side_chat_parent_id=conv.id)
    world.conversations.set_session_live_status(chat.id, "running")


def _unreadable(world, conv, monkeypatch):
    def fail(_ids):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(world.conversations, "sessions_with_pending_inputs", fail)


@pytest.mark.parametrize(
    "use",
    [
        _running,
        _background,
        _approval,
        _just_used,
        _host_call,
        _connected_elsewhere,
        _launching,
        _working_child,
        _working_side_chat,
        _unreadable,
    ],
)
async def test_a_sandbox_in_use_is_never_released(db_uri, monkeypatch, use):
    world = _World(db_uri, slots=1)
    conv = await world.session()
    use(world, conv, monkeypatch)
    await _refused(world)
    assert world.launcher.stopped == []
    assert world.sandbox(conv) in world.launcher.running


async def test_a_sandbox_no_session_uses_yet_is_not_released(db_uri):
    # Its launch is about to bind it.
    world = _World(db_uri, slots=1)
    await world.launch()
    await _refused(world)


def _ok(body: Any) -> httpx.Response:
    return httpx.Response(200, json=body)


def _idle_runner(**programs: Any) -> httpx.Response:
    return _ok({"working": False, "other_programs": False, **programs})


def _runner(*, work=_idle_runner, terminals=lambda: _ok({"data": []})):
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/runner/work":
            assert request.url.params["programs"] == "true"
            return work()
        return terminals()

    return answer


def _no_answer() -> httpx.Response:
    raise httpx.ReadTimeout("no answer")


@pytest.mark.parametrize(
    "work",
    [
        lambda: _ok({"working": True}),  # a timer, an async tool or a command still runs
        lambda: httpx.Response(404, json={"detail": "Not Found"}),  # an older runner
        lambda: httpx.Response(500),
        lambda: _ok({}),
        lambda: httpx.Response(200, text="not json"),
        _no_answer,
    ],
    ids=["working", "older-runner", "error", "no-field", "not-json", "no-answer"],
)
async def test_only_a_runner_that_says_it_is_idle_lets_its_sandbox_stop(db_uri, monkeypatch, work):
    world = _World(db_uri, slots=1)
    conv = await world.session()
    world.connect_runner(monkeypatch, conv, _runner(work=work))
    await _refused(world)
    assert world.launcher.stopped == []

    world.connect_runner(monkeypatch, conv, _runner())
    await world.launch()
    assert world.launcher.stopped == [world.sandbox(conv)]


async def test_a_runner_that_never_answers_counts_as_working(db_uri, monkeypatch):
    from zof_neutral.server import idle_sandboxes

    monkeypatch.setattr(idle_sandboxes, "_RUNNER_READ_TIMEOUT_S", 0.05)
    world = _World(db_uri, slots=1)
    conv = await world.session()

    async def hang(_request):
        await asyncio.sleep(30)

    world.connect_runner(monkeypatch, conv, hang)
    assert await world.idle.stop_if_idle(world.hosts.get_host(conv.host_id)) is False


async def test_archiving_leaves_a_helper_whose_runner_has_a_timer(world, monkeypatch):
    monkeypatch.setattr(_SlotLauncher, "stop_when_archived", lambda self, **_: True)
    conv = await world.session()
    child = world.conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=conv.id
    )
    world.connect_runner(monkeypatch, child, _runner(work=lambda: _ok({"working": True})))
    assert await _archive(world, conv) is False
    world.connect_runner(monkeypatch, child, _runner())
    assert await _archive(world, conv) is True


async def test_a_sandbox_idle_for_a_moment_is_not_taken(db_uri, monkeypatch):
    # Otherwise two people sharing the last slot would keep stopping each other.
    from zof_neutral.db.utils import now_epoch

    world = _World(db_uri, slots=1)
    conv = await world.session()
    world.connect_runner(monkeypatch, conv, _runner(), used_at=now_epoch() - 240)
    await _refused(world)
    world.used(conv.id, now_epoch() - 301)
    await world.launch()
    assert world.launcher.stopped == [world.sandbox(conv)]


@pytest.mark.parametrize(
    "answer",
    [
        lambda: _idle_runner(other_programs=True),
        lambda: _idle_runner(other_programs=None),  # it could not read them
        lambda: _ok({"working": False}),
        None,  # no runner is left to ask
    ],
    ids=["programs", "unreadable", "no-field", "no-runner"],
)
async def test_programs_left_running_get_an_hour(db_uri, monkeypatch, answer):
    from zof_neutral.db.utils import now_epoch

    world = _World(db_uri, slots=1)
    not_an_hour = now_epoch() - 3_500
    conv = await world.session(used_at=not_an_hour)
    if answer is not None:
        world.connect_runner(monkeypatch, conv, _runner(work=answer), used_at=not_an_hour)
    await _refused(world)
    # A forgotten dev server can't hold the slot all day.
    world.used(conv.id, now_epoch() - 3_601)
    await world.launch()
    assert world.launcher.stopped == [world.sandbox(conv)]


async def test_a_sandbox_with_nothing_left_running_goes_first(world, monkeypatch):
    from zof_neutral.db.utils import now_epoch

    # Idle far longer, but no runner is left to say that nothing runs in it.
    older = await world.session(used_at=_LONG_AGO)
    quiet = await world.session()
    world.connect_runner(monkeypatch, quiet, _runner(), used_at=now_epoch() - 600)
    await world.launch()
    assert world.launcher.stopped == [world.sandbox(quiet)]
    await world.launch()
    assert world.launcher.stopped == [world.sandbox(quiet), world.sandbox(older)]


async def test_the_owner_of_a_sandbox_paused_to_make_room_is_told_once(world):
    from zof_neutral.server.idle_sandboxes import SANDBOX_PAUSED_CODE, SANDBOX_PAUSED_NOTICE

    first = await world.session(used_at=_LONG_AGO)
    second = await world.session(used_at=_LONG_AGO + 50)
    child = world.conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=first.id
    )
    world.used(child.id, _LONG_AGO)
    await world.launch()

    def notices(session_id: str) -> list[Any]:
        return [
            (item.data.code, item.data.message, item.data.level)
            for item in world.conversations.list_items(session_id).data
        ]

    assert notices(first.id) == [(SANDBOX_PAUSED_CODE, SANDBOX_PAUSED_NOTICE, "info")]
    assert notices(second.id) == notices(child.id) == []


async def test_archiving_posts_no_notice(world, monkeypatch):
    monkeypatch.setattr(_SlotLauncher, "stop_when_archived", lambda self, **_: True)
    conv = await world.session()
    assert await _archive(world, conv) is True
    assert world.conversations.list_items(conv.id).data == []


@pytest.mark.parametrize(
    ("terminal", "released"),
    [
        ({"terminal_name": "bash", "session_key": "s1", "running": True}, False),
        ({"terminal_name": "claude", "session_key": "s2", "running": True}, False),
        ({"terminal_name": "claude", "session_key": "main", "running": True}, True),
        ({"terminal_name": "tui", "session_key": "main", "running": True}, True),
        ({"terminal_name": "bash", "session_key": "s1", "running": False}, True),
    ],
)
async def test_an_open_shell_keeps_the_sandbox_but_the_agents_own_screen_does_not(
    db_uri, monkeypatch, terminal, released
):
    world = _World(db_uri, slots=1)
    conv = await world.session()
    world.connect_runner(
        monkeypatch, conv, _runner(terminals=lambda: _ok({"data": [{"metadata": terminal}]}))
    )
    host = world.hosts.get_host(conv.host_id)
    assert await world.idle.stop_if_idle(host) is released


async def test_an_attached_terminal_keeps_the_sandbox(world):
    conv = await world.session()
    host = world.hosts.get_host(conv.host_id)
    async with world.idle.using(conv):
        assert await world.idle.stop_if_idle(host) is False
    # What was just opened or woken is about to be used.
    assert await world.idle.stop_if_idle(host) is False
    world.idle._last_used.clear()
    assert await world.idle.stop_if_idle(host) is True


async def test_a_message_that_arrived_first_keeps_the_sandbox(world):
    conv = await world.session()
    with orchestration._mark_dispatch_in_flight(conv.id):
        assert await world.idle.stop_if_idle(world.hosts.get_host(conv.host_id)) is False


async def test_a_message_arriving_during_the_idle_check_keeps_the_sandbox(world, monkeypatch):
    conv = await world.session()
    reads = world.conversations.sessions_with_pending_inputs
    with orchestration.contextlib.ExitStack() as message:
        # The last read before the decision: the message lands while it runs.
        def read(ids):
            message.enter_context(orchestration._mark_dispatch_in_flight(conv.id))
            return reads(ids)

        monkeypatch.setattr(world.conversations, "sessions_with_pending_inputs", read)
        assert await world.idle.stop_if_idle(world.hosts.get_host(conv.host_id)) is False
    assert world.launcher.stopped == []


async def test_a_message_arriving_while_its_sandbox_stops_waits_for_it(world):
    conv = await world.session()
    child = world.conversations.create_conversation(
        kind="sub_agent", parent_conversation_id=conv.id
    )
    side_chat = world.conversations.create_conversation(side_chat_parent_id=conv.id)
    loop = asyncio.get_running_loop()
    waits: list[asyncio.Task[bool]] = []
    early: list[bool] = []

    async def arrive() -> None:
        for row in (conv, child, side_chat):
            waits.append(asyncio.create_task(world.idle.wait_until_stopped(row)))
        await asyncio.sleep(0.05)
        early.extend(task.done() for task in waits)

    # Stopping runs on a worker thread, so the message is handled in the middle of it.
    world.launcher.on_stop = lambda: asyncio.run_coroutine_threadsafe(arrive(), loop).result(5)
    world.used(child.id, _LONG_AGO)
    world.used(side_chat.id, _LONG_AGO)

    assert await world.idle.stop_if_idle(world.hosts.get_host(conv.host_id)) is True
    assert early == [False, False, False]
    assert await asyncio.gather(*waits) == [True, True, True]
    assert await world.idle.wait_until_stopped(conv) is False


async def test_bringing_a_runner_online_waits_out_a_stop_and_holds_off_the_next(
    world, monkeypatch
):
    conv = await world.session()
    host = world.hosts.get_host(conv.host_id)
    held: list[bool] = []

    async def connect(**_kwargs):
        held.append(await world.idle.stop_if_idle(host))
        return None, conv

    monkeypatch.setattr(orchestration, "_ensure_runner_connected", connect)
    with world.idle._hold(conv.host_id, [conv.id]):
        connecting = asyncio.create_task(
            orchestration.ensure_runner_connected(
                session_id=conv.id,
                conv=conv,
                app_state=world.state,
                conversation_store=world.conversations,
                runner_router=None,
            )
        )
        await asyncio.sleep(0.05)
        assert held == []
    await connecting
    # In use while the runner comes up and is handed its work; later it can stop again.
    assert held == [False]
    assert await world.idle.stop_if_idle(host) is False
    world.idle._last_used.clear()
    assert await world.idle.stop_if_idle(host) is True


async def test_a_failed_stop_tries_the_next_and_frees_waiting_messages(world, monkeypatch):
    first = await world.session(used_at=_LONG_AGO)
    second = await world.session(used_at=_LONG_AGO + 50)
    refused = world.sandbox(first)
    stop = world.launcher.stop

    def flaky(sandbox_id: str) -> None:
        if sandbox_id == refused:
            raise RuntimeError("daemon error")
        stop(sandbox_id)

    monkeypatch.setattr(world.launcher, "stop", flaky)
    await world.launch()
    assert world.launcher.stopped == [world.sandbox(second)]
    assert await world.idle.wait_until_stopped(first) is False


async def test_two_launches_take_two_different_slots(world):
    first = await world.session(used_at=_LONG_AGO)
    second = await world.session(used_at=_LONG_AGO + 50)
    await asyncio.gather(world.launch(), world.launch())
    assert sorted(world.launcher.stopped) == sorted([world.sandbox(first), world.sandbox(second)])
    assert len(world.launcher.running) == 2


async def _archive(world, conv) -> bool:
    world.conversations.update_conversation(conv.id, archived=True)
    return await stop_archived_session_sandbox(
        world.conversations.get_conversation(conv.id),
        world.hosts,
        world.conversations,
        world.config,
    )


async def test_archiving_frees_the_slot_even_with_finished_helpers(world, monkeypatch):
    monkeypatch.setattr(_SlotLauncher, "stop_when_archived", lambda self, **_: True)
    conv = await world.session()
    world.conversations.create_conversation(kind="sub_agent", parent_conversation_id=conv.id)
    sandbox = world.sandbox(conv)
    assert await _archive(world, conv) is True
    assert world.launcher.stopped == [sandbox] and world.launcher.terminated == []


async def test_archiving_frees_the_slot_of_a_sandbox_just_used(world, monkeypatch):
    monkeypatch.setattr(_SlotLauncher, "stop_when_archived", lambda self, **_: True)
    conv = await world.session()
    async with world.idle.using(conv):
        pass
    assert await _archive(world, conv) is True


async def test_archiving_leaves_a_sandbox_a_helper_or_another_session_uses(world, monkeypatch):
    monkeypatch.setattr(_SlotLauncher, "stop_when_archived", lambda self, **_: True)
    conv = await world.session()
    _working_child(world, conv, monkeypatch)
    assert await _archive(world, conv) is False

    shared = await world.session()
    world.conversations.create_conversation(host_id=shared.host_id, workspace="/workspace")
    assert await _archive(world, shared) is False
    assert world.launcher.stopped == []


async def test_an_unarchive_during_the_check_keeps_the_sandbox(world, monkeypatch):
    conv = await world.session()

    def undo(self, **_):
        world.conversations.update_conversation(conv.id, archived=False)
        return True

    monkeypatch.setattr(_SlotLauncher, "stop_when_archived", undo)
    assert await _archive(world, conv) is False
    assert world.launcher.stopped == []


async def test_a_working_sandbox_that_only_lost_its_connection_is_not_restarted(world):
    conv = await world.session()
    world.registry.deregister(conv.host_id)
    assert (
        await orchestration._maybe_relaunch_managed_sandbox(
            session_id=conv.id,
            conv=conv,
            app_state=world.state,
            conversation_store=world.conversations,
        )
        is False
    )
    assert world.launcher.resumed == []
