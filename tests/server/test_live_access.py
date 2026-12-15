"""Open live connections stop when their person's access ends, over real sockets."""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from starlette.requests import HTTPConnection
from starlette.responses import StreamingResponse
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect as ws_connect

from tests._helpers.polling import poll_until
from tests.server.helpers import room_state
from tests.server.test_account_revocation import (  # noqa: F401
    create_session,
    setup_app,
)
from tests.server.test_accounts import _login
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runtime import _globals, session_stream, set_runner_ws_factory
from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ, RESERVED_USER_PUBLIC
from zof_neutral.server.live_access import LiveAccessMiddleware, access_changed, keep_checking
from zof_neutral.server.room_direct_writes import ROOM_TERMINAL_CLOSED
from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_NO_ACCESS = "You no longer have access to this chat."


@pytest.fixture
def live(setup_app) -> Iterator[Any]:  # noqa: F811
    """A shared chat on a real server: ``admin`` owns it and ``alice`` is the guest."""
    admin, alice, stores, _ = setup_app
    server = uvicorn.Server(
        uvicorn.Config(admin.app, host="127.0.0.1", port=0, lifespan="off", log_level="warning")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    poll_until(lambda: server.started, timeout_s=15, interval_s=0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    created = create_session(admin)
    assert created.status_code == 201, created.text
    chat = _Live(port, admin, alice, stores, created.json()["session_id"])
    chat.share(LEVEL_READ)
    try:
        yield chat
    finally:
        for stream in chat.streams:
            stream.close()
        server.should_exit = True
        thread.join(timeout=15)


class _Live:
    def __init__(self, port: int, owner: TestClient, guest: TestClient, stores: Any, chat: str):
        self.port, self.owner, self.guest, self.stores, self.chat = (
            port,
            owner,
            guest,
            stores,
            chat,
        )
        self.streams: list[_Stream] = []

    def share(self, level: int, user: str = "alice") -> None:
        response = self.owner.put(
            f"/v1/sessions/{self.chat}/permissions", json={"user_id": user, "level": level}
        )
        assert response.status_code == 200, response.text

    def unshare(self, user: str = "alice") -> None:
        response = self.owner.delete(f"/v1/sessions/{self.chat}/permissions/{user}")
        assert response.status_code == 204, response.text

    def stream(self, client: TestClient) -> _Stream:
        stream = _Stream(self.port, client, self.chat)
        self.streams.append(stream)
        return stream

    def say(self, text: str) -> None:
        session_stream.publish(self.chat, {"type": "response.output_text.delta", "delta": text})

    @contextlib.contextmanager
    def socket(self, client: TestClient, path: str) -> Iterator[Any]:
        cookie = "; ".join(f"{key}={value}" for key, value in client.cookies.items())
        with ws_connect(
            f"ws://127.0.0.1:{self.port}{path}", additional_headers={"Cookie": cookie}
        ) as socket:
            yield socket


class _Stream:
    """One person's open chat stream, read on its own thread."""

    def __init__(self, port: int, client: TestClient, chat: str) -> None:
        self.text = ""
        self.ended_at: float | None = None
        self._http = httpx.Client(cookies=dict(client.cookies), timeout=30)
        self._url = f"http://127.0.0.1:{port}/v1/sessions/{chat}/stream"
        self._thread = threading.Thread(target=self._read, daemon=True)
        self._thread.start()
        poll_until(lambda: "session.heartbeat" in self.text, timeout_s=15, interval_s=0.02)

    def _read(self) -> None:
        request = self._http.stream("GET", self._url)
        with contextlib.suppress(httpx.HTTPError, RuntimeError), request as response:
            for chunk in response.iter_text():
                self.text += chunk
        self.ended_at = time.monotonic()

    def got(self, text: str) -> None:
        poll_until(lambda: text in self.text, timeout_s=5, interval_s=0.02)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._http.close()


def _remove(live: _Live) -> None:
    live.unshare()


def _delete_account(live: _Live) -> None:
    assert live.owner.delete("/auth/users/alice").status_code == 204


def _reset_password(live: _Live) -> None:
    assert live.owner.post("/auth/users/alice/reset").status_code == 200


def _change_own_password_elsewhere(live: _Live) -> None:
    other_browser = _login(TestClient(live.guest.app), "alice", "alice-pw-1234")
    changed = other_browser.post(
        "/auth/users/me/password",
        json={"old_password": "alice-pw-1234", "new_password": "alice-new-pw-1234"},
    )
    assert changed.status_code == 204, changed.text


_SIGN_OUTS = [_delete_account, _reset_password, _change_own_password_elsewhere]


@pytest.mark.parametrize("end_access", [_remove, *_SIGN_OUTS])
def test_open_chat_stream_stops_when_access_ends(live: _Live, end_access: Any) -> None:
    guest, owner = live.stream(live.guest), live.stream(live.owner)
    live.say("before")
    guest.got("before")
    end_access(live)
    ended = time.monotonic()
    live.say("after removal")
    owner.got("after removal")
    poll_until(lambda: guest.ended_at is not None, timeout_s=5, interval_s=0.02)
    assert guest.ended_at is not None and guest.ended_at - ended < 1.5
    assert "after removal" not in guest.text
    # Not a finished chat: the page reconnects and is told why it can't.
    assert "[DONE]" not in guest.text
    assert owner.ended_at is None


def test_idle_chat_stream_closes_without_waiting_for_a_message(live: _Live) -> None:
    guest = live.stream(live.guest)
    live.unshare()
    poll_until(lambda: guest.ended_at is not None, timeout_s=3, interval_s=0.02)


def test_open_chat_stream_stops_when_link_sharing_is_turned_off(live: _Live) -> None:
    live.share(LEVEL_READ, RESERVED_USER_PUBLIC)
    live.unshare()
    guest = live.stream(live.guest)
    live.say("by link")
    guest.got("by link")
    live.unshare(RESERVED_USER_PUBLIC)
    live.say("after link off")
    poll_until(lambda: guest.ended_at is not None, timeout_s=3, interval_s=0.02)
    assert "after link off" not in guest.text


def test_change_made_by_another_server_stops_the_stream(
    live: _Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    from zof_neutral.stores.permission_store import sqlalchemy_store

    guest = live.stream(live.guest)
    live.say("before")
    guest.got("before")
    # Another server's write reaches this one only through the database.
    monkeypatch.setattr(sqlalchemy_store, "access_changed", lambda **_names: None, raising=False)
    other = SqlAlchemyPermissionStore(live.stores["permission_store"].storage_location)
    assert other.revoke("alice", live.chat)
    time.sleep(1.1)
    live.say("after removal")
    poll_until(lambda: guest.ended_at is not None, timeout_s=3, interval_s=0.02)
    assert "after removal" not in guest.text
    # Opening it again is refused too.
    refused = httpx.get(guest._url, cookies=dict(live.guest.cookies), timeout=10)
    assert refused.status_code == 404
    assert refused.json()["error"]["code"] == "not_found"


def test_unreadable_access_stops_the_stream(live: _Live, monkeypatch: pytest.MonkeyPatch) -> None:
    guest = live.stream(live.guest)
    live.say("before")
    guest.got("before")

    def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("database is down")

    monkeypatch.setattr(live.stores["permission_store"], "check_access", unreadable)
    time.sleep(1.1)
    live.say("after failure")
    poll_until(lambda: guest.ended_at is not None, timeout_s=3, interval_s=0.02)
    assert "after failure" not in guest.text


def test_lowered_to_view_keeps_reading(live: _Live) -> None:
    live.share(LEVEL_EDIT)
    guest = live.stream(live.guest)
    live.share(LEVEL_READ)
    live.say("still here")
    guest.got("still here")
    assert guest.ended_at is None


def test_streaming_text_does_not_check_access_per_token(
    live: _Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = live.stores["permission_store"]
    original, checks = store.check_access, []

    def counted(*args: Any, **kwargs: Any) -> bool:
        checks.append(args)
        return original(*args, **kwargs)

    guest = live.stream(live.guest)
    monkeypatch.setattr(store, "check_access", counted)
    started = time.monotonic()
    for index in range(500):
        live.say(f"token-{index};")
    guest.got("token-499;")
    assert len(checks) <= 2 + (time.monotonic() - started)


class _RunnerTerminal:
    """A runner terminal that records input and prints whatever a test feeds it."""

    def __init__(self) -> None:
        self.received: list[bytes | str] = []
        self.output: list[bytes] = []

    def __call__(self, _path: str) -> _RunnerTerminal:
        return self

    async def __aenter__(self) -> _RunnerTerminal:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def send(self, data: bytes | str) -> None:
        self.received.append(data)

    async def recv(self) -> bytes:
        while not self.output:
            await asyncio.sleep(0.01)
        return self.output.pop(0)


@pytest.fixture
def terminal() -> Iterator[_RunnerTerminal]:
    prior = _globals._runner_ws_factory
    runner = _RunnerTerminal()
    set_runner_ws_factory(runner)
    yield runner
    set_runner_ws_factory(prior)


def _closed(socket: Any) -> tuple[int, str, list[Any]]:
    """Read until the server closes; return the code, the reason and what still arrived."""
    seen: list[Any] = []
    try:
        while True:
            seen.append(socket.recv(timeout=5))
    except ConnectionClosed as closed:
        assert closed.rcvd is not None
        return closed.rcvd.code, closed.rcvd.reason, seen


def test_open_terminal_stops_when_access_ends(live: _Live, terminal: _RunnerTerminal) -> None:
    path = f"/v1/sessions/{live.chat}/resources/terminals/terminal_bash_s1/attach?read_only=true"
    with live.socket(live.guest, path) as socket:
        terminal.output.append(b"before")
        assert socket.recv(timeout=5) == b"before"
        live.unshare()
        terminal.output.append(b"secret")
        assert _closed(socket) == (1008, _NO_ACCESS, [])


def test_open_terminal_stops_typing_when_control_is_lost(
    live: _Live, terminal: _RunnerTerminal
) -> None:
    permissions = live.stores["permission_store"]
    permissions.grant("alice", live.chat, LEVEL_OWNER)
    path = f"/v1/sessions/{live.chat}/resources/terminals/terminal_bash_s1/attach"
    with live.socket(live.guest, path) as socket:
        socket.send(b"ls\n")
        poll_until(lambda: terminal.received == [b"ls\n"], timeout_s=5, interval_s=0.02)
        permissions.grant("alice", live.chat, LEVEL_READ)
        with contextlib.suppress(ConnectionClosed):
            socket.send(b"rm\n")
        code, _reason, _seen = _closed(socket)
        assert code == 1008
        assert terminal.received == [b"ls\n"]


@pytest.mark.parametrize("end_access", _SIGN_OUTS)
def test_open_terminal_stops_when_signed_out_everywhere(
    live: _Live, terminal: _RunnerTerminal, end_access: Any
) -> None:
    path = f"/v1/sessions/{live.chat}/resources/terminals/terminal_bash_s1/attach?read_only=true"
    with live.socket(live.guest, path) as socket:
        terminal.output.append(b"before")
        assert socket.recv(timeout=5) == b"before"
        end_access(live)
        terminal.output.append(b"secret")
        code, _reason, seen = _closed(socket)
        assert (code, seen) == (1013, [])


def test_a_closed_rooms_terminal_follows_both_rules(
    live: _Live, terminal: _RunnerTerminal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Typing ends when the room closes, and watching still ends when the person's access does."""
    from zof_neutral.server.routes import terminal_attach

    monkeypatch.setattr(terminal_attach, "_ROOM_RECHECK_SECONDS", 0.0)
    path = f"/v1/sessions/{live.chat}/resources/terminals/terminal_bash_s1/attach"
    app_state = live.owner.app.state  # type: ignore[attr-defined]
    before = app_state.feature_flags
    labels = room_state(app_state, "closed")
    try:
        with live.socket(live.owner, path) as typing:
            typing.send(b"ls\n")
            poll_until(lambda: terminal.received == [b"ls\n"], timeout_s=5, interval_s=0.02)
            live.stores["conversation_store"].set_labels(live.chat, labels)
            typing.send(b"more\n")
            assert _closed(typing) == (4405, ROOM_TERMINAL_CLOSED, [])
        assert terminal.received == [b"ls\n"]

        with live.socket(live.guest, f"{path}?read_only=true") as watching:
            terminal.output.append(b"before")
            assert watching.recv(timeout=10) == b"before"
            live.unshare()
            terminal.output.append(b"secret")
            assert _closed(watching) == (1008, _NO_ACCESS, [])
    finally:
        app_state.feature_flags = before


@pytest.mark.parametrize("end_access", _SIGN_OUTS)
def test_session_list_updates_stop_when_signed_out_everywhere(
    live: _Live, end_access: Any
) -> None:
    with live.socket(live.guest, "/v1/sessions/updates") as socket:
        socket.send(json.dumps({"type": "watch", "session_ids": [live.chat]}))
        assert json.loads(socket.recv(timeout=5))["type"] == "snapshot"
        end_access(live)
        code, reason, seen = _closed(socket)
        assert seen == []
        assert (code, reason) == (1013, "You're signed out. Sign in again to continue.")


def test_workspace_files_keep_the_level_they_opened_with(
    live: _Live, monkeypatch: pytest.MonkeyPatch
) -> None:
    """View keeps the chat, its shared files and its sub-agents', but not unshared files."""
    from zof_neutral.server.routes import _auth_helpers

    conversations = live.stores["conversation_store"]

    def file_check(session_id: str) -> Any:
        checks: list[Any] = []
        monkeypatch.setattr(
            _auth_helpers,
            "keep_checking",
            lambda _connection, check, **_names: checks.append(check),
        )
        _auth_helpers.keep_access(
            HTTPConnection({"type": "http", "headers": []}),
            "alice",
            session_id,
            LEVEL_READ,
            live.stores["permission_store"],
            conversations,
            auth_provider=None,
            workspace_files=True,
        )
        return checks[0]

    child = conversations.create_conversation(
        parent_conversation_id=live.chat, kind="sub_agent", title="helper:one"
    )
    check, child_check = file_check(live.chat), file_check(child.id)
    live.share(LEVEL_EDIT)
    check()
    live.share(LEVEL_READ)
    with pytest.raises(ZofNeutralError):
        check()
    conversations.update_conversation(live.chat, share_workspace_files=True)
    check()
    child_check()
    conversations.update_conversation(live.chat, share_workspace_files=False)
    with pytest.raises(ZofNeutralError):
        child_check()
    conversations.update_conversation(live.chat, share_workspace_files=True)
    child_check()
    live.unshare()
    with pytest.raises(ZofNeutralError):
        child_check()


@pytest.mark.asyncio
async def test_cut_download_never_looks_complete() -> None:
    allowed, sent = True, []

    def check() -> None:
        if not allowed:
            raise ZofNeutralError("gone", code=ErrorCode.NOT_FOUND)

    async def body() -> AsyncIterator[bytes]:
        nonlocal allowed
        yield b"first"
        allowed = False
        access_changed(session_id="chat")
        yield b"second"

    async def app(scope: Any, receive: Any, send: Any) -> None:
        keep_checking(HTTPConnection(scope), check, user_id=None, session_id="chat")
        await StreamingResponse(body(), media_type="text/plain")(scope, receive, send)

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}, "headers": []}
    await LiveAccessMiddleware(app)(scope, asyncio.Event().wait, send)
    bodies = [message for message in sent if message["type"] == "http.response.body"]
    assert [(message["body"], message["more_body"]) for message in bodies] == [(b"first", True)]
