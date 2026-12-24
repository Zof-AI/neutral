"""Land: work reaches the room folder after Zof's check, or a person's OK where Zof isn't."""

import asyncio

import pytest

from tests.server.test_neutral_rooms import _bind, _CheckRoom, _room_texts
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runner.neutral_room_git import UNLANDED_CHANGES
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.neutral_room_folder import FOLDER_LABEL, RetryLater
from zof_neutral.server.neutral_room_land import (
    LAND_CHANGED,
    LAND_CONFIRM,
    LAND_ENDED_EVENT,
    LAND_NOTHING,
    LAND_OFFLINE,
    LAND_SERVICE_DOWN,
    LAND_UNCHECKABLE,
    LAND_ZOF_BROKEN,
    LAND_ZOF_JOINED,
    LAND_ZOF_NO_LOOKUP,
    LANDED_EVENT,
    MAX_LAND_MESSAGE,
    MESSAGE_FILES,
    LandRequest,
    LocalWork,
    RoomLand,
    land_message,
)
from zof_neutral.server.neutral_rooms import (
    COMBINED_LABEL,
    LANDABLE_LABEL,
    LANDED_LABEL,
    CheckOutcome,
    RoomAgent,
    Turn,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

FOLDER = "/work/payments"
HEAD = "0" * 40
COMBINED = "c" * 40
ACTOR = "leila@example.test"


ZOF_SETTINGS = (
    "ZOF_VERIFICATION_URL",
    "ZOF_VERIFICATION_TOKEN",
    "ZOF_CONTROL_PLANE_URL",
    "ZOF_COPILOT_URL",
    "ZOF_CONSOLE_ORIGIN",
)
# What docs/zof-setup.md has a self-hoster set for the Tests page and @Zof.
GUIDE_SETTINGS = {
    "ZOF_CONSOLE_ORIGIN": "https://console.example.test",
    "ZOF_CONTROL_PLANE_URL": "https://control-plane.example.test",
    "ZOF_COPILOT_URL": "https://copilot.example.test",
}


@pytest.fixture
def no_zof(monkeypatch):
    """A local install with nothing of Zof's set up."""
    for name in ZOF_SETTINGS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'land.db'}")


class _LandRoom(_CheckRoom):
    """A room with a main lane and one member; the runner is faked per test."""

    def __init__(self, store, runner, check_states, *, collaboration=True):
        super().__init__(store, runner, check_states)
        self.features = (
            FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
            if collaboration
            else FeatureFlags()
        )

    def room_agents(self, conv):
        return [
            RoomAgent("codex", "codex-native", "leila", "main-session", default=True),
            RoomAgent("claude", "claude-native", "theo", "member-session"),
        ]

    def agent_status(self, room, agent):
        return "idle"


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
    """Where and what each Land wrote; the commit's message and author are tested on their own."""
    return [
        {key: value for key, value in payload.items() if key not in ("message", "author")}
        for payload in _land_payloads(service)
    ]


def _land_payloads(service):
    return [payload for _, step, payload in service.calls if step == "land"]


def _events(store, room):
    return [
        item.data
        for item in store.list_items(room, order="asc", type="resource_event").data
        if item.data.event_type == LANDED_EVENT
    ]


def test_land_without_zof_needs_a_persons_ok(store, no_zof):
    room = _room(store)
    service = _LandRoom(store, _runner(room), [])
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, room)
    assert refused.value.code == ErrorCode.CONFLICT
    assert str(refused.value) == LAND_CONFIRM
    assert service.calls == []


def test_land_is_refused_while_collaboration_is_off(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)
    service = _LandRoom(store, _runner(room), [], collaboration=False)
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, room)
    assert str(refused.value) == "Room collaboration is turned off on this server."
    assert service.calls == []


