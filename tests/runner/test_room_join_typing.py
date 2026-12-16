"""Once a room has agents nothing typed by hand reaches its own terminals, on a real tmux."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import json
import os
import pty
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import pytest_asyncio
import uvicorn
import websockets

from tests.runner.conftest import _FakeProcessManager, _ScriptedHarnessClient
from tests.runner.helpers import NullServerClient
from tests.server.test_neutral_rooms import _closing_room, _SavedInputs
from zof_neutral.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec, TerminalEnvSpec
from zof_neutral.inner.terminal import TerminalInstance
from zof_neutral.runner import create_runner_app
from zof_neutral.runner.direct_attach import (
    create_direct_attach_app,
    start_direct_attach_listener,
)
from zof_neutral.runner.native.interrupt import STOP_KEYS
from zof_neutral.runner.resource_registry import (
    CLAUDE_NATIVE_TERMINAL_ROLE,
    SessionResourceRegistry,
)
from zof_neutral.runner.session_init_protocol import build_runner_session_init_payload
from zof_neutral.server.feature_flags import FEATURES_ENV_VAR, Feature, FeatureFlags
from zof_neutral.server.neutral_room_handoff import _close_terminals
from zof_neutral.server.neutral_rooms import RoomAgent, RoomService, has_room_agents
from zof_neutral.server.room_direct_writes import room_typing_refusal
from zof_neutral.spec.types import AgentSpec
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.terminals import TerminalRegistry
from zof_neutral.terminals.typing_closure import TYPING_CLOSED

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("tmux") is None, reason="needs tmux"
)

ROOMS_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
OWN = "terminal_claude_main"
SHELL = "terminal_bash_s1"


class _Person:
    """Someone attached to a terminal straight through tmux, as the launchers do."""

    def __init__(self, instance: TerminalInstance, *flags: str) -> None:
        self._shown = b""
        self.keyboard, screen = pty.openpty()
        env = {key: value for key, value in os.environ.items() if key != "TMUX"}
        address = ["-S", str(instance.socket_path), "-f", os.devnull]
        self.process = subprocess.Popen(
            ["tmux", *address, "attach", *flags, "-t", instance.tmux_target],
            stdin=screen,
            stdout=screen,
            stderr=screen,
            env={**env, "TERM": "xterm-256color"},
            start_new_session=True,
        )
        os.close(screen)
        os.set_blocking(self.keyboard, False)

    def screen(self) -> str:
        """Everything shown so far; read often, so a full terminal never stalls the client."""
        while True:
            try:
                shown = os.read(self.keyboard, 65536)
            except OSError:
                break
            if not shown:
                break
            self._shown += shown
        return self._shown.decode(errors="replace")

    def type(self, line: str) -> None:
        self.screen()
        with contextlib.suppress(OSError):
            os.write(self.keyboard, f"{line}\r".encode())

    def paste(self, text: str) -> None:
        self.screen()
        with contextlib.suppress(OSError):
            os.write(self.keyboard, f"\x1b[200~{text}\x1b[201~".encode())

    def leave_now(self) -> None:
        """Give the terminal back early, in a test that attaches many."""
        self.process.kill()
        self.process.wait()

    @property
    def attached(self) -> bool:
        return self.process.poll() is None

    def leave(self) -> None:
        if self.attached:
            self.process.kill()
        self.process.wait()
        os.close(self.keyboard)


@dataclass
class _Room:
    """A room whose own agent and one shell run on a real runner."""

    service: RoomService
    conv: Any
    app: Any
    store: Any
    resources: SessionResourceRegistry
    folder: Path
    url: str
    people: list[_Person]
    link: SimpleNamespace
    typing: Any
    attach_handler: Any
    settings: str = ""

    def instance(self, name: str = "claude", key: str = "main") -> TerminalInstance:
        registry = self.resources.terminal_registry
        assert registry is not None
        found = registry.get(self.conv.id, name, key)
        assert found is not None
        return found

    def attach(self, *flags: str, name: str = "claude", key: str = "main") -> _Person:
        person = _Person(self.instance(name, key), *flags)
        self.people.append(person)
        return person

    def typed(self) -> str:
        path = self.folder / "typed"
        return path.read_text() if path.exists() else ""

    async def lands(self, person: _Person, word: str, *, within: float = 5.0) -> bool:
        """Whether *word*, typed by *person*, runs in the room's folder."""
        for _ in range(int(within / 0.25)):
            person.type(f"echo {word} >> typed")
            await asyncio.sleep(0.25)
            if word in self.typed():
                return True
        return False

    async def join(self) -> None:
        await self.service.add(
            self.conv,
            "leila",
            "codex-native",
            agent_store=self.app.state.agent_store,
            app=self.app,
        )

    async def leave(self) -> None:
        labels = self.store.get_conversation(self.conv.id).labels
        (key,) = [each.rsplit(".", 1)[1] for each in labels if each.startswith("neutral.agent.")]
        await self.service.remove(self.app, self.conv, "leila", key)

    def has_agents(self) -> bool:
        return has_room_agents(self.store.get_conversation(self.conv.id).labels)


