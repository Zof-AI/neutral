"""A turn a server restart cuts off still reaches the room, exactly once."""

import asyncio

import pytest

from tests.server.test_neutral_rooms import (
    _room_texts,
    _say,
    _snapshots,
    _Startup,
    _TurnRoom,
)
from zof_neutral.server.neutral_rooms import (
    MEMBER_KEY_LABEL,
    MEMBER_ROOM_LABEL,
    TURN_LABEL_PREFIX,
    RoomAgent,
    encode_member,
    member_label,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}")


def _room(store):
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Codex").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "codex"})
    codex = RoomAgent("codex", "codex-native", "theo", member, added_at=1)
    store.set_labels(room, {member_label("codex"): encode_member(codex)})
    return room, member, codex


class _Inputs(_Startup):
    """Each message gets its own id, as stored inputs do."""

    async def enqueue(self, session, event, **kwargs):
        from types import SimpleNamespace
        from uuid import uuid4

        return SimpleNamespace(id=uuid4().hex)


class _CutOff(_TurnRoom):
    """The server goes down while the agent works: the turn's task is cancelled."""

    async def _wait_turn(self, session, cursor, sent=None):
        raise asyncio.CancelledError


def test_a_turn_cut_off_by_a_restart_is_remembered(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Inputs())
    room, _member, codex = _room(store)
    service = _CutOff(store, _snapshots("a" * 40))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(service.agent_turn(None, room, codex, "@Codex add a test", "leila"))
    labels = store.get_conversation(room).labels
    assert TURN_LABEL_PREFIX + "codex" in labels


def test_a_finished_turn_leaves_nothing_to_recover(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Inputs())
    room, _member, codex = _room(store)
    service = _TurnRoom(store, _snapshots("a" * 40))
    asyncio.run(service.agent_turn(None, room, codex, "@Codex add a test", "leila"))
    assert not any(k.startswith(TURN_LABEL_PREFIX) for k in store.get_conversation(room).labels)


def test_after_a_restart_the_room_gets_the_reply_and_its_card_once(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Inputs())
    room, member, codex = _room(store)
    asyncio.run(
        _TurnRoom(store, _snapshots("a" * 40)).agent_turn(None, room, codex, "hi", "leila")
    )
    # As agent_turn leaves it when the server stops mid-turn.
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_CutOff(store, _snapshots("a" * 40)).agent_turn(None, room, codex, "go", "x"))
    reply = _say(store, member, "assistant", "Added the test.", agent="codex-native-ui")
    before = len(store.list_items(room).data)

    class _Restarted(_TurnRoom):
        posted_changes = 0

        async def _wait_turn(self, session, cursor, sent=None):
            return [reply]

        async def _post_changes(self, room, agent, start=None, *, turn=None):
            self.posted_changes += 1

    service = _Restarted(store, _snapshots("a" * 40))

    async def recover_twice():
        conv = store.get_conversation(room)
        await service.recover_turns(conv)
        await service.recover_turns(conv)
        await asyncio.gather(*service._tasks)
        # A second server process (or a reload after the first finished) changes nothing.
        await _Restarted(store, _snapshots("a" * 40)).recover_turns(conv)

    asyncio.run(recover_twice())
    assert _room_texts(store, room).count("Added the test.") == 1
    assert service.posted_changes == 1
    assert len(store.list_items(room).data) == before + 1
    assert not any(k.startswith(TURN_LABEL_PREFIX) for k in store.get_conversation(room).labels)


def _cut_off_with_reply(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Inputs())
    room, member, codex = _room(store)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_CutOff(store, _snapshots("a" * 40)).agent_turn(None, room, codex, "go", "x"))
    reply = _say(store, member, "assistant", "Added the test.", agent="codex-native-ui")
    return room, codex, reply


def test_two_servers_recovering_at_once_post_the_reply_once(store, monkeypatch):
    room, _codex, reply = _cut_off_with_reply(store, monkeypatch)

    class _Restarted(_TurnRoom):
        async def _wait_turn(self, session, cursor, sent=None):
            return [reply]

    async def both():
        conv = store.get_conversation(room)
        first, second = (_Restarted(store, _snapshots("a" * 40)) for _ in range(2))
        # Neither has removed the record yet when the other looks.
        await first.recover_turns(conv)
        await second.recover_turns(conv)
        await asyncio.gather(*first._tasks, *second._tasks)

    asyncio.run(both())
    assert _room_texts(store, room).count("Added the test.") == 1