def test_a_connected_room_that_cant_publish_its_work_never_lands(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)
    service = _LandRoom(store, _runner(room, pushed=False), [])
    _start(service, store, room)
    assert _land_calls(service) == []
    assert (
        _room_texts(store, room)[-1]
        == LAND_UNCHECKABLE
        == (
            "Land needs Zof's check, and Zof can only check a room whose folder has a GitHub "
            "remote it's connected to."
        )
    )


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
    assert "uncommitted changes no agent in the room made" in str(refused.value)
    assert "git stash -u" in str(refused.value)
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
        "checked": True,
    }


class _HandedOffRoom(_LandRoom):
    """Claude Code handed its work to Codex 2, whose branch now holds Claude Code's edits."""

    def room_agents(self, conv):
        return [
            RoomAgent("codex", "codex-native", "leila", "main-session", default=True),
            RoomAgent(
                "claude", "claude-native", "theo", "claude-session", idle=True, handed_to="codex-2"
            ),
            RoomAgent("codex-2", "codex-native", "theo", "member-session"),
        ]


def test_land_credits_the_agent_that_handed_its_work_on(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    service = _HandedOffRoom(store, _runner(room), ["passed"])
    _start(service, store, room)
    assert _room_texts(store, room)[-1] == (
        "Leila landed Codex, Claude Code and Codex 2's work after Zof's check."
    )
    assert _land_payloads(service)[0]["message"].splitlines()[0] == (
        "Land work from Codex, Claude Code and Codex 2"
    )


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
            {
                "error": "The room folder moved since Land started. Run Land again.",
                "refused": True,
            },
            "Land didn't run: The room folder moved since Land started. Run Land again.",
        ),
        (
            {"landed": "e" * 40, "branch": "main"},
            "Land didn't finish: the room folder isn't on the combined work.",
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


def test_land_runs_once_while_two_agents_work_at_the_same_time(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    service = _GatedRoom(store, _runner(room), ["passed"])
    agents = service.room_agents(None)
    working, release = set(), asyncio.Event()

    async def agent_turn(_app, _room, agent, _text, _actor, _files=None):
        working.add(agent.key)
        await release.wait()

    monkeypatch.setattr(service, "agent_turn", agent_turn)

    async def run():
        for agent in agents:
            turns = [Turn("agent", agent.key, "go")]
            service.run_turns(None, room, turns, ACTOR, "m", agents[0], agents[1:], [])

        async def both_working():
            while working != {"codex", "claude"}:
                await asyncio.sleep(0)

        await asyncio.wait_for(both_working(), timeout=2)
        land = RoomLand(service)
        conv = store.get_conversation(room)
        first, second = await asyncio.gather(
            land.start(None, conv, ACTOR), land.start(None, conv, "theo@example.test")
        )
        assert first is second
        while not _combines(service):
            await asyncio.sleep(0)
        service.gate.set()
        await first.done
        release.set()
        await service.shutdown()

    asyncio.run(run())
    assert len(_combines(service)) == 1
    assert len(_land_calls(service)) == 1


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
        {"error": "The room folder moved since Land started. Run Land again.", "refused": True},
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
        async def combined_check(self, app, room, agents, *, land_id=None):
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


# -- without Zof: only conflicts are checked, and a person OKs exactly that work ---------------

LOCAL = {
    "checked": True,
    "head": HEAD,
    "branch": "main",
    "github": False,
    "agents": {"claude": {"files": 2, "added": 7, "removed": 1}},
    "pairs": [],
    "behind": [],
    "commit": COMBINED,
    "tree": "7" * 40,
    "total": {"files": 2, "added": 7, "removed": 1},
}


def _local_runner(room, answers, land=None):
    """The room's computer without Zof: *answers* are its combinations in order, then the last."""
    pending = list(answers)

    def runner(session, step, payload):
        if step == "room_folder":
            return {"folder": FOLDER, "created": False}
        if step == "snapshot":
            return {"commit": ("a" if session == "main-session" else "b") * 40, "head": HEAD}
        if step == "combine_local":
            assert session == room
            assert payload["folder"] == FOLDER
            assert payload["commits"] == {"codex": "a" * 40, "claude": "b" * 40}
            return pending.pop(0) if len(pending) > 1 else pending[0]
        assert step == "land", f"{step} must never run without Zof"
        return land if land is not None else {"landed": payload["commit"], "branch": "main"}

    return runner


def _preview(service, store, room):
    return asyncio.run(RoomLand(service).preview(None, store.get_conversation(room)))


def _work(service, store, room):
    work = _preview(service, store, room)
    assert isinstance(work, LocalWork)
    return work


def _land_confirmed(service, store, room, confirm):
    async def run():
        run = await RoomLand(service).start(None, store.get_conversation(room), ACTOR, confirm)
        return await run.done

    return asyncio.run(run())


def test_the_preview_says_what_lands_and_writes_nothing(store, no_zof):
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    work = _work(service, store, room)
    assert work.agents == (
        {
            "key": "claude",
            "name": "Claude Code",
            "working": False,
            "files": 2,
            "added": 7,
            "removed": 1,
        },
    )
    assert work.total == {"files": 2, "added": 7, "removed": 1}
    assert _land_calls(service) == [] and _room_texts(store, room) == []
    # Snapshotting the same files again makes a new commit, which is still the same work.
    service.runner = _local_runner(room, [{**LOCAL, "commit": "d" * 40}])
    assert _work(service, store, room).confirm == work.confirm


def test_a_confirmed_land_without_zof_is_recorded_as_not_checked(store, no_zof):
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    confirm = _work(service, store, room).confirm
    assert _land_confirmed(service, store, room, confirm) is True
    assert _land_calls(service) == [{"folder": FOLDER, "commit": COMBINED, "expected_head": HEAD}]
    sentence = (
        "Landed, not checked by Zof. Leila landed Claude Code's work. Only conflicts were checked."
    )
    assert _room_texts(store, room) == [sentence]
    (event,) = _events(store, room)
    assert event.resource["checked"] is False
    (end,) = _ended(store, room)
    assert (end["outcome"], end["checked"], end["sentence"]) == ("landed", False, sentence)
    # Nothing here may ever read as Zof's pass, and the agents still catch up with this Land.
    labels = store.get_labels(room, (LANDABLE_LABEL, COMBINED_LABEL, LANDED_LABEL))
    assert labels == {LANDED_LABEL: f"main@{COMBINED}"}
    assert service.started == []


@pytest.mark.parametrize("changed", [{"tree": "8" * 40}, {"head": "9" * 40}, {"branch": "next"}])
def test_work_that_changed_since_the_ok_never_lands(store, no_zof, changed):
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL, {**LOCAL, **changed}]), [])
    confirm = _work(service, store, room).confirm
    assert _land_confirmed(service, store, room, confirm) is False
    assert _land_calls(service) == []
    (end,) = _ended(store, room)
    assert (end["outcome"], end["checked"], end["sentence"]) == ("refused", None, LAND_CHANGED)


