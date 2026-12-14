"""Land: a room's checked work reaches its folder only after Zof's check passes."""

import asyncio

import pytest

from tests.server.test_neutral_rooms import _bind, _CheckRoom, _room_texts
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.neutral_room_folder import FOLDER_LABEL, RetryLater
from zof_neutral.server.neutral_room_land import (
    LAND_ENDED_EVENT,
    LAND_NEEDS_ZOF,
    LAND_OFFLINE,
    LAND_SERVICE_DOWN,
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
        run = await RoomLand(service).start(None, store.get_conversation(room), ACTOR)
        await run.done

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


@pytest.mark.parametrize(
    ("reason", "retry_after", "header"),
    [
        ("unavailable", 30.0, 30),
        ("rate_limited", 12.5, 13),
        ("unreachable", None, 5),
        ("unexpected_status", None, 5),
    ],
)
def test_land_waits_while_the_control_plane_cant_answer(
    store, monkeypatch, reason, retry_after, header
):
    from zof_neutral.server import zof_repository_binding as binding

    answer = binding.CouldntCheck(reason, "example/payments-demo", retry_after)
    _bind(monkeypatch, answer=answer)
    room = _room(store)
    service = _LandRoom(store, _runner(room), [])
    with pytest.raises(RetryLater) as waiting:
        _start(service, store, room)
    assert (
        str(waiting.value)
        == LAND_SERVICE_DOWN
        == ("Couldn't reach Zof's check service. Try Land again in a moment.")
    )
    assert waiting.value.retry_after == header
    assert service.calls == []


def test_a_repository_zof_isnt_connected_to_keeps_the_refusal(store, monkeypatch):
    from zof_neutral.server import zof_repository_binding as binding

    _bind(monkeypatch, answer=binding.NotConnected("example/payments-demo"))
    room = _room(store)
    service = _LandRoom(store, _runner(room), [])
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, room)
    assert refused.value.code == ErrorCode.CONFLICT
    assert str(refused.value) == LAND_UNCHECKABLE


