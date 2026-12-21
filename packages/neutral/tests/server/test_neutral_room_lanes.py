"""What each agent in a room is doing, how many messages wait for it, and Stop."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from zof_neutral.errors import ZofNeutralError
from zof_neutral.server import neutral_room_lanes
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.neutral_room_lanes import stop_agent, stop_all_agents
from zof_neutral.server.neutral_rooms import (
    MEMBER_KEY_LABEL,
    MEMBER_ROOM_LABEL,
    RoomAgent,
    RoomService,
    Turn,
    encode_member,
    member_label,
)
from zof_neutral.server.routes._sessions.helpers import _build_new_item
from zof_neutral.server.schemas import SessionEventInput
from zof_neutral.stores.conversation_store import PENDING_INPUT_RESPONSE_ID
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.stores.entities.conversation import (
    FunctionCallData,
    MessageData,
    NewConversationItem,
)

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))


class _Rooms(RoomService):
    """Theo added Claude Code and Sam added Codex to Leila's room."""

    def __init__(self, store):
        super().__init__(store, None, features=ROOM_ON)
        self.room = store.create_conversation(title="Checkout").id
        self.agents = []
        for number, (key, harness, adder) in enumerate(
            [("claude", "claude-native", "theo"), ("codex", "codex-native", "sam")]
        ):
            session = store.create_conversation(title=key).id
            store.set_labels(session, {MEMBER_ROOM_LABEL: self.room, MEMBER_KEY_LABEL: key})
            agent = RoomAgent(key, harness, adder, session, added_at=number)
            store.set_labels(self.room, {member_label(key): encode_member(agent)})
            self.agents.append(agent)

    def owner(self, room):
        return "leila"

    def conversation(self):
        return self.store.get_conversation(self.room)

    def working(self, *agents):
        for agent in agents:
            self._working[(self.room, agent.key)] = 1
            self.lanes.start(self.room, agent, "/work/copy")

    def shown(self, agent, viewer="leila"):
        return self.describe(self.room, agent, viewer, "leila")


@pytest.fixture
def published(monkeypatch):
    events = []
    monkeypatch.setattr(
        neutral_room_lanes.session_stream, "publish", lambda room, event: events.append(event)
    )
    return events


@pytest.fixture
def rooms(tmp_path, published):
    return _Rooms(SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}"))


@pytest.fixture
def app():
    sent = []

    async def dispatch(context, session, event):
        sent.append((context.user_id, session, event.type))

    # A local server has no startup queue; the app keeps its event handler on its own.
    state = SimpleNamespace(startup_inputs=None, post_session_event=dispatch)
    return SimpleNamespace(state=state, sent=sent)


def _call(name, **arguments):
    return SimpleNamespace(
        data=FunctionCallData(agent="a", name=name, arguments=json.dumps(arguments), call_id="c")
    )


def test_describe_says_what_a_working_agent_is_doing(rooms):
    claude, codex = rooms.agents
    rooms.working(claude)
    rooms._paths[rooms.room] = {"claude": ["web/a.ts", "web/b.ts", "api/x.py"]}
    rooms.lanes.note(claude.session_id, [_call("Edit", file_path="/work/copy/web/pay.ts")])

    shown = rooms.shown(claude)
    assert shown["activity"] == "editing web/pay.ts"
    assert shown["started_at"] > 0
    assert shown["paths"] == ["web/*", "api/x.py"]
    assert (rooms.shown(codex)["activity"], rooms.shown(codex)["started_at"]) == (None, None)
    rooms.lanes.end(claude.session_id)
    assert rooms.shown(claude)["activity"] is None


def test_a_viewer_who_cant_open_files_sees_no_file_names(rooms, published):
    claude, _ = rooms.agents
    rooms.working(claude)
    rooms._paths[rooms.room] = {"claude": ["web/a.ts"]}
    rooms.lanes.note(claude.session_id, [_call("Edit", file_path="/work/copy/web/pay.ts")])
    shown = rooms.describe(rooms.room, claude, "sam", "leila", files=False)
    assert (shown["activity"], shown["paths"]) == ("editing a file", [])
    # The live event reaches everyone in the room, so it never names a file.
    assert "pay.ts" not in str(published)
    assert rooms.shown(claude)["activity"] == "editing web/pay.ts"


