"""One switch for rooms: the room's computer confirms it before an agent is added."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from tests.server.test_neutral_rooms import (
    COLLABORATION,
    ROOM_HOST,
    _folder_app,
    _folder_room,
    _host,
)
from tests.server.test_neutral_rooms import store as store
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.host.frames import CAP_ROOMS_BY_SERVER, HOST_CAPABILITIES
from zof_neutral.runner.neutral_room_git import COLLABORATION_OFF, ROOMS_ON_HEADER
from zof_neutral.server.feature_flags import FeatureFlags
from zof_neutral.server.neutral_room_folder import NOT_CONNECTED, UNREACHABLE, WAKING, RetryLater
from zof_neutral.server.neutral_room_switch import (
    ROOMS_OFF_LABEL,
    confirm_computer,
    refuse_older_computer,
    say_switch,
)
from zof_neutral.server.neutral_rooms import (
    RoomAgent,
    RoomService,
    Turn,
    encode_member,
    member_label,
)

UPDATE = "Update Neutral on Studio to use rooms."


class _Runner:
    """The room's runner, answering every step with *answer*."""

    def __init__(self, answer):
        self.answer = answer
        self.headers = []

    async def post(self, url, json, timeout, headers=None):
        self.headers.append(headers)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


READY = httpx.Response(200, json={"ready": True})
OLD = httpx.Response(404, json={"detail": "Not Found"})


def _case(store, *, capabilities=None, runner=None, wakes=False, features=COLLABORATION):
    """A room on leila's computer "Studio"; no *capabilities* means it isn't connected here."""
    conv = _folder_room(store)
    host = _host(ROOM_HOST, "leila")
    host.name = "Studio"
    app = _folder_app(store, [host])
    if capabilities is not None:
        connection = SimpleNamespace(hello=SimpleNamespace(capabilities=capabilities))
        app.state.host_registry = SimpleNamespace(get=lambda _: connection)
    service = RoomService(store, None, features=features)

    async def runner_for(session):
        return runner

    async def start_wake(app, room):
        return wakes

    service._runner = runner_for
    service._start_wake = start_wake
    return service, app, conv


def _add(service, app, conv):
    return asyncio.run(
        service.add(conv, "leila", "claude-native", agent_store=app.state.agent_store, app=app)
    )


def test_this_build_follows_the_servers_switch():
    assert CAP_ROOMS_BY_SERVER in HOST_CAPABILITIES


@pytest.mark.parametrize(
    ("capabilities", "answer"),
    [([], READY), (None, OLD), ([CAP_ROOMS_BY_SERVER], OLD)],
    ids=["older host", "older runner", "updated host, runner from before the update"],
)
def test_a_computer_too_old_is_named_before_an_agent_is_added(store, capabilities, answer):
    service, app, conv = _case(store, capabilities=capabilities, runner=_Runner(answer))
    with pytest.raises(ZofNeutralError) as refused:
        _add(service, app, conv)
    assert refused.value.message == UPDATE
    assert refused.value.code == ErrorCode.CONFLICT
    assert store.get_conversation(conv.id).labels == conv.labels


@pytest.mark.parametrize(
    ("runner", "wakes", "said"),
    [
        (None, True, WAKING),
        (None, False, NOT_CONNECTED),
        (_Runner(httpx.Response(500, json={"detail": "boom"})), False, UNREACHABLE),
    ],
    ids=["asleep", "offline", "broken"],
)
def test_a_computer_that_cannot_confirm_adds_nobody(store, runner, wakes, said):
    service, app, conv = _case(store, runner=runner, wakes=wakes)
    with pytest.raises(ZofNeutralError) as refused:
        _add(service, app, conv)
    assert refused.value.message == said
    assert isinstance(refused.value, RetryLater) is (said != NOT_CONNECTED)
    assert store.get_conversation(conv.id).labels == conv.labels


