"""Land: a room's checked work reaches its folder only after Zof's check passes."""

import asyncio

import pytest

from tests.server.test_neutral_rooms import _bind, _CheckRoom, _room_texts
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.neutral_room_folder import FOLDER_LABEL, RetryLater
from zof_neutral.server.neutral_room_land import (
    LAND_NEEDS_ZOF,
    LAND_UNCHECKABLE,
    LANDED_EVENT,
    LandRequest,
    RoomLand,
)
from zof_neutral.server.neutral_rooms import (
    COMBINED_LABEL,
    LANDABLE_LABEL,
    CheckOutcome,
    RoomAgent,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

FOLDER = "/work/payments"
HEAD = "0" * 40
COMBINED = "c" * 40
ACTOR = "leila@example.test"


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'land.db'}")


class _LandRoom(_CheckRoom):
    """A room with a main lane and one member; the runner is faked per test."""

    def __init__(self, store, runner, check_states, *, collaboration=True):
        super().__init__(store, runner, check_states)
        self.collaboration = collaboration

    def room_agents(self, conv):
        return [
            RoomAgent("codex", "codex-native", "leila", "main-session", default=True),
            RoomAgent("claude", "claude-native", "theo", "member-session"),
        ]


def _room(store):
    room = store.create_conversation(title="Payment retries").id
    store.set_labels(room, {FOLDER_LABEL: FOLDER})
    return room


def _runner(room, *, room_head=HEAD, room_commit=None, pushed=True, land=None):
    def runner(session, step, payload):
        if step == "snapshot" and session == room:
            assert payload["ref"] == f"refs/neutral/land/{room}"
            return (
                None
                if room_head is None
                else {"commit": room_commit or room_head, "head": room_head}
            )
        if step == "snapshot":
            return {"commit": ("a" if session == "main-session" else "b") * 40, "head": HEAD}
        if step == "combine":
            return {"commit": COMBINED, "conflicts": [], "pushed": pushed}
        assert step == "land"
        assert session == room
        return land if land is not None else {"landed": payload["commit"], "branch": "main"}

    return runner


def _start(service, store, room):
    async def run():
        task = await RoomLand(service).start(None, store.get_conversation(room), ACTOR)
        await task

    asyncio.run(run())


def _land_calls(service):
    return [payload for _, step, payload in service.calls if step == "land"]


def _events(store, room):
    return [
        item.data
        for item in store.list_items(room, order="asc", type="resource_event").data
        if item.data.event_type == LANDED_EVENT
    ]


def test_land_without_zof_refused(store, monkeypatch):
    monkeypatch.setattr(
        "zof_neutral.server.zof_verification.verification_configured", lambda: False
    )
    room = _room(store)
    service = _LandRoom(store, _runner(room), [])
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, room)
    assert refused.value.code == ErrorCode.CONFLICT
    assert (
        str(refused.value)
        == LAND_NEEDS_ZOF
        == ("Land needs Zof's check. Invite Zof to this room first.")
    )
    assert service.calls == []


def test_land_is_refused_while_collaboration_is_off(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)
    service = _LandRoom(store, _runner(room), [], collaboration=False)
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, room)
    assert str(refused.value) == "Room collaboration is turned off on this server."
    assert service.calls == []


def test_land_refused_when_room_has_no_checkable_remote(store, monkeypatch):
    from zof_neutral.server import zof_repository_binding as binding

    room = _room(store)
    _bind(monkeypatch, answer=binding.NotBound())
    service = _LandRoom(store, _runner(room), [])
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, room)
    assert (
        str(refused.value)
        == LAND_UNCHECKABLE
        == (
            "Land needs Zof's check, and Zof can only check a room whose folder has a GitHub "
            "remote it's connected to."
        )
    )
    assert service.calls == []

    # A bound room whose computer can't publish the combined change is refused the same way.
    _bind(monkeypatch)
    service = _LandRoom(store, _runner(room, pushed=False), [])
    _start(service, store, room)
    assert _land_calls(service) == []
    assert _room_texts(store, room)[-1] == LAND_UNCHECKABLE


def test_land_offline_room_host_refused(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)
    service = _LandRoom(store, _runner(room, room_head=None), [])
    with pytest.raises(RetryLater) as refused:
        _start(service, store, room)
    assert str(refused.value) == (
        "The room's computer isn't connected. Start it, then press Land again."
    )
    assert _land_calls(service) == []