@pytest.mark.parametrize(
    ("call", "line"),
    [
        (("Read", {"file_path": "/home/someone/.ssh/config"}), "reading a file"),
        (("Bash", {"command": "curl -H 'token: abc' https://example.com"}), "running a command"),
    ],
)
def test_activity_never_shows_a_command_or_a_folder_outside_the_copy(rooms, published, call, line):
    claude, _ = rooms.agents
    rooms.working(claude)
    rooms.lanes.note(claude.session_id, [_call(call[0], **call[1])])
    assert rooms.shown(claude)["activity"] == line
    assert "someone" not in str(published)
    assert "abc" not in str(published)


def test_activity_event_throttled(rooms, published):
    claude, _ = rooms.agents
    rooms.working(claude)
    for name in ("a.py", "b.py", "c.py"):
        rooms.lanes.note(claude.session_id, [_call("Edit", file_path=f"/work/copy/{name}")])
    assert [event["activity"] for event in published] == ["editing a file"]


def test_waiting_counts_the_messages_behind_a_running_turn(rooms, published):
    first = [Turn("agent", "claude", "go"), Turn("agent", "codex", "then")]
    second = [Turn("agent", "claude", "again"), Turn("zof", "zof", "retest")]
    lanes = rooms.lanes
    lanes.wait(rooms.room, first)
    lanes.wait(rooms.room, second)
    lanes.next(rooms.room, first, first[0])
    assert (lanes.waiting(rooms.room, "claude"), lanes.waiting(rooms.room, "codex")) == (1, 1)
    assert published[-1]["waiting"] == 1
    # A message that ends early leaves nothing waiting behind it.
    lanes.done(rooms.room, first)
    lanes.done(rooms.room, second)
    assert (lanes.waiting(rooms.room, "claude"), lanes.waiting(rooms.room, "codex")) == (0, 0)


def test_stop_only_adder_or_owner(rooms, app):
    claude, codex = rooms.agents
    rooms.working(claude, codex)

    def stop(viewer):
        return asyncio.run(stop_agent(rooms, app, rooms.conversation(), "claude", viewer))

    with pytest.raises(ZofNeutralError) as refused:
        stop("sam")
    assert refused.value.http_status == 403
    assert app.sent == []
    for viewer in ("theo", "leila"):
        stop(viewer)
    # Sent as its adder, whose session it is, and to no other agent.
    assert app.sent == [("theo", claude.session_id, "interrupt")] * 2
    assert [rooms.shown(claude, v)["stoppable"] for v in ("theo", "leila", "sam", None)] == [
        True,
        True,
        False,
        False,
    ]


def test_stop_all_owner_only(rooms, app):
    rooms.working(rooms.agents[0])
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(stop_all_agents(rooms, app, rooms.conversation(), "theo"))
    assert refused.value.http_status == 403
    shown = [
        rooms.members(rooms.conversation(), v)["can_stop_all"] for v in ("leila", "theo", None)
    ]
    assert shown == [True, False, False]
    result = asyncio.run(stop_all_agents(rooms, app, rooms.conversation(), "leila"))
    assert result == (["claude"], {})


def test_stop_all_says_why_an_agent_still_starting_was_not_stopped(rooms, app, monkeypatch):
    # Its turn is set up but its runner is restarting, so nothing runs that a Stop could reach.
    claude, codex = rooms.agents
    rooms.working(codex)
    rooms._working[(rooms.room, claude.key)] = 1

    async def runner(session):
        return None if session == claude.session_id else object()

    monkeypatch.setattr(rooms, "_runner", runner)
    stopped, failed = asyncio.run(stop_all_agents(rooms, app, rooms.conversation(), "leila"))
    assert stopped == ["codex"]
    assert failed == {
        "claude": "Claude Code is still starting, so it couldn't be stopped yet. "
        "Try again in a moment."
    }