CONFLICT = {
    **LOCAL,
    "commit": None,
    "pairs": [{"a": "codex", "b": "claude", "paths": [{"path": "app.py", "lines": [3, 5]}]}],
}


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (CONFLICT, "Codex and Claude Code both changed app.py lines 3–5."),
        (
            {
                **LOCAL,
                "commit": None,
                "behind": [{"key": "claude", "paths": [{"path": "app.py", "lines": [4, 4]}]}],
            },
            "Claude Code's work conflicts with the rest of the room's work in app.py line 4.",
        ),
        ({**LOCAL, "checked": False, "reason": "git"}, "Git 2.38 or newer is needed."),
        ({**LOCAL, "tree": None}, LAND_OFFLINE),
        ({**LOCAL, "agents": {}, "commit": None}, LAND_NOTHING),
        ({**LOCAL, "branch": ""}, "isn't on a branch"),
        ({"error": "no", "missing_step": True}, "update Neutral on the room's computer."),
        (
            {"error": "The room folder has changes.", "refused": True},
            "the room folder has changes.",
        ),
        (
            {"error": f"{UNLANDED_CHANGES} (calc.py). Commit it.", "refused": True},
            f"{UNLANDED_CHANGES} (calc.py). Commit it.",
        ),
        (None, LAND_OFFLINE),
    ],
)
def test_work_that_cant_be_shown_to_merge_is_refused_with_why(store, no_zof, answer, said):
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [answer]), [])
    with pytest.raises(ZofNeutralError) as refused:
        _preview(service, store, room)
    assert said in str(refused.value)
    # The same refusal holds at Land, even with an OK from before.
    assert _land_confirmed(service, store, room, "0" * 64) is False
    assert _land_calls(service) == []
    assert said in _ended(store, room)[0]["sentence"]