def test_land_refuses_a_room_folder_with_changes(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)
    service = _LandRoom(store, _runner(room, room_commit="9" * 40), [])
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, room)
    assert "room folder has changes" in str(refused.value)
    assert _land_calls(service) == []


def test_land_after_pass_fast_forwards(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    service = _LandRoom(store, _runner(room), ["passed"])
    _start(service, store, room)
    assert _land_calls(service) == [{"folder": FOLDER, "commit": COMBINED, "expected_head": HEAD}]
    assert _room_texts(store, room)[-1] == (
        "Leila landed Codex and Claude Code's work after Zof's check."
    )
    (event,) = _events(store, room)
    assert event.resource == {
        "commit": COMBINED,
        "branch": "main",
        "by": ACTOR,
        "agents": ["codex", "claude"],
    }


def test_land_after_fail_writes_nothing(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    service = _LandRoom(store, _runner(room), ["failed"])
    _start(service, store, room)
    assert _land_calls(service) == []
    assert _room_texts(store, room)[-1] == (
        "Land didn't run because the combined change failed Zof's check."
    )
    assert store.get_labels(room, (LANDABLE_LABEL,)).get(LANDABLE_LABEL, "") == ""
    assert _events(store, room) == []


@pytest.mark.parametrize("status", ["inconclusive", "running", "withheld", "not_run"])
def test_land_without_a_pass_never_lands(store, status):
    room = _room(store)
    service = _LandRoom(store, _runner(room), [])
    outcome = CheckOutcome(status, COMBINED, ("Codex",))
    landed = asyncio.run(
        RoomLand(service).after_check(room, outcome, ACTOR, land=LandRequest(FOLDER, HEAD))
    )
    assert landed is False
    assert _land_calls(service) == []
    assert _room_texts(store, room)[-1].startswith("Land didn't run")


def test_land_stale_combined_commit_refused(store):
    room = _room(store)
    # A newer combined change replaced the one this check passed.
    store.set_labels(room, {COMBINED_LABEL: "d" * 40, LANDABLE_LABEL: "d" * 40})
    service = _LandRoom(store, _runner(room), [])
    outcome = CheckOutcome("passed", COMBINED, ("Codex",))
    landed = asyncio.run(
        RoomLand(service).after_check(room, outcome, ACTOR, land=LandRequest(FOLDER, HEAD))
    )
    assert landed is False
    assert _land_calls(service) == []
    assert _room_texts(store, room)[-1] == (
        "Land didn't run because newer work replaced the checked change. Press Land again."
    )


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (None, "Land didn't run because the room's computer isn't connected."),
        (
            {"error": "The agent's computer couldn't do this.", "missing_step": True},
            "Land didn't run because the room's computer needs an update to Land.",
        ),
        (
            {"error": "The room folder moved since Zof's check. Run Land again.", "refused": True},
            "Land didn't run: The room folder moved since Zof's check. Run Land again.",
        ),
        (
            {"landed": "e" * 40, "branch": "main"},
            "Land didn't finish: the room folder isn't on the checked work.",
        ),
    ],
)
def test_land_that_the_runner_refuses_is_never_success(store, answer, said):
    room = _room(store)
    store.set_labels(room, {COMBINED_LABEL: COMBINED, LANDABLE_LABEL: COMBINED})

    class _Refusing(_LandRoom):
        async def _runner_call(self, session, step, payload):
            self.calls.append((session, step, payload))
            return answer

    service = _Refusing(store, _runner(room), [])
    outcome = CheckOutcome("passed", COMBINED, ("Codex",))
    landed = asyncio.run(
        RoomLand(service).after_check(room, outcome, ACTOR, land=LandRequest(FOLDER, HEAD))
    )
    assert landed is False
    assert _room_texts(store, room)[-1].startswith(said)
    assert _events(store, room) == []


def test_a_pass_offers_land_and_records_the_landable_commit(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    service = _LandRoom(store, _runner(room), ["passed"])
    conv = store.get_conversation(room)
    outcome = asyncio.run(service.combined_check(None, room, service.room_agents(conv)))
    assert outcome == CheckOutcome("passed", COMBINED, ("Codex", "Claude Code"))
    assert store.get_labels(room, (LANDABLE_LABEL,)) == {LANDABLE_LABEL: COMBINED}
    assert asyncio.run(RoomLand(service).after_check(room, outcome, ACTOR)) is True
    assert _land_calls(service) == []
