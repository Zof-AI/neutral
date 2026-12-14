"""An agent starts each turn from the room branch once work has landed there."""

import asyncio
from types import SimpleNamespace

import pytest

from zof_neutral.entities.conversation import MessageData, NewConversationItem, ResourceEventData
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.neutral_room_land import LANDED_EVENT, LANDED_RESOURCE, RoomLand
from zof_neutral.server.neutral_rooms import (
    LANDED_LABEL,
    MEMBER_KEY_LABEL,
    MEMBER_ROOM_LABEL,
    REBASED_LABEL,
    RoomAgent,
    RoomService,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.zof import DIRECT_RESPONSE_PREFIX

COLLABORATION = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
LANDED = "a" * 40
REBASED = {"rebased": True, "conflicts": [], "head": "b" * 40, "snapshot": "b" * 40}


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}")


class _Startup:
    def __init__(self):
        self.sent: list[str] = []

    async def enqueue(self, session, event, **kwargs):
        self.sent.append(session)
        return SimpleNamespace(id="sent")

    async def deliver_pending(self, app, session):
        return True


class _Room(RoomService):
    def __init__(self, store, answers, features=COLLABORATION):
        super().__init__(store, None, features=features)
        self.answers = answers
        self.calls: list[tuple[str, str, dict]] = []

    async def _runner_call(self, session, step, payload):
        self.calls.append((session, step, payload))
        if step == "rebase_onto":
            return self.answers(payload)
        if step == "snapshot":
            return {"commit": "c" * 40, "head": "c" * 40}
        return {}

    async def _wait_turn(self, session, cursor, sent=None):
        return []

    def steps(self):
        return [step for _, step, _ in self.calls]


def _room(store, monkeypatch):
    startup = _Startup()
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: startup)
    room = store.create_conversation(title="Checkout").id
    member = store.create_conversation(title="Claude Code in Checkout").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    return room, RoomAgent("claude", "claude-native", "theo", member), startup


def _land(store, room, commit=LANDED, branch="main", *, label=True):
    """A Land as recorded: the room label, then the event; ``label=False`` is an older Land."""
    if label:
        store.set_labels(room, {LANDED_LABEL: f"{branch}@{commit}"})
    item = NewConversationItem(
        response_id=DIRECT_RESPONSE_PREFIX + "0" * 32,
        type="resource_event",
        data=ResourceEventData(
            event_type=LANDED_EVENT,
            resource_type=LANDED_RESOURCE,
            resource_id=room,
            resource={"commit": commit, "branch": branch, "by": "leila", "agents": ["claude"]},
        ),
    )
    store.append(room, [item])


def _texts(store, room):
    return [
        item.data.content[0]["text"]
        for item in store.list_items(room, order="asc", type="message").data
        if isinstance(item.data, MessageData)
    ]


def _turn(service, room, agent):
    return asyncio.run(service.agent_turn(None, room, agent, "@Claude Code, go", "leila"))


def test_turn_rebases_after_land(store, monkeypatch):
    room, claude, startup = _room(store, monkeypatch)
    _land(store, room)
    service = _Room(store, lambda payload: REBASED)

    assert _turn(service, room, claude) is None
    (call,) = [c for c in service.calls if c[1] == "rebase_onto"]
    assert call == (
        claude.session_id,
        "rebase_onto",
        {"onto": LANDED, "ref": f"refs/neutral/{room}/claude"},
    )
    assert service.steps()[0] == "rebase_onto"
    assert startup.sent == [claude.session_id]
    assert store.get_labels(claude.session_id, (REBASED_LABEL,)) == {REBASED_LABEL: LANDED}
    # The next turn on the same landed commit doesn't rebase again.
    assert _turn(service, room, claude) is None
    assert service.steps().count("rebase_onto") == 1
    # A later Land moves the agent again.
    _land(store, room, commit="d" * 40)
    assert _turn(service, room, claude) is None
    assert service.steps().count("rebase_onto") == 2


def test_rebase_conflict_stops_agent_with_notice(store, monkeypatch):
    room, claude, startup = _room(store, monkeypatch)
    _land(store, room)
    service = _Room(
        store,
        lambda payload: {"rebased": False, "conflicts": ["pay.py", "cart.py"], "head": "b" * 40},
    )

    assert _turn(service, room, claude) == "Claude Code couldn't start from the landed work"
    assert startup.sent == []
    (notice,) = _texts(store, room)
    assert "pay.py, cart.py" in notice and "main" in notice
    assert notice.startswith("Claude Code stopped:")
    assert store.get_labels(claude.session_id, (REBASED_LABEL,)) == {}


@pytest.mark.parametrize("already", [False, True])
def test_no_rebase_when_room_branch_unchanged(store, monkeypatch, already):
    room, claude, startup = _room(store, monkeypatch)
    if already:
        _land(store, room)
        store.set_labels(claude.session_id, {REBASED_LABEL: LANDED})
    service = _Room(store, lambda payload: pytest.fail("rebased without a new Land"))

    assert _turn(service, room, claude) is None
    assert "rebase_onto" not in service.steps()
    assert startup.sent == [claude.session_id]


