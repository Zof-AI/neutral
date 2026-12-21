"""Switching a plain chat's agent: a snapshot of its folder becomes the new agent's branch."""

import asyncio
from types import SimpleNamespace

import pytest

from tests.server.test_neutral_room_handoff import BRIEF, _app, _HandoffRoom
from tests.server.test_neutral_room_main_switch import ACCEPT_EDITS, _room
from tests.server.test_neutral_rooms import ROOM_HOST
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.neutral_room_handoff import HandoffTarget
from zof_neutral.server.neutral_room_mode import member_start
from zof_neutral.server.neutral_rooms import (
    MAIN_HANDED_LABEL,
    SNAPSHOT_LABEL,
    Turn,
    default_agent,
    member_label,
    plan_turns,
    room_members,
)
from zof_neutral.server.room_direct_writes import room_is_joining
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

SNAPSHOT = "d" * 40


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'chat-switch.db'}")


def _branched(payload):
    return {"branch": payload["branch"], "commit": payload["commit"], "created": True}


def _service(store, monkeypatch, answers=None, owner="theo"):
    service = _HandoffRoom(
        store,
        {"snapshot": {"commit": SNAPSHOT, "head": "a" * 40}, "branch_from": _branched}
        | (answers or {}),
    )
    monkeypatch.setattr(service, "owner", lambda room: owner)
    service.joined = []
    service.removed = []

    async def add(conv, actor, harness, model=None, *, name=None, agent_store=None, app=None):
        # The join itself (runner stopped, typing closed) has its own tests.
        agent = await asyncio.to_thread(
            service._add, conv, actor, harness, model, name=name, agent_store=agent_store
        )
        service.joined.append((actor, agent.key, has_members(store, conv.id)))
        return agent

    async def remove(app, conv, actor, key):
        service.removed.append((actor, key))
        store.delete_label(conv.id, member_label(key))

    monkeypatch.setattr(service, "add", add)
    monkeypatch.setattr(service, "remove", remove)
    return service


def has_members(store, room):
    return len(room_members(store.get_conversation(room).labels)) > 1


def _chat(store):
    conv, _, _, _ = _room(store, lane=False)
    # Its own runner reports, as after a real turn.
    store.set_background_work_running(conv.id, False)
    return store.get_conversation(conv.id)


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


def test_chat_switch_branches_the_new_agent_from_a_snapshot_of_the_folder(store, monkeypatch):
    conv = _chat(store)
    service = _service(store, monkeypatch)
    created: list = []
    agent = _switch(service, store, conv, created=created)
    branch = f"neutral/{conv.id}/codex-{SNAPSHOT[:12]}"
    # The folder's files, unsaved ones included, become the new agent's branch.
    assert [(session, step) for session, step, _ in service.calls] == [
        (conv.id, "snapshot"),
        (conv.id, "branch_from"),
    ]
    assert service.calls[1][2] == {"commit": SNAPSHOT, "branch": branch}
    ((adder, body),) = created
    assert adder == "theo"
    assert (body.git.branch_name, body.git.existing_branch) == (branch, True)
    assert body.git.existing_worktree is False
    assert (agent.key, agent.session_id is not None) == ("codex", True)
    assert service.joined == [("theo", "codex", False)]
    assert service.runs == [("theo", [Turn("agent", "codex", BRIEF)], ["codex"])]
    assert service.posted == ["theo switched this room's agent from Claude Code to Codex."]


def test_chat_switch_never_credits_the_chats_edits_to_the_new_agent(store, monkeypatch):
    conv = _chat(store)
    agent = _switch(_service(store, monkeypatch), store, conv)
    assert store.get_labels(agent.session_id, (SNAPSHOT_LABEL,)) == {SNAPSHOT_LABEL: SNAPSHOT}


def test_chat_switch_sends_untagged_messages_to_the_new_agent(store, monkeypatch):
    conv = _chat(store)
    _switch(_service(store, monkeypatch), store, conv)
    now = store.get_conversation(conv.id)
    assert now.labels[MAIN_HANDED_LABEL] == "codex"
    default = default_agent(now, "theo", main_lane=True)
    assert default.idle is True
    assert plan_turns("Add a test.", default, room_members(now.labels), main_lane=True) == [
        Turn("agent", "codex", "Add a test.")
    ]


def test_only_the_chat_owner_may_switch_its_agent(store, monkeypatch):
    conv = _chat(store)
    service = _service(store, monkeypatch, owner="mina")
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, conv)
    assert refused.value.code == ErrorCode.FORBIDDEN
    assert (service.calls, service.joined) == ([], [])


def test_chat_switch_refused_while_its_agent_works(store, monkeypatch):
    conv = _chat(store)
    service = _service(store, monkeypatch)
    service._working[(conv.id, "claude")] = 1
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, conv)
    assert refused.value.message == "Claude Code is working on a turn. Handing off would stop it."
    assert (service.calls, service.joined) == ([], [])


@pytest.mark.parametrize(
    "launch_args",
    [ACCEPT_EDITS, ["--permission-mode", "bypassPermissions"], ["--permission-mode", "plan"]],
)
def test_chat_switch_never_starts_the_new_agent_looser_than_the_chat(
    store, monkeypatch, launch_args
):
    conv, _, _, _ = _room(store, lane=False, launch_args=launch_args)
    store.set_background_work_running(conv.id, False)
    conv = store.get_conversation(conv.id)
    created: list = []
    _switch(_service(store, monkeypatch), store, conv, created=created)
    ((_, body),) = created
    assert body.terminal_launch_args == member_start(conv, "codex-native")[0]