def test_an_outage_never_allows_an_unchecked_land(store, monkeypatch):
    from zof_neutral.server import zof_repository_binding as binding

    _bind(monkeypatch, answer=binding.CouldntCheck("timeout", "example/payments-demo"))
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    with pytest.raises(RetryLater):
        _preview(service, store, room)
    with pytest.raises(RetryLater):
        _land_confirmed(service, store, room, "0" * 64)
    assert service.calls == []


# Zof for tests and @Zof alone never asks for Land's check, so only its own settings refuse.
@pytest.mark.parametrize(
    "settings",
    [
        {"ZOF_VERIFICATION_URL": "https://verify.example.test"},
        {"ZOF_VERIFICATION_TOKEN": "made-up"},
        {"ZOF_VERIFICATION_URL": "not-a-url", "ZOF_VERIFICATION_TOKEN": "made-up"},
        {**GUIDE_SETTINGS, "ZOF_VERIFICATION_URL": "https://verify.example.test"},
        {**GUIDE_SETTINGS, "ZOF_VERIFICATION_TOKEN": "made-up"},
    ],
    ids=["url-only", "token-only", "bad-url", "guide-and-url", "guide-and-token"],
)
def test_a_half_set_up_check_never_allows_an_unchecked_land(store, no_zof, monkeypatch, settings):
    for name, value in settings.items():
        monkeypatch.setenv(name, value)
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    with pytest.raises(ZofNeutralError) as refused:
        _preview(service, store, room)
    assert str(refused.value) == LAND_ZOF_BROKEN
    assert "ZOF_VERIFICATION_URL and ZOF_VERIFICATION_TOKEN" in LAND_ZOF_BROKEN
    with pytest.raises(ZofNeutralError) as refused:
        _land_confirmed(service, store, room, "0" * 64)
    assert str(refused.value) == LAND_ZOF_BROKEN
    assert service.calls == []


@pytest.mark.parametrize("stored", [False, True], ids=["no-credential", "stored-credential"])
@pytest.mark.parametrize(
    "names",
    [tuple(GUIDE_SETTINGS), *((name,) for name in GUIDE_SETTINGS)],
    ids=["all", *GUIDE_SETTINGS],
)
def test_zof_for_tests_and_copilot_never_blocks_land(store, no_zof, monkeypatch, names, stored):
    from zof_neutral.server import zof_instance_credential, zof_repository_binding

    async def bearer():
        return "made-up" if stored else None

    # The credential Connect to Zof saves on the Tests page, for whoever asks for it.
    monkeypatch.setattr(zof_instance_credential, "has_instance_credential", lambda: stored)
    monkeypatch.setattr(zof_repository_binding, "control_plane_bearer", bearer)
    for name in names:
        monkeypatch.setenv(name, GUIDE_SETTINGS[name])
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    with pytest.raises(ZofNeutralError) as asked:
        _start(service, store, room)
    # Zof is connected here, so the OK it asks for can't say that it isn't.
    assert str(asked.value) == LAND_CONFIRM
    assert "isn't connected" not in LAND_CONFIRM
    confirm = _work(service, store, room).confirm
    assert _land_confirmed(service, store, room, confirm) is True
    assert len(_land_calls(service)) == 1
    end = _ended(store, room)[0]
    assert end["checked"] is False
    assert end["sentence"].startswith("Landed, not checked by Zof.")