def _bash(folder: Path) -> TerminalEnvSpec:
    return TerminalEnvSpec(
        command="bash",
        args=["--noprofile", "--norc"],
        os_env=OSEnvSpec(
            type="caller_process", cwd=str(folder), sandbox=OSEnvSandboxSpec(type="none")
        ),
    )


class _LabelServer(NullServerClient):
    """Answers the runner's question about a room from the real store, while the link is up."""

    def __init__(self, store: Any, link: Any) -> None:
        self.store, self.link = store, link

    async def get(self, url: str, **_kwargs: Any) -> httpx.Response:
        if not self.link.up:
            raise httpx.ConnectError("server unreachable")
        conv = self.store.get_conversation(url.split("/")[3])
        state = SimpleNamespace(feature_flags=ROOMS_ON if self.link.rooms else FeatureFlags())
        closed = room_typing_refusal(state, conv) is not None
        answer = {"id": conv.id, "labels": {}, "typing_closed": closed}
        if self.link.older:
            del answer["typing_closed"]
        return httpx.Response(200, json=answer)


async def _any_agent(_agent_id: str, _session_id: str | None = None) -> AgentSpec:
    return AgentSpec(spec_version=1, name="t")


@pytest_asyncio.fixture
async def room(
    tmp_path: Path, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Room]:
    # The server alone decides, so this computer's own setting is off.
    monkeypatch.delenv(FEATURES_ENV_VAR, raising=False)
    store = SqlAlchemyConversationStore(db_uri)
    conv, service, _, app = _closing_room(store)
    app.state.session_inputs = _SavedInputs(0)
    link = SimpleNamespace(up=True, drop_answer=None, rooms=True, older=False)
    folder = tmp_path / "room"
    folder.mkdir()
    registry = TerminalRegistry()
    resources = SessionResourceRegistry(terminal_registry=registry)
    runner_app = create_runner_app(
        terminal_registry=registry,
        resource_registry=resources,
        server_client=_LabelServer(store, link),  # type: ignore[arg-type]
    )
    server = uvicorn.Server(
        uvicorn.Config(runner_app, host="127.0.0.1", port=0, log_level="error", lifespan="off")
    )
    serving = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}")

    async def post(path: str, json: Any = None, timeout: float = 10.0, headers: Any = None) -> Any:
        if not link.up:
            raise ConnectionError("tunnel closed")
        if path.endswith("/events"):
            # The interrupt of the agent's turn; none runs here.
            return SimpleNamespace(status_code=200)
        answer = await client.post(path, json=json, timeout=timeout, headers=headers)
        if link.drop_answer is not None and path.endswith(link.drop_answer):
            link.up = False
            raise ConnectionError("tunnel closed")
        return answer

    runner = SimpleNamespace(post=post, get=client.get, delete=client.delete)

    async def connected(_session: str) -> Any:
        return runner

    folder_answer = service._runner_call

    async def call(session: str, step: str, payload: dict[str, Any]) -> Any:
        if step == "room_folder":
            return await folder_answer(session, step, payload)
        return await RoomService._runner_call(service, session, step, payload)

    service._runner = connected  # type: ignore[method-assign]
    service._runner_call = call  # type: ignore[method-assign]
    await resources.launch_auxiliary_terminal(
        conv.id, "claude", "main", _bash(folder), resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
    )
    await resources.launch_auxiliary_terminal(conv.id, "bash", "s1", _bash(folder))
    made = _Room(
        service,
        conv,
        app,
        store,
        resources,
        folder,
        f"ws://127.0.0.1:{port}/v1/sessions/{conv.id}/resources/terminals",
        [],
        link,
        runner_app.state.room_typing,
        runner_app.state.terminal_attach_handler,
    )
    made.settings = await _settings(made)
    try:
        yield made
    finally:
        for person in made.people:
            person.leave()
        await registry.cleanup_conversation(conv.id)
        await client.aclose()
        server.should_exit = True
        await serving


