"""Switching the room's own agent in place: the same hand-off, with its main lane as the source."""

import asyncio
from types import SimpleNamespace

import pytest

from tests.server.test_neutral_room_handoff import BRIEF, CHECKPOINT, _app, _HandoffRoom, _say
from tests.server.test_neutral_rooms import ROOM_HOST
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES
from zof_neutral.server.neutral_room_handoff import HandoffTarget, handoff_draft, handoff_models
from zof_neutral.server.neutral_room_mode import member_mode, member_start, room_mode
from zof_neutral.server.neutral_rooms import (
    HANDED_OFF_LABEL,
    MAIN_HANDED_LABEL,
    MAIN_LABEL,
    MEMBER_KEY_LABEL,
    MEMBER_ROOM_LABEL,
    RoomService,
    Turn,
    default_agent,
    plan_turns,
    room_members,
    untagged_target,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

ACCEPT_EDITS = ["--permission-mode", "acceptEdits"]


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'switch.db'}")


def _room(store, *, lane=True, launch_args=ACCEPT_EDITS):
    """A Claude Code room owned by theo whose own agent works in its main lane."""
    from zof_neutral.harness_plugins import CLAUDE_NATIVE_CODING_AGENT

    room = store.create_conversation(
        title="Payment retries",
        host_id=ROOM_HOST,
        workspace="/work/shop",
        terminal_launch_args=launch_args,
    ).id
    store.set_labels(room, dict(CLAUDE_NATIVE_CODING_AGENT.presentation_labels))
    branch = f"neutral/{room}/claude"
    worktree = f"/work/shop-worktrees/{branch}"
    session = None
    if lane:
        session = store.create_conversation(
            title="Claude Code in Payment retries",
            host_id=ROOM_HOST,
            workspace=worktree,
            git_branch=branch,
        ).id
        store.set_labels(session, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
        store.set_background_work_running(session, False)
        store.set_labels(room, {MAIN_LABEL: session})
    return store.get_conversation(room), session, worktree, branch


def _service(store, monkeypatch, answers=None, owner="theo"):
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT, **(answers or {})})
    monkeypatch.setattr(service, "owner", lambda room: owner)
    return service


def _switch(service, store, conv, actor="theo", *, target=None, created=None, app=None):
    made = [] if created is None else created
    app = app or _app(store, made)

    async def scenario():
        agent = await service.start_handoff(
            SimpleNamespace(app=app),
            conv,
            "claude",
            target or HandoffTarget("codex-native"),
            BRIEF,
            actor,
        )
        await asyncio.gather(*list(service._tasks))
        return agent

    return asyncio.run(scenario())


def _labels(store, room):
    return store.get_conversation(room).labels


def test_switch_main_keeps_branch_and_files(store, monkeypatch):
    conv, lane, worktree, branch = _room(store)
    service = _service(store, monkeypatch)
    created: list = []
    agent = _switch(service, store, conv, created=created)
    assert service.calls[0] == (lane, "checkpoint", {"message": "handoff checkpoint"})
    ((adder, body),) = created
    assert adder == "theo"
    assert (body.host_id, body.workspace) == (ROOM_HOST, worktree)
    assert (body.git.branch_name, body.git.existing_worktree) == (branch, True)
    assert (agent.key, agent.harness, agent.added_by) == ("codex", "codex-native", "theo")
    assert service.runs == [("theo", [Turn("agent", "codex", BRIEF)], ["codex"])]
    assert service.posted == ["theo switched this room's agent from Claude Code to Codex."]


def test_switch_main_moves_untagged_messages_to_new_kind(store, monkeypatch):
    conv, _, _, _ = _room(store)
    _switch(_service(store, monkeypatch), store, conv)
    now = store.get_conversation(conv.id)
    assert now.labels[MAIN_HANDED_LABEL] == "codex"
    default = default_agent(now, "theo", main_lane=True)
    members = room_members(now.labels)
    assert untagged_target(default, members) == "codex"
    assert plan_turns("Add a retry test.", default, members, main_lane=True) == [
        Turn("agent", "codex", "Add a retry test.")
    ]