@pytest.mark.parametrize("dev_repo", [None, "not a repository"])
def test_a_lookup_that_was_never_set_up_never_reads_as_not_connected(
    store, no_zof, monkeypatch, dev_repo
):
    from zof_neutral.server import zof_repository_binding as binding

    # Verification works, but the Control Plane's address was dropped from the server.
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verify.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "made-up")
    monkeypatch.delenv("ZOF_DEV_ONLY_VERIFICATION_REPO", raising=False)
    if dev_repo:
        monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", dev_repo)
    monkeypatch.setattr(binding, "session_repository", lambda labels: "example/payments-demo")
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    with pytest.raises(ZofNeutralError) as refused:
        _preview(service, store, room)
    assert str(refused.value) == LAND_ZOF_NO_LOOKUP
    # The verification settings are right, so only what is missing is named.
    assert "ZOF_CONTROL_PLANE_URL" in LAND_ZOF_NO_LOOKUP
    assert "Zof credential" in LAND_ZOF_NO_LOOKUP
    assert service.calls == []


def test_a_lookup_without_its_credential_refuses_land(store, no_zof, monkeypatch):
    from zof_neutral.server import zof_repository_binding as binding

    async def no_bearer():
        return None

    for name, value in GUIDE_SETTINGS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verify.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "made-up")
    monkeypatch.setattr(binding, "control_plane_bearer", no_bearer)
    monkeypatch.setattr(binding, "session_repository", lambda labels: "example/payments-demo")
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    with pytest.raises(ZofNeutralError) as refused:
        _preview(service, store, room)
    assert str(refused.value) == binding.NOT_CONFIGURED
    assert service.calls == []


def test_a_stop_right_after_the_folder_moved_still_says_it_landed(store, no_zof, monkeypatch):
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    confirm = _work(service, store, room).confirm

    async def run():
        moved = asyncio.Event()

        async def stuck(*args, **kwargs):
            moved.set()
            await asyncio.sleep(60)

        monkeypatch.setattr(service, "post_zof", stuck)
        run = await RoomLand(service).start(None, store.get_conversation(room), ACTOR, confirm)
        await moved.wait()
        for task in list(service._tasks):
            task.cancel()
        await asyncio.gather(*service._tasks, return_exceptions=True)
        return run

    asyncio.run(run())
    (end,) = _ended(store, room)
    assert (end["outcome"], end["checked"], end["commit"]) == ("landed", False, COMBINED)
    assert end["sentence"].startswith("Landed, not checked by Zof.")


def test_a_connected_room_needs_no_ok_and_refuses_one(store, monkeypatch):
    _bind(monkeypatch)
    room = _room(store)
    service = _LandRoom(store, _runner(room), [])
    assert _preview(service, store, room) == "checked"
    with pytest.raises(ZofNeutralError) as refused:
        _land_confirmed(service, store, room, "0" * 64)
    assert str(refused.value) == LAND_ZOF_JOINED
    assert service.calls == []


def test_zof_connected_while_combining_stops_the_unchecked_land(store, monkeypatch):
    from zof_neutral.server import zof_repository_binding as binding

    room = _room(store)
    runner = _local_runner(room, [LOCAL])

    def connecting(session, step, payload):
        if step == "combine_local":
            _bind(monkeypatch)
        return runner(session, step, payload)

    _bind(monkeypatch, answer=binding.NotConnected("example/payments-demo"))
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://control.example.test")
    service = _LandRoom(store, runner, [])
    confirm = _work(service, store, room).confirm
    service.runner = connecting
    assert _land_confirmed(service, store, room, confirm) is False
    assert _land_calls(service) == []
    assert _ended(store, room)[0]["sentence"] == LAND_ZOF_JOINED