async def test_everyone_already_typing_is_disconnected_when_an_agent_joins(room: _Room) -> None:
    """The launcher attached before the join, a direct web tab and the agent's own shell."""
    launcher = room.attach()
    in_shell = room.attach(name="bash", key="s1")
    shell = room.instance("bash", "s1")
    assert await room.lands(launcher, "before-launcher")
    assert await room.lands(in_shell, "before-shell")
    async with websockets.connect(f"{room.url}/{OWN}/attach") as tab:
        await tab.send(b"echo before-tab >> typed\r")
        for _ in range(40):
            if "before-tab" in room.typed():
                break
            await asyncio.sleep(0.1)
        assert "before-tab" in room.typed()

        await room.join()

        assert room.has_agents()
        before = room.typed()
        tab_shown = b""
        with contextlib.suppress(websockets.ConnectionClosed):
            await tab.send(b"echo after-tab >> typed\r")
        with pytest.raises(websockets.ConnectionClosed) as tab_closed:
            while True:
                part = await asyncio.wait_for(tab.recv(), timeout=10)
                tab_shown += part if isinstance(part, bytes) else b""
    assert not await room.lands(launcher, "after-launcher", within=1.5)
    assert not await room.lands(in_shell, "after-shell", within=1.5)
    assert room.typed() == before
    await _all_left([launcher, in_shell])
    # Each is told plainly why typing stopped, and where to write instead.
    told = f"Write in the room instead: zof-neutral attach {room.conv.id}"
    assert "Typing here has stopped: other agents joined" in launcher.screen()
    assert told in launcher.screen()
    assert told in tab_shown.decode(errors="replace")
    assert tab_closed.value.rcvd is not None
    assert (tab_closed.value.rcvd.code, tab_closed.value.rcvd.reason) == (4405, TYPING_CLOSED)
    assert not await shell.is_alive()
    # The agent's own terminal stays, for people watching.
    assert await room.instance().is_alive()


async def test_attaches_racing_the_join_cannot_type_after_it(room: _Room) -> None:
    """Attaches before, during and after the join all end the same way."""
    joined = asyncio.Event()

    async def keep_attaching() -> None:
        # Capped, since each one holds a pseudo-terminal the whole machine shares.
        for _ in range(12):
            room.attach().type("echo racing >> typed")
            await asyncio.sleep(0.05)
            if joined.is_set():
                return

    racing = asyncio.create_task(keep_attaching())
    await asyncio.sleep(0.1)
    await room.join()
    joined.set()
    await racing
    assert len(room.people) > 3
    await _nobody_can_type(room, [*room.people, room.attach()])


async def test_several_attaching_at_once_beside_a_busy_viewer_cannot_type(room: _Room) -> None:
    watching = room.attach("-r")
    await asyncio.sleep(0.5)
    await room.join()
    assert watching.attached
    for _ in range(3):
        together = [room.attach() for _ in range(4)]
        watching.type("x")
        await _nobody_can_type(room, together)


async def _all_left(people: list[_Person]) -> None:
    """tmux says why through the person's shell, which takes a moment to finish."""
    for _ in range(60):
        for person in people:
            person.screen()
        if not any(person.attached for person in people):
            return
        await asyncio.sleep(0.1)
    raise AssertionError("someone is still attached")


async def _debug_clients(room: _Room) -> str:
    inst = room.instance()
    try:
        ver = subprocess.run(["tmux", "-V"], capture_output=True, text=True).stdout.strip()
    except Exception as e:
        ver = repr(e)
    try:
        clients = await inst._tmux_output("list-clients", "-F", "#{client_name} ro=#{client_readonly} kt=#{client_key_table}")
    except Exception as e:
        clients = repr(e)
    try:
        panes = await inst._tmux_output("list-panes", "-a", "-F", "#{pane_id} off=#{pane_input_off}")
    except Exception as e:
        panes = repr(e)
    try:
        opts = await inst._tmux_output("show-options", "-g", "key-table")
    except Exception as e:
        opts = repr(e)
    return f"ver={ver} clients=[{clients}] panes=[{panes}] keytable=[{opts}] typed={room.typed()!r}"