def test_old_main_idle_and_askable(store, monkeypatch):
    conv, lane, _, _ = _room(store)
    service = _service(store, monkeypatch)
    _switch(service, store, conv)
    listed = service.members(store.get_conversation(conv.id), "theo")["agents"]
    assert [(a["key"], a["default"], a["idle"], a["handed_to"]) for a in listed] == [
        ("claude", True, True, "codex"),
        ("codex", False, False, None),
    ]
    # Kept, closed to writes, and still opened from the room by its owner.
    assert store.get_conversation(lane).archived is False
    assert _labels(store, lane)[HANDED_OFF_LABEL] == "Codex"
    assert listed[0]["session_id"] == lane
    # Tagged by name, it says who has its work now; nothing runs in its copy.
    turned: list[str] = []

    async def agent_turn(app, room, agent, text, actor, files=None):
        turned.append(agent.key)

    service.agent_turn = agent_turn  # type: ignore[method-assign]
    service.posted.clear()
    now = store.get_conversation(conv.id)
    default = default_agent(now, "theo", main_lane=True)
    turns = [Turn("agent", "claude", "@Claude Code, why this retry?")]
    asyncio.run(
        RoomService._run(
            service, None, conv.id, turns, "theo", "src", default, room_members(now.labels)
        )
    )
    assert turned == []
    assert service.posted == ["Claude Code handed its work to Codex. Tag Codex instead."]


def test_switch_main_refused_while_working(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch)
    service._working[(conv.id, "claude")] = 1
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, conv, created=created)
    assert refused.value.message == "Claude Code is working on a turn. Handing off would stop it."
    assert (created, service.calls) == ([], [])
    assert MAIN_HANDED_LABEL not in _labels(store, conv.id)


def test_only_the_room_owner_may_switch_its_agent(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch, owner="mina")
    for start in (
        lambda: _switch(service, store, conv, actor="theo"),
        lambda: asyncio.run(handoff_draft(service, None, conv, "claude", "theo")),
    ):
        with pytest.raises(ZofNeutralError) as refused:
            start()
        assert refused.value.code == ErrorCode.FORBIDDEN
        assert refused.value.message == "Only mina, who owns this room, can switch its agent."
    assert service.calls == []


@pytest.mark.parametrize(
    "launch_args",
    [ACCEPT_EDITS, ["--permission-mode", "bypassPermissions"], ["--permission-mode", "plan"]],
)
def test_switch_never_starts_the_new_agent_looser_than_the_room(store, monkeypatch, launch_args):
    conv, _, _, _ = _room(store, launch_args=launch_args)
    created: list = []
    _switch(_service(store, monkeypatch), store, conv, created=created)
    ((_, body),) = created
    # The mode a teammate's Codex would get in this room; never the room's own flags.
    expected, _ = member_start(conv, "codex-native")
    assert body.terminal_launch_args == expected
    assert member_mode(room_mode(conv), "codex-native") not in APPROVAL_SKIPPING_PERMISSION_MODES


def test_switch_refuses_an_unknown_agent(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch)
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, conv, target=HandoffTarget("nobody-native"))
    assert refused.value.code == ErrorCode.INVALID_INPUT
    assert service.calls == []
    assert MAIN_HANDED_LABEL not in _labels(store, conv.id)


def _host_offers(monkeypatch, store, answer, created=None):
    async def ask(**kwargs):
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr("zof_neutral.server.neutral_room_handoff.request_host_model_options", ask)
    app = _app(store, [] if created is None else created)
    app.state.host_registry = SimpleNamespace(get=lambda host: SimpleNamespace(host_id=host))
    return app