class _GatedRoom(_LandRoom):
    """Holds every combine until the test opens the gate, so presses overlap a running check."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.gate = asyncio.Event()

    async def _runner_call(self, session, step, payload):
        if step == "combine":
            self.calls.append((session, step, payload))
            await self.gate.wait()
            return self.runner(session, step, payload)
        return await super()._runner_call(session, step, payload)


def _combines(service):
    return [payload for _, step, payload in service.calls if step == "combine"]


def _landed_texts(store, room):
    return [text for text in _room_texts(store, room) if " landed " in text]


def test_two_quick_land_presses_run_one_check_and_land_once(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    service = _GatedRoom(store, _runner(room), ["passed"])

    async def run():
        land = RoomLand(service)
        conv = store.get_conversation(room)
        first, second = await asyncio.gather(
            land.start(None, conv, ACTOR), land.start(None, conv, "theo@example.test")
        )
        assert first is second
        assert len(first.land_id) == 32 and first.started_at
        while not _combines(service):
            await asyncio.sleep(0)
        service.gate.set()
        await first.done

    asyncio.run(run())
    assert len(_combines(service)) == 1
    assert len(_land_calls(service)) == 1
    assert _landed_texts(store, room) == [
        "Leila landed Codex and Claude Code's work after Zof's check."
    ]


def test_land_joins_a_retest_that_is_already_running(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    service = _GatedRoom(store, _runner(room), ["passed"])

    async def run():
        conv = store.get_conversation(room)
        retest = asyncio.create_task(service.combined_check(None, room, service.room_agents(conv)))
        while not _combines(service):
            await asyncio.sleep(0)
        pressed = await RoomLand(service).start(None, conv, ACTOR)
        service.gate.set()
        await retest
        return await pressed.done

    assert asyncio.run(run()) is True
    assert len(_combines(service)) == 1
    assert _land_calls(service) == [{"folder": FOLDER, "commit": COMBINED, "expected_head": HEAD}]
    assert len(_landed_texts(store, room)) == 1


def test_a_press_that_joined_a_land_that_cant_start_sees_why(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)
    service = _LandRoom(store, _runner(room, room_head=None), [])

    async def run():
        land = RoomLand(service)
        conv = store.get_conversation(room)
        return await asyncio.gather(
            land.start(None, conv, ACTOR),
            land.start(None, conv, "theo@example.test"),
            return_exceptions=True,
        )

    first, second = asyncio.run(run())
    assert isinstance(first, RetryLater)
    assert second.done.done() and second.done.result() is False
    assert _room_texts(store, room) == [LAND_OFFLINE]
    assert _land_calls(service) == []


def test_land_after_a_retest_that_missed_newer_work_combines_again(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    newer = "e" * 40
    state = {"newer": False}
    base = _runner(room)

    def runner(session, step, payload):
        if step == "snapshot" and session == "member-session":
            return {"commit": ("f" if state["newer"] else "b") * 40, "head": HEAD}
        if step == "combine":
            pushed = {"commit": newer if "f" * 40 in payload["commits"] else COMBINED}
            return {**pushed, "conflicts": [], "pushed": True}
        return base(session, step, payload)

    service = _GatedRoom(store, runner, ["passed", "passed"])

    async def run():
        conv = store.get_conversation(room)
        retest = asyncio.create_task(service.combined_check(None, room, service.room_agents(conv)))
        while not _combines(service):
            await asyncio.sleep(0)
        pressed = await RoomLand(service).start(None, conv, ACTOR)
        # An agent commits after the retest took its snapshots.
        state["newer"] = True
        service.gate.set()
        await retest
        return await pressed.done

    assert asyncio.run(run()) is True
    assert len(_combines(service)) == 2
    assert _land_calls(service) == [{"folder": FOLDER, "commit": newer, "expected_head": HEAD}]
    assert len(_landed_texts(store, room)) == 1


def _ended(store, room):
    return [
        item.data.resource
        for item in store.list_items(room, order="asc", type="resource_event").data
        if item.data.event_type == LAND_ENDED_EVENT
    ]


def _refused_once(store, room):
    (ended,) = _ended(store, room)
    assert ended["outcome"] == "refused"
    assert ended["commit"] is None
    assert ended["sentence"] == _room_texts(store, room)[-1]
    from datetime import datetime

    assert datetime.fromisoformat(ended["started_at"].replace("Z", "+00:00"))
    return ended


@pytest.fixture
def published(monkeypatch):
    from zof_neutral.runtime import session_stream

    sent = []
    monkeypatch.setattr(session_stream, "publish", lambda room, event: sent.append(event) or 1)
    return sent


def test_a_landed_run_publishes_landed_and_ends_once(store, monkeypatch, published):
    from pydantic import TypeAdapter

    from zof_neutral.server.schemas import ServerStreamEvent

    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    service = _LandRoom(store, _runner(room), ["passed"])
    _start(service, store, room)
    (ended,) = _ended(store, room)
    assert ended["outcome"] == "landed"
    assert ended["commit"] == COMBINED
    assert ended["sentence"] == "Leila landed Codex and Claude Code's work after Zof's check."
    items = [
        event["item"]
        for event in published
        if event.get("type") == "response.output_item.done"
        and event["item"].get("type") == "resource_event"
    ]
    assert [item["event_type"] for item in items].count(LANDED_EVENT) == 1
    stream = [event for event in published if event.get("type") == "room.land_ended"]
    assert len(stream) == 1
    typed = TypeAdapter(ServerStreamEvent).validate_python(stream[0])
    assert typed.type == "room.land_ended"
    assert stream[0]["outcome"] == "landed" and stream[0]["commit"] == COMBINED


@pytest.mark.parametrize(
    "status", ["failed", "inconclusive", "running", "withheld", "not_run", "unpublished"]
)
def test_every_check_that_didnt_pass_ends_land_once(store, status, published):
    room = _room(store)
    service = _LandRoom(store, _runner(room), [])
    outcome = CheckOutcome(status, COMBINED, ("Codex",))
    asyncio.run(
        RoomLand(service).after_check(room, outcome, ACTOR, land=LandRequest(FOLDER, HEAD))
    )
    _refused_once(store, room)
    assert [e["outcome"] for e in published if e.get("type") == "room.land_ended"] == ["refused"]


def test_a_stale_check_ends_land_once(store):
    room = _room(store)
    store.set_labels(room, {COMBINED_LABEL: "d" * 40, LANDABLE_LABEL: "d" * 40})
    service = _LandRoom(store, _runner(room), [])
    outcome = CheckOutcome("passed", COMBINED, ("Codex",))
    asyncio.run(
        RoomLand(service).after_check(room, outcome, ACTOR, land=LandRequest(FOLDER, HEAD))
    )
    _refused_once(store, room)


@pytest.mark.parametrize(
    "answer",
    [
        None,
        {"error": "The agent's computer couldn't do this.", "missing_step": True},
        {"error": "The room folder moved since Zof's check. Run Land again.", "refused": True},
        {"landed": "e" * 40, "branch": "main"},
    ],
)
def test_every_runner_refusal_ends_land_once(store, answer):
    room = _room(store)
    store.set_labels(room, {COMBINED_LABEL: COMBINED, LANDABLE_LABEL: COMBINED})

    class _Refusing(_LandRoom):
        async def _runner_call(self, session, step, payload):
            return answer

    service = _Refusing(store, _runner(room), [])
    outcome = CheckOutcome("passed", COMBINED, ("Codex",))
    asyncio.run(
        RoomLand(service).after_check(room, outcome, ACTOR, land=LandRequest(FOLDER, HEAD))
    )
    _refused_once(store, room)


def test_an_error_after_the_press_ends_land_once(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)

    class _Broken(_LandRoom):
        async def combined_check(self, app, room, agents):
            raise RuntimeError("boom")

    service = _Broken(store, _runner(room), [])
    _start(service, store, room)
    ended = _refused_once(store, room)
    assert ended["sentence"] == "Land didn't run because something went wrong."


def test_a_joined_press_that_cant_start_ends_land_once(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)
    service = _LandRoom(store, _runner(room, room_head=None), [])

    async def run():
        land = RoomLand(service)
        conv = store.get_conversation(room)
        return await asyncio.gather(
            land.start(None, conv, ACTOR),
            land.start(None, conv, "theo@example.test"),
            return_exceptions=True,
        )

    asyncio.run(run())
    assert _refused_once(store, room)["sentence"] == LAND_OFFLINE


def test_a_failed_join_notice_never_replaces_the_refusal(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)

    class _Mute(_LandRoom):
        async def post_zof(self, room, text):
            raise RuntimeError("store down")

    service = _Mute(store, _runner(room, room_head=None), [])

    async def run():
        land = RoomLand(service)
        conv = store.get_conversation(room)
        return await asyncio.gather(
            land.start(None, conv, ACTOR),
            land.start(None, conv, "theo@example.test"),
            return_exceptions=True,
        )

    first, second = asyncio.run(run())
    assert isinstance(first, RetryLater)
    assert second.done.result() is False


def _land_ids(published):
    return [e["land_id"] for e in published if e.get("type") == "room.land_ended"]


def test_a_press_and_its_joined_press_end_under_one_land_id(store, monkeypatch, published):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    service = _GatedRoom(store, _runner(room), ["passed"])

    async def run():
        land = RoomLand(service)
        conv = store.get_conversation(room)
        first, second = await asyncio.gather(
            land.start(None, conv, ACTOR), land.start(None, conv, "theo@example.test")
        )
        while not _combines(service):
            await asyncio.sleep(0)
        service.gate.set()
        await first.done
        return first, second

    first, second = asyncio.run(run())
    assert (second.land_id, second.started_at) == (first.land_id, first.started_at)
    (ended,) = _ended(store, room)
    assert ended["land_id"] == first.land_id
    assert _land_ids(published) == [first.land_id]


def test_a_landing_ends_landed_even_if_its_bookkeeping_fails(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)

    class _Flaky(_LandRoom):
        async def post_zof(self, room, text):
            if " landed " in text:
                raise RuntimeError("store down")
            return await super().post_zof(room, text)

    service = _Flaky(store, _runner(room), ["passed"])
    _start(service, store, room)
    assert len(_land_calls(service)) == 1
    (ended,) = _ended(store, room)
    assert (ended["outcome"], ended["commit"]) == ("landed", COMBINED)
    assert not any("went wrong" in text for text in _room_texts(store, room))


def test_a_publish_failure_never_ends_land_twice(store, monkeypatch):
    from zof_neutral.runtime import session_stream

    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    real = session_stream.publish

    def publish(room, event):
        if event.get("type") == "room.land_ended":
            raise RuntimeError("stream down")
        return real(room, event)

    monkeypatch.setattr(session_stream, "publish", publish)
    room = _room(store)
    service = _LandRoom(store, _runner(room), ["passed"])
    _start(service, store, room)
    assert [e["outcome"] for e in _ended(store, room)] == ["landed"]


def test_a_cancelled_land_ends_refused(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)
    service = _GatedRoom(store, _runner(room), [])

    async def run():
        pressed = await RoomLand(service).start(None, store.get_conversation(room), ACTOR)
        while not _combines(service):
            await asyncio.sleep(0)
        for task in list(service._tasks):
            task.cancel()
        await asyncio.wait(set(service._tasks))
        return pressed

    pressed = asyncio.run(run())
    assert pressed.done.result() is False
    ended = _refused_once(store, room)
    assert ended["sentence"] == "Land stopped before it finished. Press Land again."
    assert _land_calls(service) == []