def test_stop_that_could_not_be_sent_is_never_a_success(rooms):
    rooms.working(rooms.agents[0])
    app = SimpleNamespace(state=SimpleNamespace())
    with pytest.raises(ZofNeutralError, match="This server can't stop agents"):
        asyncio.run(stop_agent(rooms, app, rooms.conversation(), "claude", "leila"))
    with pytest.raises(ZofNeutralError, match="isn't working"):
        asyncio.run(stop_agent(rooms, app, rooms.conversation(), "codex", "leila"))


def test_stop_says_why_it_failed(rooms, app, monkeypatch):
    claude, _ = rooms.agents
    # Seen running, with no room turn of its own, and no runner to tell.
    rooms.store.set_session_live_status(claude.session_id, "running")

    async def no_runner(_session):
        return None

    monkeypatch.setattr(rooms, "_runner", no_runner)
    with pytest.raises(ZofNeutralError, match="Claude Code's computer isn't connected") as offline:
        asyncio.run(stop_agent(rooms, app, rooms.conversation(), "claude", "leila"))
    assert offline.value.http_status == 503

    async def refused(*_args):
        raise ZofNeutralError("The runner is restarting.")

    rooms.lanes.start(rooms.room, claude, "/work/copy")
    app.state.post_session_event = refused
    with pytest.raises(ZofNeutralError, match="Couldn't stop Claude Code: The runner is"):
        asyncio.run(stop_agent(rooms, app, rooms.conversation(), "claude", "leila"))
    assert rooms.lanes.running(claude.session_id).stopped_by is None


@pytest.mark.parametrize("stopped", [True, False])
def test_a_stopped_turn_whose_message_the_agent_never_echoed_ends(rooms, monkeypatch, stopped):
    # Codex stopped before echoing the message: its input stays held until a receipt timeout.
    _, codex = rooms.agents
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._TURN_POLL_S", 0)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._TURN_TIMEOUT_S", 1.0)
    held = NewConversationItem(
        type="message",
        response_id=PENDING_INPUT_RESPONSE_ID,
        status="incomplete",
        data=MessageData(role="user", content=[{"type": "input_text", "text": "Go"}]),
    )
    [sent] = rooms.store.append(codex.session_id, [held])
    rooms.store.set_session_live_status(codex.session_id, "idle")
    rooms.lanes.start(rooms.room, codex, "/work/copy")
    if stopped:
        rooms.lanes.running(codex.session_id).stopped_by = "leila"

    items = asyncio.run(rooms._wait_turn(codex.session_id, None, sent.id))

    # Without a Stop the input may still run, so the room keeps waiting for it.
    assert (items is not None) is stopped


@pytest.mark.parametrize("reply", [None, "Half done."])
def test_a_stopped_turn_keeps_the_agent_and_skips_the_rest_of_the_message(
    rooms, app, monkeypatch, reply
):
    claude, codex = rooms.agents
    ran = []

    async def enqueue(session, event, **_kwargs):
        ran.append(session)
        return SimpleNamespace(id="sent")

    async def deliver_pending(_app, _session):
        return True

    startup = SimpleNamespace(
        enqueue=enqueue,
        deliver_pending=deliver_pending,
    )
    app.state.startup_inputs = startup
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda _app: startup)

    async def wait(session, cursor, sent=None):
        await stop_agent(rooms, app, rooms.conversation(), "claude", "leila")
        if reply is None:
            return []
        data = {
            "role": "assistant",
            "agent": claude.agent_name,
            "content": [{"type": "output_text", "text": reply}],
        }
        item = _build_new_item(SessionEventInput(type="message", data=data), "r")
        return rooms.store.append(session, [item])

    async def no_runner(*_args):
        return None

    monkeypatch.setattr(rooms, "_wait_turn", wait)
    monkeypatch.setattr(rooms, "_runner_call", no_runner)
    turns = [Turn("agent", "claude", "@Claude Code, go"), Turn("agent", "codex", "@Codex, then")]

    async def run():
        await rooms._run(app, rooms.room, turns, "leila", "m", None, rooms.agents)
        await rooms.shutdown()

    asyncio.run(run())

    assert ran == [claude.session_id]
    said = [
        item.data.content[0]["text"]
        for item in rooms.store.list_items(rooms.room, order="asc", type="message").data
        if isinstance(item.data, MessageData)
    ]
    # What it had already said still reaches the room.
    assert said == [
        *([reply] if reply else []),
        "leila stopped Claude Code. Its work so far is kept.",
        "Codex's turn didn't run because Claude Code was stopped.",
    ]
    assert member_label("claude") in rooms.conversation().labels
    assert rooms.shown(claude)["status"] != "working"
    assert codex.session_id not in ran