@pytest.mark.parametrize(
    "answer",
    [
        {"status": "ok", "models": [{"id": "gpt-5.2"}], "routable_models": []},
        {"status": "error", "error": "no catalog"},
        TimeoutError(),
        None,
    ],
    ids=["not offered", "host error", "timeout", "offline"],
)
def test_switch_refuses_a_model_it_cannot_confirm(store, monkeypatch, answer):
    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch)
    app = _host_offers(monkeypatch, store, answer if answer is not None else {})
    if answer is None:
        app.state.host_registry = None
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, conv, app=app, target=HandoffTarget("codex-native", model="x-9"))
    assert "x-9" in refused.value.message
    assert service.calls == []


def test_switch_takes_a_model_the_rooms_computer_offers(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch)
    created: list = []
    offer = {"status": "ok", "models": [{"id": "gpt-5.2"}], "routable_models": ["gpt-5.2-mini"]}
    app = _host_offers(monkeypatch, store, offer, created)
    target = HandoffTarget("codex-native", model="gpt-5.2-mini")
    agent = _switch(service, store, conv, app=app, target=target)
    assert agent.model == created[0][1].model_override == "gpt-5.2-mini"


def test_a_failed_switch_gives_the_room_its_agent_back(store, monkeypatch):
    conv, lane, _, _ = _room(store)
    service = _service(store, monkeypatch)

    async def broken(*args, **kwargs):
        raise ZofNeutralError("Agents can't be started here.", code=ErrorCode.CONFLICT)

    monkeypatch.setattr(service, "_create_member", broken)
    with pytest.raises(ZofNeutralError):
        _switch(service, store, conv)
    assert MAIN_HANDED_LABEL not in _labels(store, conv.id)
    assert HANDED_OFF_LABEL not in _labels(store, lane)
    assert default_agent(store.get_conversation(conv.id), "theo", main_lane=True).idle is False


def test_switch_twice_is_refused(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch)
    _switch(service, store, conv)
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, store.get_conversation(conv.id))
    assert refused.value.message == "Claude Code already handed its work to Codex."


def test_an_unreadable_switch_label_never_reopens_the_old_agent(store, monkeypatch):
    conv, _, _, _ = _room(store)
    store.set_labels(conv.id, {MAIN_HANDED_LABEL: "gone"})
    now = store.get_conversation(conv.id)
    default = default_agent(now, "theo", main_lane=True)
    assert default.idle is True
    # No such agent: the message goes nowhere new, and the room says who to tag instead.
    assert untagged_target(default, room_members(now.labels)) == "claude"


def test_switch_brief_quotes_the_untagged_messages_its_agent_took(store, monkeypatch):
    conv, lane, _, _ = _room(store)
    _say(store, conv.id, "user", "Add payment retries.", by="leila")
    _say(store, conv.id, "user", "@Zof is this safe?", by="leila")
    _say(store, lane, "assistant", "Added retries in payments.py.", agent="claude")
    service = _service(
        store,
        monkeypatch,
        {"snapshot": {"commit": "c" * 40, "head": "a" * 40, "base": "c" * 40}},
    )
    brief = asyncio.run(handoff_draft(service, None, conv, "claude", "theo"))["brief"]
    assert "> leila: Add payment retries." in brief
    assert "is this safe" not in brief
    assert "> Added retries in payments.py." in brief


def test_the_dialog_lists_only_models_the_rooms_computer_confirms(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch)
    offer = {
        "status": "ok",
        "models": [{"id": "gpt-5.2", "displayName": "GPT-5.2"}, {"id": 7}, "junk"],
        "routable_models": ["gpt-5.2-mini"],
    }
    app = _host_offers(monkeypatch, store, offer)
    listed = asyncio.run(handoff_models(service, app, conv, "claude", "theo", "codex-native"))
    assert listed == [
        {"id": "gpt-5.2", "name": "GPT-5.2"},
        {"id": "gpt-5.2-mini", "name": "gpt-5.2-mini"},
    ]