@pytest.mark.parametrize(
    ("capabilities", "runner"),
    [([CAP_ROOMS_BY_SERVER], None), (None, _Runner(READY))],
    ids=["updated host, runner asleep", "runner answers"],
)
def test_a_current_computer_is_confirmed(store, capabilities, runner):
    service, app, conv = _case(store, capabilities=capabilities, runner=runner)
    asyncio.run(confirm_computer(service, app, conv, "leila"))


def test_only_the_computers_owner_is_told_its_name(store):
    _, app, conv = _case(store, capabilities=[])
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(refuse_older_computer(app, conv, "theo"))
    assert refused.value.message == "Update Neutral on the room's computer to use rooms."


def test_the_switch_goes_with_each_room_step_and_only_those(store):
    runner = _Runner(httpx.Response(200, json={}))
    service, _, conv = _case(store, runner=runner)
    asyncio.run(service._runner_call(conv.id, "trial_merge_local", {}))
    asyncio.run(service._runner_call(conv.id, "snapshot", {}))
    assert runner.headers == [{ROOMS_ON_HEADER: "on"}, None]


def test_a_runner_blaming_its_own_setting_needs_an_update(store):
    refusal = httpx.Response(409, json={"error": "room_git", "detail": COLLABORATION_OFF})
    service, _, conv = _case(store, runner=_Runner(refusal))
    answer = asyncio.run(service._runner_call(conv.id, "combine_local", {}))
    assert answer["missing_step"] is True
    assert "turned off" not in answer["error"]


def test_a_room_hears_about_the_switch_once_each_time_it_goes_off(store):
    off, _, conv = _case(store, features=FeatureFlags())
    on = RoomService(store, None, features=COLLABORATION)
    member = RoomAgent("claude", "claude-native", "leila", "member", added_at=1)

    def told():
        texts = [
            item.data.content[0]["text"] for item in store.list_items(conv.id, type="message").data
        ]
        return sum(text.startswith("Rooms are turned off") for text in texts)

    def say(service):
        asyncio.run(say_switch(service, store.get_conversation(conv.id)))

    say(off)
    assert told() == 0  # A chat that never had agents isn't told.
    store.set_labels(conv.id, {member_label(member.key): encode_member(member)})
    say(on)
    assert ROOMS_OFF_LABEL not in store.get_conversation(conv.id).labels
    say(off)
    say(off)
    assert told() == 1
    say(on)
    say(off)
    assert told() == 2


def test_a_damaged_or_unreadable_setting_never_turns_rooms_on(monkeypatch, tmp_path):
    from zof_neutral.server import sharing_settings

    monkeypatch.setattr(sharing_settings, "resolve_data_dir", lambda: tmp_path)
    assert sharing_settings.rooms_enabled(COLLABORATION)
    assert not sharing_settings.rooms_enabled(FeatureFlags())
    (tmp_path / "rooms").write_text("maybe")
    assert not sharing_settings.rooms_enabled(COLLABORATION)
    (tmp_path / "rooms").unlink()
    (tmp_path / "rooms").mkdir()
    assert not sharing_settings.rooms_enabled(COLLABORATION)


def test_steps_waiting_when_rooms_go_off_do_not_start(store, monkeypatch):
    service, app, conv = _case(store)
    claude = RoomAgent("claude", "claude-native", "leila", "member", added_at=1)
    ran, on = [], [True]
    monkeypatch.setattr("zof_neutral.server.neutral_rooms.rooms_enabled", lambda flags: on[0])

    async def agent_turn(app, room, agent, text, actor, files=None):
        ran.append(text)
        on[0] = False  # An admin turns rooms off while this step runs.

    service.agent_turn = agent_turn
    turns = [Turn("agent", "claude", "first"), Turn("agent", "claude", "second")]
    asyncio.run(service._run(app, conv.id, turns, "leila", "source", None, [claude]))

    assert ran == ["first"]
    (said,) = [
        item.data.content[0]["text"] for item in store.list_items(conv.id, type="message").data
    ]
    assert said == "Claude Code's turn didn't run because rooms were turned off on this server."