async def _nobody_can_type(room: _Room, people: list[_Person]) -> None:
    """Keys, a paste and tmux's own shortcuts all reach nothing, and the first one leaves."""
    paste = "\x1b[200~echo after-join >> typed\x1b[201~"
    for keys in ("echo after-join >> typed", paste, "\x02c", "\x02:select-pane -e"):
        for person in people:
            person.type(keys)
        await asyncio.sleep(0.2)
    try:
        await _all_left(people)
    except AssertionError:
        raise AssertionError("someone is still attached: " + await _debug_clients(room))
    assert "after-join" not in room.typed()
    assert await room.instance()._tmux_output("list-panes", "-a", "-F", "#{pane_input_off}") == (
        "1\n"
    )


async def test_viewers_keep_watching_and_a_direct_tab_is_told_to_use_the_room(room: _Room) -> None:
    watching = room.attach("-r")
    async with websockets.connect(f"{room.url}/{OWN}/attach?read_only=true") as viewer:
        await viewer.recv()
        await room.join()

        assert watching.attached
        async with websockets.connect(f"{room.url}/{OWN}/attach") as tab:
            with pytest.raises(websockets.ConnectionClosed) as closed:
                while True:
                    await asyncio.wait_for(tab.recv(), timeout=5)
        assert closed.value.rcvd is not None
        assert closed.value.rcvd.code == 4405
        assert "Type in the room" in closed.value.rcvd.reason
        await viewer.ping()


async def test_a_link_to_the_runner_itself_stops_typing_in_this_room_only(room: _Room) -> None:
    """Its token stays valid for the runner's other sessions, so the room decides, not the link."""
    listener = await start_direct_attach_listener(
        create_direct_attach_app(
            room.attach_handler, token="runner-link", allowed_origins=frozenset()
        )
    )
    assert listener is not None
    other = await room.resources.launch_auxiliary_terminal(
        "other-chat",
        "claude",
        "main",
        _bash(room.folder),
        resource_role=CLAUDE_NATIVE_TERMINAL_ROLE,
    )
    assert other.id == OWN

    def link(session: str) -> str:
        base = f"ws://127.0.0.1:{listener.port}/v1/sessions/{session}"
        return f"{base}/resources/terminals/{OWN}/attach?token=runner-link"

    async def types(session: str, word: str) -> tuple[bool, int | None]:
        """Whether *word* runs, typed through the link, and the code it was closed with."""
        code = None
        async with websockets.connect(link(session)) as tab:
            try:
                await tab.send(f"echo {word} >> typed\r".encode())
                for _ in range(20):
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(tab.recv(), timeout=0.1)
                    if word in room.typed():
                        break
            except websockets.ConnectionClosed as closed:
                code = closed.rcvd.code if closed.rcvd is not None else None
        return word in room.typed(), code

    try:
        assert await types(room.conv.id, "room-before") == (True, None)
        async with websockets.connect(link(room.conv.id)) as kept_open:
            await kept_open.recv()
            await room.join()
            with pytest.raises(websockets.ConnectionClosed) as closed:
                while True:
                    await kept_open.send(b"echo kept-open >> typed\r")
                    await asyncio.wait_for(kept_open.recv(), timeout=10)
            assert closed.value.rcvd is not None and closed.value.rcvd.code == 4405
        assert await types(room.conv.id, "room-after") == (False, 4405)
        assert "kept-open" not in room.typed()
        assert await types("other-chat", "other-after") == (True, None)
    finally:
        await room.resources.close_terminal("other-chat", OWN)
        await listener.stop()


async def test_no_shell_starts_in_the_rooms_folder_after_the_join(room: _Room) -> None:
    await room.join()
    with pytest.raises(RuntimeError, match="Type in the room"):
        await room.resources.launch_auxiliary_terminal(
            room.conv.id, "bash", "s2", _bash(room.folder)
        )


async def test_typing_opens_again_when_the_last_agent_leaves(room: _Room) -> None:
    await room.join()
    await room.leave()
    assert not room.has_agents()
    # Back to the room's one agent: people type, use shortcuts, open shells and tabs as before.
    await _can_be_used(room)
    async with websockets.connect(f"{room.url}/{OWN}/attach") as tab:
        await tab.send(b"echo tab-again >> typed\r")
        for _ in range(50):
            if "tab-again" in room.typed():
                break
            await asyncio.sleep(0.1)
    assert "tab-again" in room.typed()