def test_the_dialog_lists_a_model_with_an_alias_once_and_takes_either_name(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch)
    offer = {
        "status": "ok",
        "models": [
            {"id": "opus", "model": "claude-opus-5", "displayName": "Opus"},
            {"id": "sonnet", "model": "claude-sonnet-5", "displayName": "Sonnet"},
        ],
        "routable_models": ["claude-opus-5"],
    }
    created: list = []
    app = _host_offers(monkeypatch, store, offer, created)
    listed = asyncio.run(handoff_models(service, app, conv, "claude", "theo", "claude-native"))
    assert listed == [{"id": "opus", "name": "Opus"}, {"id": "sonnet", "name": "Sonnet"}]
    target = HandoffTarget("codex-native", model="claude-sonnet-5")
    agent = _switch(service, store, conv, app=app, target=target)
    assert agent.model == "claude-sonnet-5"


def test_the_model_list_is_for_who_may_switch_and_refuses_what_it_cannot_confirm(
    store, monkeypatch
):
    conv, _, _, _ = _room(store)
    app = _host_offers(monkeypatch, store, {"status": "error"})
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(
            handoff_models(
                _service(store, monkeypatch), app, conv, "claude", "theo", "codex-native"
            )
        )
    assert refused.value.code == ErrorCode.CONFLICT
    with pytest.raises(ZofNeutralError) as denied:
        asyncio.run(
            handoff_models(
                _service(store, monkeypatch, owner="mina"),
                app,
                conv,
                "claude",
                "theo",
                "codex-native",
            )
        )
    assert denied.value.code == ErrorCode.FORBIDDEN


def test_a_hand_off_to_another_computer_checks_the_model_there(store, monkeypatch):
    from tests.server.test_neutral_rooms import OTHER_HOST, _host

    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch)
    app = _host_offers(monkeypatch, store, {"status": "ok", "models": [], "routable_models": []})
    asked: list[str] = []
    app.state.host_registry = SimpleNamespace(get=lambda host: asked.append(host) or object())
    # theo's own second computer.
    hosts = _app(store, [], [_host(ROOM_HOST, "theo"), _host(OTHER_HOST, "theo")])
    app.state.host_store = hosts.state.host_store
    target = HandoffTarget("codex-native", model="x-9", host_id=OTHER_HOST)
    with pytest.raises(ZofNeutralError):
        _switch(service, store, conv, app=app, target=target)
    assert asked == [OTHER_HOST]


@pytest.mark.parametrize(
    "state",
    [
        {"status": "ok", "models": [{"id": "x-9"}], "routable_models": []},
        {"status": "ok", "models": [], "routable_models": []},
        None,
    ],
    ids=["online with the model", "online without it", "offline"],
)
def test_another_persons_computer_gets_one_refusal_whatever_its_state(store, monkeypatch, state):
    from tests.server.test_neutral_rooms import OTHER_HOST, _host

    conv, _, _, _ = _room(store)
    service = _service(store, monkeypatch)
    app = _host_offers(monkeypatch, store, state or {})
    asked: list[str] = []
    online = state is not None
    app.state.host_registry = SimpleNamespace(
        get=lambda host: asked.append(host) or (object() if online else None)
    )
    hosts = {ROOM_HOST: _host(ROOM_HOST, "theo"), OTHER_HOST: _host(OTHER_HOST, "mina")}
    app.state.host_store = SimpleNamespace(
        get_host=hosts.get,
        list_hosts=lambda user: [h for h in hosts.values() if h.user_id == user],
    )
    target = HandoffTarget("codex-native", model="x-9", host_id=OTHER_HOST)
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, conv, app=app, target=target)
    # Nothing about mina's computer is asked or told.
    assert (refused.value.code, refused.value.message) == (
        ErrorCode.NOT_FOUND,
        "That computer isn't one of yours.",
    )
    assert asked == []
    assert service.calls == []