def test_recovery_posts_nothing_once_the_adder_lost_access(store, monkeypatch):
    room, _codex, reply = _cut_off_with_reply(store, monkeypatch)

    class _Restarted(_TurnRoom):
        async def _wait_turn(self, session, cursor, sent=None):
            return [reply]

        def _still_allowed(self, actor, room):
            return False

    service = _Restarted(store, _snapshots("a" * 40))

    async def recover():
        await service.recover_turns(store.get_conversation(room))
        await asyncio.gather(*service._tasks)

    asyncio.run(recover())
    assert "Added the test." not in _room_texts(store, room)
    assert not any(k.startswith(TURN_LABEL_PREFIX) for k in store.get_conversation(room).labels)


def test_two_servers_recovering_at_once_share_the_work_once(store, monkeypatch):
    room, _codex, reply = _cut_off_with_reply(store, monkeypatch)
    shared: list = []

    class _Restarted(_TurnRoom):
        async def _wait_turn(self, session, cursor, sent=None):
            return [reply]

        async def _post_changes(self, room, agent, start=None, *, turn=None):
            return {"commit": "b" * 40}

        def after_turn(self, room, agent, snap):
            shared.append(agent.key)

    async def both():
        conv = store.get_conversation(room)
        first, second = (_Restarted(store, _snapshots("a" * 40)) for _ in range(2))
        await first.recover_turns(conv)
        await second.recover_turns(conv)
        await asyncio.gather(*first._tasks, *second._tasks)

    asyncio.run(both())
    assert shared == ["codex"]


def _real_size_snapshots(*commits):
    """A runner whose snapshots carry what a real one does, well past a label's length."""
    plain = _snapshots(*commits, files=[{"path": "api/pay.py", "status": "modified"}])

    def runner(session, step, payload):
        answer = plain(session, step, payload)
        if step == "snapshot":
            answer = {
                **answer,
                "base": "c" * 40,
                "ref": f"refs/neutral/{'d' * 32}/codex",
                "paths": [f"src/module_{n}/handler.py" for n in range(12)],
            }
        return answer

    return runner


def test_a_normal_turn_with_a_real_snapshot_shares_its_work_and_leaves_no_record(
    store, monkeypatch
):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Inputs())
    room, _member, codex = _room(store)
    shared: list = []

    class _Sharing(_TurnRoom):
        def after_turn(self, room, agent, snap):
            shared.append(agent.key)

    service = _Sharing(store, _real_size_snapshots("a" * 40, "b" * 40))
    asyncio.run(service.agent_turn(None, room, codex, "@Codex add a test", "leila"))
    assert shared == ["codex"]
    assert not any(k.startswith(TURN_LABEL_PREFIX) for k in store.get_conversation(room).labels)


def test_a_turn_with_a_real_snapshot_cut_off_by_a_restart_reaches_the_room(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Inputs())
    room, member, codex = _room(store)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            _CutOff(store, _real_size_snapshots("a" * 40)).agent_turn(None, room, codex, "go", "x")
        )
    reply = _say(store, member, "assistant", "Added the docstring.", agent="codex-native-ui")

    class _Restarted(_TurnRoom):
        async def _wait_turn(self, session, cursor, sent=None):
            return [reply]

    service = _Restarted(store, _real_size_snapshots("a" * 40))

    async def recover():
        await service.recover_turns(store.get_conversation(room))
        await asyncio.gather(*service._tasks)

    asyncio.run(recover())
    assert _room_texts(store, room).count("Added the docstring.") == 1


def test_the_store_refuses_a_turn_record_too_long_to_keep_whole(store):
    room, _member, _codex = _room(store)
    with pytest.raises(ValueError):
        store.set_labels(room, {TURN_LABEL_PREFIX + "codex": "x" * 300})