@pytest.mark.parametrize(
    ("repo", "answer", "github", "lands"),
    [
        (None, None, False, True),
        # Zof runs here and the folder is on GitHub, so nobody knows it isn't connected.
        (None, None, True, False),
        ("example/payments-demo", "NotConnected", True, True),
        ("example/payments-demo", "NotBound", True, True),
    ],
)
def test_where_zof_runs_only_a_room_it_isnt_connected_to_lands_unchecked(
    store, monkeypatch, repo, answer, github, lands
):
    from zof_neutral.server import zof_repository_binding as binding

    answers = {"NotConnected": binding.NotConnected(repo or ""), "NotBound": binding.NotBound()}
    _bind(monkeypatch, repo=repo, answer=answers.get(answer))
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://control.example.test")
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [{**LOCAL, "github": github}]), [])
    if lands:
        assert _work(service, store, room).confirm
    else:
        with pytest.raises(ZofNeutralError) as refused:
            _preview(service, store, room)
        assert str(refused.value) == LAND_UNCHECKABLE


def test_two_confirmed_presses_land_once(store, no_zof):
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    confirm = _work(service, store, room).confirm

    async def twice():
        land, conv = RoomLand(service), store.get_conversation(room)
        first = await land.start(None, conv, ACTOR, confirm)
        # Another viewer's press while it runs needs no OK: it joins this Land.
        assert await land.preview(None, conv) == "running"
        second = await land.start(None, conv, ACTOR)
        assert second.land_id == first.land_id
        return await first.done

    assert asyncio.run(twice()) is True
    assert len(_land_calls(service)) == 1
    assert len(_ended(store, room)) == 1


