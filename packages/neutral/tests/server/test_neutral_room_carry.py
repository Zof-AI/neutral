"""The room agent's first turn in its own copy takes its edits from the room folder, once."""

import asyncio

import pytest

from zof_neutral.server.neutral_room_carry import CARRY_LABEL, carry_into_lane
from zof_neutral.server.neutral_rooms import MAIN_LABEL, RoomAgent, RoomService
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}")


class _Lane(RoomService):
    """A room whose lane runner gives the queued answers, and whose own agent needs no host."""

    def __init__(self, store, answers):
        super().__init__(store, None)
        self.answers = list(answers)
        self.calls: list[tuple[str, str, dict]] = []
        self.said: list[str] = []
        self.woke: list[str] = []

    def owner(self, room):
        return "owner@example.com"

    async def _create_session(self, *_args, **_kwargs):
        return self.store.create_conversation(title="lane").id

    async def room_folder(self, app, conv):
        return "/work/room"

    async def _runner_call(self, session, step, payload):
        self.calls.append((session, step, payload))
        return self.answers.pop(0) if self.answers else None

    async def _wake(self, app, session):
        self.woke.append(session)
        return False

    async def post_zof(self, room, text):
        self.said.append(text)


def _room(store, **labels):
    return store.create_conversation(title="Room", labels=labels).id


def _lane_agent(session):
    return RoomAgent(
        "claude", "claude-native", "owner@example.com", session, default=True, main_lane=True
    )


def _label(store, room):
    return store.get_labels(room, (CARRY_LABEL,)).get(CARRY_LABEL)


def test_only_the_rooms_first_lane_is_marked_to_take_the_folders_edits(store):
    service = _Lane(store, [])
    wrapper = {"zof_neutral.wrapper": "codex-native-ui"}
    first = store.get_conversation(_room(store, **wrapper))
    replaced = store.get_conversation(_room(store, **wrapper, **{MAIN_LABEL: "old-lane"}))

    lane = asyncio.run(service._create_main_lane(None, first)).session_id

    assert _label(store, first.id) == lane
    asyncio.run(service._create_main_lane(None, replaced))
    assert _label(store, replaced.id) is None


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        ({"carried": True, "cleared": True}, "moved into its own copy"),
        (
            {"carried": True, "cleared": True, "withheld": [".env", "secrets/prod.key"]},
            "look like secrets stayed in the room folder: .env, secrets/prod.key",
        ),
        ({"carried": True, "cleared": False}, "Zof left it as it is"),
        ({"error": "The agent's copy already has changes.", "refused": True}, "still there"),
        ({"error": "x", "missing_step": True, "status": 404}, "needs an update"),
        ({"carried": False}, None),
    ],
)
def test_the_lane_is_asked_once_and_the_room_is_told(store, answer, said):
    room = _room(store)
    store.set_labels(room, {CARRY_LABEL: "lane-1"})
    service = _Lane(store, [answer])

    asyncio.run(carry_into_lane(service, None, room, _lane_agent("lane-1")))
    asyncio.run(carry_into_lane(service, None, room, _lane_agent("lane-1")))

    payload = {"folder": "/work/room", "ref": f"refs/neutral/carried/{room}"}
    assert service.calls == [("lane-1", "carry_edits", payload)]
    assert _label(store, room) is None
    if said is None:
        assert service.said == []
    else:
        assert len(service.said) == 1 and said in service.said[0]


def test_an_offline_lane_keeps_the_edits_and_is_asked_again(store):
    room = _room(store)
    store.set_labels(room, {CARRY_LABEL: "lane-1"})
    service = _Lane(store, [])

    asyncio.run(carry_into_lane(service, None, room, _lane_agent("lane-1")))

    assert service.woke == ["lane-1"]
    assert _label(store, room) == "lane-1" and service.said == []


def test_another_lane_or_an_unmarked_room_is_never_asked(store):
    marked = _room(store, **{CARRY_LABEL: "lane-1"})
    service = _Lane(store, [{"carried": True, "cleared": True}])

    asyncio.run(carry_into_lane(service, None, marked, _lane_agent("lane-2")))
    asyncio.run(carry_into_lane(service, None, _room(store), _lane_agent("lane-1")))

    assert service.calls == [] and _label(store, marked) == "lane-1"