def test_chat_switch_refuses_an_unknown_agent_before_anything_runs(store, monkeypatch):
    conv = _chat(store)
    service = _service(store, monkeypatch)
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, conv, target=HandoffTarget("nobody-native"))
    assert refused.value.code == ErrorCode.INVALID_INPUT
    assert (service.calls, service.joined) == ([], [])
    assert MAIN_HANDED_LABEL not in store.get_conversation(conv.id).labels


def test_chat_switch_refuses_a_model_it_cannot_confirm(store, monkeypatch):
    conv = _chat(store)
    service = _service(store, monkeypatch)
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, conv, target=HandoffTarget("codex-native", model="x-9"))
    assert "x-9" in refused.value.message
    assert (service.calls, service.joined) == ([], [])


@pytest.mark.parametrize(
    "answers",
    [
        {"snapshot": {"error": "git failed"}},
        {"snapshot": {"commit": SNAPSHOT}, "branch_from": {"error": "branch exists"}},
    ],
    ids=["snapshot", "branch"],
)
def test_a_failed_chat_switch_takes_the_new_agent_back(store, monkeypatch, answers):
    conv = _chat(store)
    service = _service(store, monkeypatch, answers)
    created: list = []
    with pytest.raises(ZofNeutralError):
        _switch(service, store, conv, created=created)
    labels = store.get_conversation(conv.id).labels
    assert MAIN_HANDED_LABEL not in labels
    assert member_label("codex") not in labels
    assert service.removed == [("theo", "codex")]
    assert created == []


def test_chat_switch_stays_on_the_chats_computer(store, monkeypatch):
    conv = _chat(store)
    service = _service(store, monkeypatch)
    with pytest.raises(ZofNeutralError) as refused:
        _switch(service, store, conv, target=HandoffTarget("codex-native", host_id="elsewhere"))
    assert refused.value.code == ErrorCode.CONFLICT
    assert (service.calls, service.joined) == ([], [])
    assert conv.host_id == ROOM_HOST


def test_input_waits_and_routing_holds_until_the_new_agent_has_started(store, monkeypatch):
    conv = _chat(store)
    seen = []

    def snapshot(payload):
        labels = store.get_conversation(conv.id).labels
        seen.append((room_is_joining(conv.id), MAIN_HANDED_LABEL in labels))
        return {"commit": SNAPSHOT, "head": "a" * 40}

    service = _service(store, monkeypatch, {"snapshot": snapshot})
    _switch(service, store, conv)
    # A message sent meanwhile gets "try again" and never starts the new agent early.
    assert seen == [(True, False)]
    assert room_is_joining(conv.id) is False
    assert store.get_conversation(conv.id).labels[MAIN_HANDED_LABEL] == "codex"


def test_a_second_switch_while_one_runs_is_refused(store, monkeypatch):
    conv = _chat(store)
    service = _service(store, monkeypatch)
    app = _app(store, [])
    plain = service._runner_call
    second: list[BaseException] = []

    async def runner_call(session, step, payload):
        if step == "snapshot" and not second:
            try:
                await service.start_handoff(
                    SimpleNamespace(app=app),
                    conv,
                    "claude",
                    HandoffTarget("codex-native"),
                    BRIEF,
                    "theo",
                )
            except ZofNeutralError as exc:
                second.append(exc)
        return await plain(session, step, payload)

    monkeypatch.setattr(service, "_runner_call", runner_call)
    _switch(service, store, conv, app=app)
    (refused,) = second
    assert refused.code == ErrorCode.CONFLICT
    assert refused.message == "A switch is already under way in this chat."
    # One agent joined and started: a double click never spends twice.
    assert [key for _, key, _ in service.joined] == ["codex"]
    assert len(app_created(store, conv.id)) == 1


def app_created(store, room):
    return [a for a in room_members(store.get_conversation(room).labels) if a.session_id]


def test_a_retry_after_a_failed_chat_switch_gets_a_fresh_branch(store, monkeypatch):
    conv = _chat(store)
    made: set[str] = set()
    snapshots = iter(["e" * 40, "f" * 40])

    def branch_from(payload):
        if payload["branch"] in made:
            return {"error": "A branch with that name already exists. Pick another name."}
        made.add(payload["branch"])
        return _branched(payload)

    service = _service(
        store,
        monkeypatch,
        {"snapshot": lambda payload: {"commit": next(snapshots)}, "branch_from": branch_from},
    )
    plain = service._create_member
    failures = [ZofNeutralError("Agents can't be started here.", code=ErrorCode.CONFLICT)]

    async def create_member(*args, **kwargs):
        if failures:
            raise failures.pop()
        return await plain(*args, **kwargs)

    monkeypatch.setattr(service, "_create_member", create_member)
    with pytest.raises(ZofNeutralError):
        _switch(service, store, conv)
    agent = _switch(service, store, store.get_conversation(conv.id))
    assert agent.key == "codex"
    assert made == {f"neutral/{conv.id}/codex-{'e' * 12}", f"neutral/{conv.id}/codex-{'f' * 12}"}