def test_land_waits_for_the_rooms_sleeping_computer(store, no_zof, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.neutral_room_land._WAKE_POLL_S", 0)
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    naps = [True, True]

    async def folder(app, asked):
        if naps:
            naps.pop()
            raise RetryLater("waking")
        return {"folder": FOLDER}

    monkeypatch.setattr(service, "_folder_answer", folder)
    assert _work(service, store, room).confirm
    monkeypatch.setattr("zof_neutral.server.neutral_room_land._WAKE_WAIT_S", -1)
    naps.append(True)
    with pytest.raises(RetryLater):
        _preview(service, store, room)


def test_a_local_install_without_accounts_says_you(store):
    service = _LandRoom(store, None, [])
    said = asyncio.run(RoomLand(service)._landed_sentence(("Codex",), "local", checked=False))
    assert said == (
        "Landed, not checked by Zof. You landed Codex's work. Only conflicts were checked."
    )


SQUASHED = "5" * 40


def test_land_lands_one_commit_by_the_person_with_the_default_message(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    one = {"landed": SQUASHED, "combined": COMBINED, "branch": "main"}
    service = _LandRoom(store, _runner(room, land=one), ["passed"])
    service.changed_paths = lambda _room: {"claude": ["refunds.py", "app.py"], "codex": ["x.py"]}
    _start(service, store, room)
    (payload,) = _land_payloads(service)
    assert payload["author"] == {"name": "Leila", "email": ACTOR}
    assert payload["message"] == (
        "Land work from Codex and Claude Code\n\nFiles:\n- app.py\n- refunds.py\n- x.py"
    )
    # The folder is on the one Land commit, so the agents catch up with that commit.
    (event,) = _events(store, room)
    assert event.resource["commit"] == SQUASHED
    assert store.get_labels(room, (LANDED_LABEL,)) == {LANDED_LABEL: f"main@{SQUASHED}"}
    assert _ended(store, room)[-1]["commit"] == SQUASHED


def test_a_confirmed_land_sends_the_persons_own_message(store, no_zof):
    room = _room(store)
    service = _LandRoom(store, _local_runner(room, [LOCAL]), [])
    confirm = _work(service, store, room).confirm

    async def run():
        land = RoomLand(service)
        started = await land.start(
            None, store.get_conversation(room), ACTOR, confirm, "Add refunds\n\nAsked for by QA."
        )
        return await started.done

    assert asyncio.run(run()) is True
    assert _land_payloads(service)[0]["message"] == "Add refunds\n\nAsked for by QA."


def test_a_runner_answer_for_another_combined_commit_is_refused(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    other = {"landed": SQUASHED, "combined": "6" * 40, "branch": "main"}
    service = _LandRoom(store, _runner(room, land=other), ["passed"])
    _start(service, store, room)
    assert _events(store, room) == []
    assert "isn't on the combined work" in _room_texts(store, room)[-1]


@pytest.mark.parametrize(
    ("actor", "author"),
    [
        ("local", None),
        (None, None),
        ("sam.rivera@example.com", {"name": "Sam Rivera", "email": "sam.rivera@example.com"}),
        ("sam", {"name": "sam", "email": "sam@neutral.invalid"}),
        ("sam <x>", {"name": "sam x", "email": "sam--x-@neutral.invalid"}),
    ],
)
def test_the_land_commit_names_the_person_who_landed(store, actor, author):
    service = _LandRoom(store, None, [])
    assert asyncio.run(RoomLand(service)._author(actor)) == author


def test_the_default_message_names_the_agents_and_caps_the_files():
    paths = [f"f{index:02}.py" for index in range(MESSAGE_FILES + 3)]
    message = land_message(("Codex", "Claude Code", "Codex"), paths)
    lines = message.splitlines()
    assert lines[:3] == ["Land work from Codex and Claude Code", "", "Files:"]
    assert lines[3:-1] == [f"- {path}" for path in paths[:MESSAGE_FILES]]
    assert lines[-1] == "- and 3 more"
    assert land_message((), []) == "Land the room's work"


def test_the_preview_message_covers_the_agents_with_work(store):
    room = _room(store)
    service = _LandRoom(store, None, [])
    service.changed_paths = lambda _room: {"claude": ["b.py", "a.py"], "codex": ["main.py"]}
    message = asyncio.run(RoomLand(service).default_message(store.get_conversation(room)))
    assert message == "Land work from Claude Code\n\nFiles:\n- a.py\n- b.py"


def test_the_default_message_stays_within_what_land_accepts():
    names = tuple(f"Agent {index} " + "x" * 50 for index in range(12))
    paths = [f"{index}/" + "deep/" * 800 + "file.py" for index in range(40)]
    message = land_message(names, paths)
    assert len(message) <= MAX_LAND_MESSAGE
    lines = message.splitlines()
    assert lines[-1] == f"- and {40 - MESSAGE_FILES} more"
    assert all(len(line) <= 200 for line in lines[3:])


def test_the_preview_shows_what_land_leaves_out_as_secrets(store, no_zof):
    room = _room(store)
    withheld = {**LOCAL, "withheld": [".env", "secrets/prod.key"]}
    service = _LandRoom(store, _local_runner(room, [withheld]), [])
    work = _work(service, store, room)
    assert work.withheld == (".env", "secrets/prod.key")
    # A runner that predates it sends none.
    service.runner = _local_runner(room, [LOCAL])
    assert _work(service, store, room).withheld == ()


def test_the_default_message_never_lists_secret_files(store):
    room = _room(store)
    service = _LandRoom(store, None, [])
    service.changed_paths = lambda _room: {"claude": [".env", "secrets/prod.key", "a.py"]}
    message = asyncio.run(RoomLand(service).default_message(store.get_conversation(room)))
    assert message == "Land work from Claude Code\n\nFiles:\n- a.py"


def test_the_landed_notice_says_which_files_were_left_out(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = _room(store)
    one = {"landed": SQUASHED, "combined": COMBINED, "branch": "main", "withheld": [".env"]}
    service = _LandRoom(store, _runner(room, land=one), ["passed"])
    _start(service, store, room)
    assert "Left out because they look like secrets: .env" in _room_texts(store, room)[-1]