class _Turns:
    """Records when each agent's turn starts and ends; a turn runs until the test lets it end."""

    def __init__(self, rooms, monkeypatch):
        self.log = []
        self.gates = {}

        async def agent_turn(_app, _room, agent, text, _actor, _files=None):
            self.log.append(("start", agent.key, text))
            await self.gates.setdefault(text, asyncio.Event()).wait()
            self.log.append(("end", agent.key, text))

        monkeypatch.setattr(rooms, "agent_turn", agent_turn)

    def started(self, text):
        return ("start", text) in [(event, said) for event, _key, said in self.log]

    async def until(self, *texts):
        async def wait():
            while not all(self.started(text) for text in texts):
                await asyncio.sleep(0)

        await asyncio.wait_for(wait(), timeout=2)

    def release(self, text):
        self.gates.setdefault(text, asyncio.Event()).set()


def _send(rooms, app, *turns):
    rooms.run_turns(app, rooms.room, list(turns), "leila", "m", None, rooms.agents, [])


def test_two_agents_turns_run_at_the_same_time(rooms, app, monkeypatch):
    turns = _Turns(rooms, monkeypatch)

    async def run():
        _send(rooms, app, Turn("agent", "claude", "essay"))
        _send(rooms, app, Turn("agent", "codex", "tests"))
        # Each works in its own copy, so Codex never waits behind Claude Code.
        await turns.until("essay", "tests")
        assert rooms.lanes.waiting(rooms.room, "codex") == 0
        turns.release("essay")
        turns.release("tests")
        await asyncio.gather(*rooms._tasks)

    asyncio.run(run())
    assert [event for event, _key, _text in turns.log[:2]] == ["start", "start"]


def test_each_agent_still_takes_its_messages_in_order(rooms, app, monkeypatch):
    turns = _Turns(rooms, monkeypatch)

    async def run():
        # The first message's steps run in order, and build on each other.
        _send(rooms, app, Turn("agent", "claude", "one"), Turn("agent", "codex", "after one"))
        _send(rooms, app, Turn("agent", "claude", "two"))
        _send(rooms, app, Turn("agent", "codex", "later"))
        await turns.until("one")
        for _ in range(20):
            await asyncio.sleep(0)
        assert not turns.started("two") and not turns.started("after one")
        assert not turns.started("later")
        assert (
            rooms.lanes.waiting(rooms.room, "claude"),
            rooms.lanes.waiting(rooms.room, "codex"),
        ) == (1, 2)
        turns.release("one")
        # Claude Code's next message and Codex's step now run side by side.
        await turns.until("two", "after one")
        assert not turns.started("later")
        turns.release("after one")
        await turns.until("later")
        turns.release("two")
        turns.release("later")
        await asyncio.gather(*rooms._tasks)

    asyncio.run(run())
    started = [(key, text) for event, key, text in turns.log if event == "start"]
    assert [text for key, text in started if key == "claude"] == ["one", "two"]
    assert [text for key, text in started if key == "codex"] == ["after one", "later"]
    assert rooms._turn_order == {}


def test_a_check_waits_for_every_agent_before_it(rooms, app, monkeypatch):
    turns = _Turns(rooms, monkeypatch)
    checked = []

    async def combined_check(_app, _room, _agents):
        checked.append([event for event, _key, _text in turns.log])

    monkeypatch.setattr(rooms, "combined_check", combined_check)

    async def run():
        _send(rooms, app, Turn("agent", "claude", "one"))
        _send(rooms, app, Turn("agent", "codex", "two"))
        _send(rooms, app, Turn("zof", "zof", "check"))
        await turns.until("one", "two")
        turns.release("one")
        await asyncio.sleep(0.05)
        assert checked == []
        turns.release("two")
        await asyncio.gather(*rooms._tasks)

    asyncio.run(run())
    assert checked == [["start", "start", "end", "end"]]