@pytest.mark.parametrize(
    ("answer", "says"),
    [
        # An older runner answers 404 for a step it doesn't know.
        (
            {
                "error": "The agent's computer couldn't do this.",
                "missing_step": True,
                "status": 404,
            },
            "Claude Code didn't start: its computer needs an update to pick up the landed work.",
        ),
        (
            {"error": "The agent has uncommitted changes.", "refused": True},
            "Claude Code didn't pick up the landed work: The agent has uncommitted changes.",
        ),
        ({"rebased": "yes"}, "Claude Code couldn't pick up the landed work."),
    ],
)
def test_a_rebase_that_did_not_happen_never_runs_the_turn(store, monkeypatch, answer, says):
    room, claude, startup = _room(store, monkeypatch)
    _land(store, room)
    service = _Room(store, lambda payload: answer)

    assert _turn(service, room, claude) == "Claude Code couldn't start from the landed work"
    assert startup.sent == []
    assert _texts(store, room)[0].startswith(says)
    assert store.get_labels(claude.session_id, (REBASED_LABEL,)) == {}


def test_offline_agent_is_not_run_on_a_stale_base(store, monkeypatch):
    room, claude, startup = _room(store, monkeypatch)
    _land(store, room)
    service = _Room(store, lambda payload: None)

    assert _turn(service, room, claude) == "Claude Code couldn't start from the landed work"
    assert startup.sent == []
    (notice,) = _texts(store, room)
    assert "isn't connected" in notice


def test_a_stopped_agent_is_woken_then_rebased(store, monkeypatch):
    room, claude, startup = _room(store, monkeypatch)
    _land(store, room)
    up = []
    service = _Room(store, lambda payload: REBASED if up else None)

    async def wake(app, session):
        up.append(session)
        return True

    monkeypatch.setattr(service, "_wake", wake)
    assert _turn(service, room, claude) is None
    assert up == [claude.session_id]
    assert service.steps().count("rebase_onto") == 2
    assert startup.sent == [claude.session_id]


def test_an_unreadable_land_record_never_runs_the_turn(store, monkeypatch):
    room, claude, startup = _room(store, monkeypatch)
    _land(store, room, commit="not a commit")
    service = _Room(store, lambda payload: pytest.fail("rebased onto an unreadable Land"))

    assert _turn(service, room, claude) == "Claude Code couldn't start from the landed work"
    assert startup.sent == []


def test_flag_off_and_the_rooms_own_agent_never_rebase(store, monkeypatch):
    room, claude, startup = _room(store, monkeypatch)
    _land(store, room)
    off = _Room(
        store, lambda payload: pytest.fail("rebased with collaboration off"), FeatureFlags()
    )
    assert _turn(off, room, claude) is None
    # The room's own agent works in the room folder, which Land itself moved.
    codex = RoomAgent("codex", "codex-native", "leila", room, default=True)
    on = _Room(store, lambda payload: pytest.fail("rebased the room folder"))
    assert _turn(on, room, codex) is None
    assert startup.sent == [claude.session_id, room]


def _no_scan(service, monkeypatch):
    def scan(room):
        raise AssertionError("scanned the room's events")

    monkeypatch.setattr(service, "_last_landed_event", scan)


def test_the_last_land_is_read_from_one_room_label(store, monkeypatch):
    room, claude, _ = _room(store, monkeypatch)
    _land(store, room)
    service = _Room(store, lambda payload: REBASED)
    _no_scan(service, monkeypatch)

    assert _turn(service, room, claude) is None
    assert service.steps().count("rebase_onto") == 1


def test_a_room_scanned_once_without_a_land_is_not_scanned_again(store, monkeypatch):
    room, claude, startup = _room(store, monkeypatch)
    service = _Room(store, lambda payload: pytest.fail("rebased without a Land"))
    assert _turn(service, room, claude) is None
    _no_scan(service, monkeypatch)
    assert _turn(service, room, claude) is None
    assert startup.sent == [claude.session_id] * 2


def test_a_land_from_before_the_label_still_moves_the_agent(store, monkeypatch):
    room, claude, _ = _room(store, monkeypatch)
    _land(store, room, label=False)
    service = _Room(store, lambda payload: REBASED)

    assert _turn(service, room, claude) is None
    (call,) = [c for c in service.calls if c[1] == "rebase_onto"]
    assert call[2]["onto"] == LANDED


def test_landing_records_the_room_label(store):
    room = store.create_conversation(title="Checkout").id
    land = RoomLand(_Room(store, lambda payload: REBASED))
    status = SimpleNamespace(commit=LANDED, names=["Claude Code"])

    asyncio.run(land._record_landing(room, status, "leila", "main"))

    assert store.get_labels(room, (LANDED_LABEL,)) == {LANDED_LABEL: f"main@{LANDED}"}


def test_a_land_label_too_long_is_refused_and_the_event_still_counts(store, monkeypatch):
    room, claude, _ = _room(store, monkeypatch)
    service = _Room(store, lambda payload: REBASED)
    # Scanned before the Land: no Land then.
    assert _turn(service, room, claude) is None
    branch = "b" * 200
    status = SimpleNamespace(commit="e" * 64, names=["Claude Code"])

    asyncio.run(RoomLand(service)._record_landing(room, status, "leila", branch))

    assert store.get_labels(room, (LANDED_LABEL,)) == {}
    assert _turn(service, room, claude) is None
    (call,) = [c for c in service.calls if c[1] == "rebase_onto"]
    assert call[2]["onto"] == "e" * 64


def test_no_catch_up_under_an_agent_still_working(store, monkeypatch):
    room, claude, startup = _room(store, monkeypatch)
    _land(store, room)
    service = _Room(store, lambda payload: pytest.fail("rebased under a busy agent"))
    service._working[(room, claude.key)] = 1

    assert _turn(service, room, claude) == "Claude Code couldn't start from the landed work"
    assert startup.sent == []
    (notice,) = _texts(store, room)
    assert notice.startswith("Claude Code didn't start: it's still working on an earlier turn")