async def test_a_failed_save_lets_people_type_again(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_room: str, _agent: Any) -> None:
        raise RuntimeError("database is down")

    monkeypatch.setattr(room.service, "_save_agent", broken)
    with pytest.raises(RuntimeError):
        await room.join()
    assert not room.has_agents()
    assert await room.lands(room.attach(), "still-open")


async def _settings(room: _Room) -> str:
    tmux = room.instance()._tmux_output
    return await tmux("show-options", "-g") + await tmux(
        "display-message", "-p", "#{pane_input_off}"
    )


async def _can_be_used(room: _Room) -> None:
    """People can type and start a shell, and every terminal setting is what it was."""
    person = room.attach()
    assert await room.lands(person, "open-after-all")
    await room.resources.launch_auxiliary_terminal(room.conv.id, "bash", "s9", _bash(room.folder))
    assert await _settings(room) == room.settings


async def test_a_link_lost_during_the_join_reopens_once_the_server_is_back(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The runner closed typing, but neither its answer nor the undo got through."""
    from zof_neutral.runner import room_typing
    from zof_neutral.server.neutral_room_folder import RetryLater

    room.link.drop_answer = "/close_typing"
    with pytest.raises(RetryLater):
        await room.join()
    # As when the join is long past; one still under way is never reopened (see below).
    monkeypatch.setattr(room_typing, "_CHECK_AFTER_S", 0.0)
    assert not room.has_agents()
    assert not await room.lands(room.attach(), "still-closed", within=1.0)

    await room.typing.server_is_back()
    assert not await room.lands(room.attach(), "still-closed", within=1.0)
    room.link.up = True
    await room.typing.server_is_back()
    await _can_be_used(room)


@pytest.mark.parametrize(
    "answer, types",
    [("closed", False), ("offline", False), ("rooms off", True), ("older server", True)],
)
async def test_a_runner_that_starts_again_keeps_its_room_closed(
    room: _Room, answer: str, types: bool
) -> None:
    """It has forgotten the join, and the agent's terminal it starts is a new one."""
    await room.join()
    conv = room.store.get_conversation(room.conv.id)
    room.link.rooms, room.link.up = answer != "rooms off", answer != "offline"
    room.link.older = answer == "older server"
    registry = TerminalRegistry()
    resources = SessionResourceRegistry(terminal_registry=registry)
    again = create_runner_app(
        process_manager=_FakeProcessManager(_ScriptedHarnessClient([])),  # type: ignore[arg-type]
        terminal_registry=registry,
        resource_registry=resources,
        server_client=_LabelServer(room.store, room.link),  # type: ignore[arg-type]
        spec_resolver=_any_agent,
    )
    payload = build_runner_session_init_payload(
        replace(conv, agent_id="ag_room"), server_version="test", suppress_recovery_turn=True
    )
    transport = httpx.ASGITransport(app=again)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
            started = await client.post("/v1/sessions", json=payload, timeout=30.0)
        assert started.status_code == 201, started.text
        await resources.launch_auxiliary_terminal(
            conv.id,
            "claude",
            "main",
            _bash(room.folder),
            resource_role=CLAUDE_NATIVE_TERMINAL_ROLE,
        )
        own = registry.get(conv.id, "claude", "main")
        assert own is not None
        person = _Person(own)
        room.people.append(person)
        assert await room.lands(person, "after-restart", within=5.0 if types else 1.5) is types
        assert registry.typing_closed(conv.id) is not types
    finally:
        await registry.cleanup_conversation(conv.id)


async def test_a_join_ends_typing_into_the_sub_agents_terminals_too(room: _Room) -> None:
    """They work in the room's folder, and take input again when the room has one agent."""
    child = room.store.create_conversation(
        kind="sub_agent", parent_conversation_id=room.conv.id, runner_id="runner-of-the-room"
    ).id
    registry = room.resources.terminal_registry
    assert registry is not None
    await room.resources.launch_auxiliary_terminal(
        child, "claude", "main", _bash(room.folder), resource_role=CLAUDE_NATIVE_TERMINAL_ROLE
    )
    await room.resources.launch_auxiliary_terminal(child, "bash", "s1", _bash(room.folder))
    own, shell = registry.get(child, "claude", "main"), registry.get(child, "bash", "s1")
    assert own is not None and shell is not None

    def attach(instance: TerminalInstance) -> _Person:
        person = _Person(instance)
        room.people.append(person)
        return person

    try:
        launcher, in_shell = attach(own), attach(shell)
        assert await room.lands(launcher, "sub-before")
        assert await room.lands(in_shell, "sub-shell")
        await room.join()
        assert not await room.lands(launcher, "sub-after", within=1.5)
        assert not await room.lands(in_shell, "sub-after", within=1.5)
        assert not await room.lands(attach(own), "sub-after", within=1.5)
        assert not await shell.is_alive()
        # The room's own address, not the sub-agent's, which takes nothing either.
        assert f"zof-neutral attach {room.conv.id}" in launcher.screen()
        await room.leave()
        assert await room.lands(attach(own), "sub-again")
    finally:
        await registry.cleanup_conversation(child)


async def test_the_last_agent_leaving_while_the_runner_is_away_reopens_later(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.runner import room_typing

    await room.join()
    monkeypatch.setattr(room_typing, "_CHECK_AFTER_S", 0.0)
    await room.typing.server_is_back()
    assert not await room.lands(room.attach(), "closed", within=1.0)
    room.link.up = False
    await room.leave()
    assert not room.has_agents()
    room.link.up = True
    await room.typing.server_is_back()
    await _can_be_used(room)


async def test_the_runner_asks_by_itself_after_a_join_that_never_finished(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server stopped between closing typing and saving the agent."""
    from zof_neutral.runner import room_typing

    monkeypatch.setattr(room_typing, "_CHECK_AFTER_S", 0.3)
    await room.service._runner_call(room.conv.id, "close_typing", {})
    for _ in range(50):
        if not room.resources.terminal_registry.typing_closed(room.conv.id):  # type: ignore[union-attr]
            break
        await asyncio.sleep(0.1)
    await _can_be_used(room)


async def test_the_runner_stops_its_agent_while_people_keep_pasting(room: _Room) -> None:
    """Its key gets in; a paste sent before, during or after it doesn't."""
    await room.join()
    own = room.instance()
    # The terminal's program shows each key it is given.
    await own._tmux_output("respawn-pane", "-k", "-t", own.tmux_target, "cat -vu >> keys")
    await asyncio.sleep(0.5)
    for _ in range(5):
        people = [room.attach() for _ in range(2)]
        for _ in range(6):
            for person in people:
                person.paste("pasted")
            await room.typing.press(room.conv.id, ("Escape", "Enter"))
        for person in people:
            person.leave_now()
    for _ in range(30):
        keys = (room.folder / "keys").read_text() if (room.folder / "keys").exists() else ""
        if keys.count("^[") >= 30:
            break
        await asyncio.sleep(0.1)
    assert keys.count("^[") == 30
    assert "pasted" not in keys
    assert await own._tmux_output("list-panes", "-a", "-F", "#{pane_input_off}") == "1\n"


async def test_a_stop_key_is_pressed_only_where_typing_is_closed(room: _Room) -> None:
    """Elsewhere the agent's own stop already pressed it."""
    person = room.attach()
    await room.typing.press(room.conv.id, ("x", "y"))
    assert await room.lands(person, "plain")
    assert "xyecho" not in room.typed() and await _settings(room) == room.settings


@pytest.mark.parametrize("agent", sorted(STOP_KEYS))
def test_the_stop_keys_are_the_ones_each_agent_uses(
    agent: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    bridge = importlib.import_module(f"zof_neutral.harnesses.{agent}_native.bridge")
    pressed: list[str] = []
    address = {"socket_path": "/tmp/s/tmux.sock", "tmux_target": "main"}
    monkeypatch.setattr(bridge, "_wait_for_tmux_info", lambda *_a, **_k: address)
    monkeypatch.setattr(
        bridge, "_run_tmux", lambda _socket, _command, _t, _target, *keys: pressed.extend(keys)
    )
    monkeypatch.setattr(bridge.time, "sleep", lambda _seconds: None)
    # Cursor also tidies its message box, which its next message does anyway.
    monkeypatch.setattr(bridge, "_clear_composer", lambda *_a, **_k: None, raising=False)
    bridge.inject_interrupt(tmp_path, timeout_s=0.1)
    assert tuple(pressed) == STOP_KEYS[agent]


@pytest.mark.parametrize("slow", [0.0, 0.3])
async def test_a_reconnect_during_the_join_never_reopens_typing(
    room: _Room, monkeypatch: pytest.MonkeyPatch, slow: float
) -> None:
    """The room has no agent yet when the runner could ask, however long the save takes."""
    registry = room.resources.terminal_registry
    assert registry is not None
    save = room.service._save_agent

    def slow_save(session: str, agent: Any) -> Any:
        time.sleep(slow)
        return save(session, agent)

    monkeypatch.setattr(room.service, "_save_agent", slow_save)

    async def reconnect() -> None:
        while not room.has_agents():
            if registry.typing_closed(room.conv.id):
                await room.typing.server_is_back()
            await asyncio.sleep(0.001)

    reconnecting = asyncio.create_task(reconnect())
    await room.join()
    await reconnecting
    assert registry.typing_closed(room.conv.id)
    await _nobody_can_type(room, [room.attach()])


async def test_a_save_slower_than_the_runners_check_closes_typing_again(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.server import neutral_rooms

    registry = room.resources.terminal_registry
    assert registry is not None
    save = room.service._save_agent

    def very_slow_save(session: str, agent: Any) -> Any:
        # The runner asked before this landed, and reopened.
        monkeypatch.setattr(neutral_rooms, "_CLOSE_TO_SAVE_S", 0.0)
        registry.set_typing_closed(session, False)
        return save(session, agent)

    monkeypatch.setattr(room.service, "_save_agent", very_slow_save)
    await room.join()
    assert room.has_agents() and registry.typing_closed(room.conv.id)


async def test_a_slow_save_that_cannot_be_confirmed_takes_the_agent_back(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.server import neutral_rooms
    from zof_neutral.server.neutral_room_folder import RetryLater

    save = room.service._save_agent

    def very_slow_save(session: str, agent: Any) -> Any:
        monkeypatch.setattr(neutral_rooms, "_CLOSE_TO_SAVE_S", 0.0)
        room.link.up = False
        return save(session, agent)

    monkeypatch.setattr(room.service, "_save_agent", very_slow_save)
    with pytest.raises(RetryLater):
        await room.join()
    assert not room.has_agents()


async def test_a_tab_still_attaching_when_the_room_closed_cannot_type(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It passed the first check before the join, and attached after everyone was disconnected."""
    from zof_neutral.terminals import control_bridge

    attaching, finish = asyncio.Event(), asyncio.Event()
    capture = control_bridge._run_tmux_capture

    async def held(*args: Any, **kwargs: Any) -> Any:
        screen = await capture(*args, **kwargs)
        attaching.set()
        await finish.wait()
        return screen

    monkeypatch.setattr(control_bridge, "_run_tmux_capture", held)
    async with websockets.connect(f"{room.url}/{OWN}/attach") as tab:
        await attaching.wait()
        await room.join()
        finish.set()
        with pytest.raises(websockets.ConnectionClosed) as closed:
            while True:
                await tab.send(b"echo tab-keys >> typed\r")
                await room.typing.press(room.conv.id, ("Escape",))
                await asyncio.wait_for(tab.recv(), timeout=10)
    assert closed.value.rcvd is not None and closed.value.rcvd.code == 4405
    assert "tab-keys" not in room.typed()


async def test_a_reopen_that_fails_is_tried_again(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.runner import room_typing

    await room.join()
    monkeypatch.setattr(room_typing, "_CHECK_AFTER_S", 0.1)
    reopen, failures = room_typing.reopen_terminal_typing, [False]

    async def flaky(instance: TerminalInstance) -> bool:
        return failures.pop() if failures else await reopen(instance)

    monkeypatch.setattr(room_typing, "reopen_terminal_typing", flaky)
    await room.leave()
    for _ in range(80):
        if not room.resources.terminal_registry.typing_closed(room.conv.id):  # type: ignore[union-attr]
            break
        await asyncio.sleep(0.1)
    await _can_be_used(room)


async def test_switching_rooms_off_opens_typing_again(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The room is an ordinary chat then; a restarted server is what the runner reconnects to."""
    from zof_neutral.runner import room_typing

    await room.join()
    monkeypatch.setattr(room_typing, "_CHECK_AFTER_S", 0.0)
    room.link.rooms = False
    await room.typing.server_is_back()
    assert room.has_agents()
    await _can_be_used(room)

    # Switched on again, with people attached since: the runner never stopped.
    room.link.rooms = True
    launcher, in_shell = room.attach(), room.attach(name="bash", key="s9")
    assert await room.lands(launcher, "while-off")
    await room.typing.server_is_back()
    assert not await room.lands(in_shell, "after-on", within=1.5)
    await _nobody_can_type(room, [launcher, room.attach()])


async def test_a_reconnect_leaves_an_ordinary_chat_as_it_is(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also when the server can't say, or is too old to: only a yes closes an open chat."""
    from zof_neutral.runner import room_typing

    monkeypatch.setattr(room_typing, "_CHECK_AFTER_S", 0.0)
    person = room.attach()
    for state in ("up", "older", "down"):
        room.link.up, room.link.older = state != "down", state == "older"
        await room.typing.server_is_back()
        assert await room.lands(person, f"server-{state}")
        # Nobody asks again about a chat the server has answered for.
        assert bool(room.typing._checks) is (state == "down")
    assert await _settings(room) == room.settings


def test_the_runner_waits_out_the_slowest_join() -> None:
    from zof_neutral.runner import room_typing
    from zof_neutral.server import neutral_rooms

    assert room_typing._CHECK_AFTER_S > 2 * neutral_rooms._CLOSE_TO_SAVE_S


async def test_a_hand_off_already_ends_every_terminal_of_its_source(room: _Room) -> None:
    """It closes them outright, so an attached launcher or tab has nothing left to type into."""
    launcher, in_shell = room.attach(), room.attach(name="bash", key="s1")
    assert await room.lands(launcher, "before-launcher")
    assert await room.lands(in_shell, "before-shell")
    own, shell = room.instance(), room.instance("bash", "s1")
    source = RoomAgent("claude", "claude-native", "leila", room.conv.id)
    async with websockets.connect(f"{room.url}/{OWN}/attach") as tab:
        await tab.recv()
        assert await _close_terminals(room.service, source)
        with contextlib.suppress(websockets.ConnectionClosed):
            for _ in range(5):
                await tab.send(b"echo after >> typed\r")
                await asyncio.sleep(0.1)
    assert not await room.lands(launcher, "after", within=1.0)
    assert not await room.lands(in_shell, "after", within=1.0)
    assert not (await own.is_alive() or await shell.is_alive())
    async with websockets.connect(f"{room.url}/{OWN}/attach") as again:
        with pytest.raises(websockets.ConnectionClosed) as closed:
            await again.recv()
    assert closed.value.rcvd is not None and closed.value.rcvd.code == 4404


async def test_a_join_clears_the_prompt_hooks_allow_cache(
    room: _Room, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The next prompt asks the server, whatever it answered before the join."""
    from zof_neutral.harnesses.claude_native import bridge
    from zof_neutral.native import policy_allow_cache

    hooks = tmp_path / "hooks"
    hooks.mkdir()
    monkeypatch.setattr(bridge, "bridge_dir_for_bridge_id", lambda _bridge: hooks)
    before = policy_allow_cache.generation(hooks)
    allowed = {"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 300.0}
    policy_allow_cache.record(hooks, before, allowed, time.time())
    reached = tmp_path / "asked"
    guard = policy_allow_cache.guarded_hook_command(hooks, f"cat > {reached}")

    def asks_the_server() -> bool:
        reached.unlink(missing_ok=True)
        prompt = json.dumps({"hook_event_name": "UserPromptSubmit", "prompt": "hi"})
        subprocess.run(["/bin/sh", "-c", guard], input=prompt, text=True, check=True)
        return reached.exists()

    assert not asks_the_server()
    await room.join()
    assert asks_the_server()
    # An answer asked for before the join can't open it again.
    policy_allow_cache.record(hooks, before, allowed, time.time())
    assert asks_the_server()


async def test_no_agent_joins_when_the_prompt_hooks_folder_cannot_be_found(
    room: _Room, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.harnesses.claude_native import bridge
    from zof_neutral.server.neutral_room_folder import RetryLater

    def broken(_bridge: str) -> Path:
        raise RuntimeError("no such bridge")

    monkeypatch.setattr(bridge, "bridge_dir_for_bridge_id", broken)
    with pytest.raises(RetryLater):
        await room.join()
    assert not room.has_agents()
