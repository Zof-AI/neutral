"""Handing an agent's work to another agent: a person's Start, a checkpoint, the same branch."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from tests.server.test_neutral_rooms import OTHER_HOST, ROOM_HOST, _host, _registered
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.neutral_room_brief import estimate_tokens
from zof_neutral.server.neutral_room_folder import RetryLater
from zof_neutral.server.neutral_room_handoff import (
    HANDOFF_NEEDS_REMOTE,
    HandoffTarget,
    handoff_draft,
)
from zof_neutral.server.neutral_rooms import (
    HANDED_OFF_LABEL,
    MEMBER_KEY_LABEL,
    MEMBER_ROOM_LABEL,
    SNAPSHOT_LABEL,
    RoomAgent,
    RoomService,
    Turn,
    encode_member,
    member_label,
    room_members,
)
from zof_neutral.server.room_direct_writes import handed_off_sentence, room_closed_to_direct_writes
from zof_neutral.server.schemas import SessionEventInput
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.stores.entities.conversation import ResourceEventData

COMMIT = "c" * 40
HEAD = "a" * 40
BASE = "b" * 40
CHECKPOINT = {"commit": COMMIT, "created": True}
BRIEF = "Hand-off brief\nKeep the retries idempotent."


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'handoff.db'}")


class _Terminals:
    """A runner's terminal resources: listed, then each closed by its own DELETE."""

    def __init__(self, ids=(), *, delete_status=200, offline=False):
        self.ids = list(ids)
        self.delete_status = delete_status
        self.offline = offline
        self.deleted: list[str] = []

    async def get(self, path, params=None, timeout=None):
        if self.offline:
            raise ConnectionError("runner gone")
        data = [{"id": terminal, "type": "terminal"} for terminal in self.ids]
        return httpx.Response(200, json={"object": "list", "data": data, "has_more": False})

    async def delete(self, path, timeout=None):
        self.deleted.append(path.rsplit("/", 1)[1])
        return httpx.Response(self.delete_status, json={"deleted": True})


class _HandoffRoom(RoomService):
    """A collaboration room whose runner answers each step from *answers*."""

    def __init__(self, store, answers=None):
        super().__init__(
            store, None, features=FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
        )
        self.answers = dict(answers or {})
        self.calls: list[tuple[str, str, dict]] = []
        self.posted: list[str] = []
        self.runs: list[tuple[str, list[Turn], list[str]]] = []
        self.terminals = _Terminals()

    async def _runner(self, session):
        return self.terminals

    async def _runner_call(self, session, step, payload):
        self.calls.append((session, step, payload))
        answer = self.answers.get(step, {})
        return answer(payload) if callable(answer) else answer

    async def post_zof(self, room, text):  # type: ignore[override]
        self.posted.append(text)
        return SimpleNamespace(id="notice")

    async def _run(self, app, room, turns, actor, source, default, members, files=None):
        self.runs.append((actor, turns, [member.key for member in members]))


def _app(store, created, hosts=None, *, stop_fails=False):
    async def create(request, adder, body):
        created.append((adder, body))
        return store.create_conversation(
            title=body.title, host_id=body.host_id, workspace=body.workspace
        )

    hosts = hosts or [_host(ROOM_HOST, "theo")]
    by_id = {host.host_id: host for host in hosts}
    stops: list[tuple[str, str, str]] = []

    async def dispatch(context, session, event):
        if stop_fails:
            raise RuntimeError("runner gone")
        stops.append((context.user_id, session, event.type))
        return {"queued": False}

    return SimpleNamespace(
        stops=stops,
        state=SimpleNamespace(
            # No startup queue, as on a server without managed sandboxes.
            startup_inputs=None,
            post_session_event=dispatch,
            agent_store=_registered("claude-native", "codex-native"),
            host_store=SimpleNamespace(
                get_host=by_id.get,
                list_hosts=lambda user: [host for host in hosts if host.user_id == user],
            ),
            session_create=create,
            host_registry=None,
            tunnel_registry=None,
        ),
    )


def _room(store, *, reported: bool | None = False):
    """A Codex room where theo's Claude Code worked in its own worktree on the room's host."""
    from zof_neutral.harness_plugins import CODEX_NATIVE_CODING_AGENT

    room = store.create_conversation(
        title="Payment retries", host_id=ROOM_HOST, workspace="/work/shop"
    ).id
    store.set_labels(room, dict(CODEX_NATIVE_CODING_AGENT.presentation_labels))
    branch = f"neutral/{room}/claude"
    worktree = f"/work/shop-worktrees/{branch}"
    session = store.create_conversation(
        title="Claude Code in Payment retries",
        host_id=ROOM_HOST,
        workspace=worktree,
        git_branch=branch,
    ).id
    store.set_labels(session, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    if reported is not None:
        # As after a real turn: its runner said whether something runs in the background.
        store.set_background_work_running(session, reported)
    member = RoomAgent("claude", "claude-native", "theo", session, added_at=1)
    store.set_labels(room, {member_label("claude"): encode_member(member)})
    return store.get_conversation(room), member, worktree, branch


def _start(
    service,
    store,
    conv,
    actor="theo",
    *,
    brief=BRIEF,
    host_id=None,
    created=None,
    app=None,
    stop_background=False,
    stop_turn=False,
):
    made = [] if created is None else created
    app = app or _app(store, made, [_host(ROOM_HOST, "theo"), _host(OTHER_HOST, "theo")])

    async def scenario():
        agent = await service.start_handoff(
            SimpleNamespace(app=app),
            conv,
            "claude",
            HandoffTarget("codex-native", host_id=host_id),
            brief,
            actor,
            stop_background=stop_background,
            stop_turn=stop_turn,
        )
        await asyncio.gather(*list(service._tasks))
        return agent

    return asyncio.run(scenario())


def _member(store, room, key):
    conv = store.get_conversation(room)
    return next(agent for agent in room_members(conv.labels) if agent.key == key)


def test_handoff_same_host_binds_existing_worktree(store):
    conv, member, worktree, branch = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    created: list = []
    agent = _start(service, store, conv, created=created)
    # The checkpoint comes first, on the source agent's own copy.
    assert service.calls[0] == (member.session_id, "checkpoint", {"message": "handoff checkpoint"})
    ((adder, body),) = created
    assert adder == "theo"
    assert (body.host_id, body.workspace) == (ROOM_HOST, worktree)
    assert body.git.existing_worktree is True
    assert body.git.branch_name == branch
    assert body.git.base_branch is None
    assert (agent.key, agent.harness, agent.added_by) == ("codex-2", "codex-native", "theo")


def test_handoff_sends_the_brief_as_the_first_turn(store):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    agent = _start(service, store, conv)
    assert service.runs == [("theo", [Turn("agent", agent.key, BRIEF)], [agent.key])]
    assert service.posted == ["theo handed Claude Code's work to Codex 2."]


def test_the_successors_first_card_counts_only_its_own_edits(store):
    """Its first turn diffs from the handed-off work, not from the branch's start."""
    conv, _, _, _ = _room(store)
    agent = _start(_HandoffRoom(store, {"checkpoint": CHECKPOINT}), store, conv)
    assert store.get_labels(agent.session_id, (SNAPSHOT_LABEL,)) == {SNAPSHOT_LABEL: COMMIT}


def test_handoff_marks_source_idle_not_removed(store):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    agent = _start(service, store, conv)
    source = _member(store, conv.id, "claude")
    assert (source.idle, source.handed_to, source.session_id) == (
        True,
        agent.key,
        member.session_id,
    )
    assert store.get_conversation(member.session_id).archived is False
    listed = service.members(store.get_conversation(conv.id), "theo")["agents"]
    assert [(a["key"], a["idle"]) for a in listed] == [
        ("codex", False),
        ("claude", True),
        ("codex-2", False),
    ]


WORKING = "Claude Code is working on a turn. Handing off would stop it."


def test_handoff_asks_while_working(store):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    service._working[(conv.id, "claude")] = 1
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created)
    assert (refused.value.code, refused.value.message) == ("agent_working", WORKING)
    assert service.calls == [] and created == []


def _turn_ends_on_interrupt(service, conv, app):
    dispatch = app.state.post_session_event

    async def interrupt(context, session, event):
        if event.type == "interrupt":
            service._working.pop((conv.id, "claude"), None)
        return await dispatch(context, session, event)

    app.state.post_session_event = interrupt


def test_handoff_stops_the_turn_once_the_person_chose_to(store, monkeypatch):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    monkeypatch.setattr(service, "_genuine", _genuine)
    service._working[(conv.id, "claude")] = 1
    app = _app(store, [])
    _turn_ends_on_interrupt(service, conv, app)
    _start(service, store, conv, app=app, stop_turn=True)
    assert app.stops[0] == ("theo", member.session_id, "interrupt")
    # The checkpoint runs only after the turn ended.
    assert service.calls[0][1] == "checkpoint"
    assert _member(store, conv.id, "claude").idle is True


def test_a_turn_that_doesnt_end_refuses_the_handoff(store, monkeypatch):
    from zof_neutral.server import neutral_room_handoff

    monkeypatch.setattr(neutral_room_handoff, "_TURN_STOP_S", 0.05)
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    monkeypatch.setattr(service, "_genuine", _genuine)
    service._working[(conv.id, "claude")] = 1
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created, app=_app(store, created), stop_turn=True)
    assert refused.value.message == (
        "Claude Code didn't stop its turn, so nothing was handed off. Try again."
    )
    assert service.calls == [] and created == []


async def _genuine(room, agent):
    return True


def test_handoff_stops_when_checkpoint_fails(store):
    conv, _, _, _ = _room(store)
    reason = "Zof couldn't save the agent's work as a commit. Try again."
    service = _HandoffRoom(store, {"checkpoint": {"error": reason, "refused": True}})
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created)
    assert refused.value.code == "conflict"
    assert (
        refused.value.message
        == f"Couldn't save Claude Code's work, so nothing was handed off. {reason}"
    )
    assert created == [] and service.runs == []
    assert _member(store, conv.id, "claude").idle is False


def test_handoff_stops_on_an_older_runner(store):
    conv, _, _, _ = _room(store)
    older = {
        "error": "The agent's computer couldn't do this.",
        "missing_step": True,
        "status": 404,
    }
    service = _HandoffRoom(store, {"checkpoint": older})
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created)
    assert refused.value.code == "conflict"
    assert "couldn't" in refused.value.message and "Update" in refused.value.message
    assert created == [] and _member(store, conv.id, "claude").idle is False


def test_handoff_answers_retry_later_while_the_source_wakes(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": None})

    async def waking(app, session):
        return True

    monkeypatch.setattr(service, "_start_wake", waking)
    with pytest.raises(RetryLater) as later:
        _start(service, store, conv)
    assert later.value.retry_after > 0
    assert _member(store, conv.id, "claude").idle is False


def test_handoff_refused_while_the_source_computer_is_offline(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": None})

    async def offline(app, session):
        return False

    monkeypatch.setattr(service, "_start_wake", offline)
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created)
    assert refused.value.code == "conflict"
    assert refused.value.message == (
        "Claude Code's computer isn't connected, so its work can't be handed off. "
        "Start it, then try again."
    )
    assert created == []


def test_handoff_other_host_without_remote_refused(store):
    conv, member, _, branch = _room(store)
    service = _HandoffRoom(
        store, {"checkpoint": CHECKPOINT, "push_branch": {"pushed": False, "reason": "no_remote"}}
    )
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, host_id=OTHER_HOST, created=created)
    assert refused.value.code == "conflict"
    assert (
        refused.value.message
        == HANDOFF_NEEDS_REMOTE
        == (
            "Hand off to another computer needs a remote. Turn on sharing through the remote, "
            "or pick this computer."
        )
    )
    assert [step for _, step, _ in service.calls] == ["checkpoint", "push_branch"]
    assert service.calls[1] == (member.session_id, "push_branch", {"branch": branch})
    assert created == [] and _member(store, conv.id, "claude").idle is False


def test_handoff_other_host_refuses_a_branch_with_a_secret_commit(store):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(
        store, {"checkpoint": CHECKPOINT, "push_branch": {"pushed": False, "reason": "secrets"}}
    )
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, host_id=OTHER_HOST, created=created)
    assert refused.value.code == "conflict"
    assert refused.value.message == (
        "Couldn't push Claude Code's work to the remote, so nothing was handed off. Its "
        "branch has a commit that changes a file that looks like a secret (such as .env). "
        "Take that commit off the branch, then try again."
    )
    assert created == [] and _member(store, conv.id, "claude").idle is False


def test_handoff_other_host_pushes_then_refuses_until_that_computer_has_a_copy(store):
    # The other computer has no copy of the room's folder to fetch into yet, so nothing
    # starts there; the pushed branch keeps the work safe on the remote.
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(
        store, {"checkpoint": CHECKPOINT, "push_branch": {"pushed": True, "reason": None}}
    )
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, host_id=OTHER_HOST, created=created)
    assert refused.value.code == "conflict"
    assert "this computer" in refused.value.message
    assert created == [] and _member(store, conv.id, "claude").idle is False


ONLY_ADDER = "Only theo, who added this agent, can hand off its work."


def test_handoff_only_the_adder(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    # The room's owner is refused too: the successor runs and spends as the adder.
    monkeypatch.setattr(service, "owner", lambda room: "mina")
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, actor="mina")
    assert refused.value.code == "forbidden"
    assert refused.value.message == ONLY_ADDER
    assert service.calls == []


def test_successor_is_added_by_the_source_adder(store):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    agent = _start(service, store, conv)
    assert agent.added_by == member.added_by == _member(store, conv.id, agent.key).added_by


def _app_state(on=True):
    flags = frozenset({Feature.ROOM_COLLABORATION}) if on else frozenset()
    return SimpleNamespace(feature_flags=FeatureFlags(flags))


def test_handoff_closes_the_source_session_to_direct_writes(store):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    _start(service, store, conv)
    labels = store.get_conversation(member.session_id).labels
    assert labels[HANDED_OFF_LABEL] == "Codex 2"
    assert room_closed_to_direct_writes(_app_state(), labels) is True
    assert handed_off_sentence(labels) == (
        "This agent handed its work to Codex 2. Tag Codex 2 in the room instead."
    )


@pytest.mark.parametrize("value", ["", "x" * 300, "bad\nname"])
def test_an_unreadable_handed_off_label_still_closes_the_session(value):
    labels = {MEMBER_ROOM_LABEL: "room", MEMBER_KEY_LABEL: "claude", HANDED_OFF_LABEL: value}
    assert room_closed_to_direct_writes(_app_state(), labels) is True
    assert handed_off_sentence(labels) == (
        "This agent handed its work to another agent. Tag that agent in the room instead."
    )


def test_a_member_session_stays_open_until_it_hands_off_and_with_the_flag_off():
    member = {MEMBER_ROOM_LABEL: "room", MEMBER_KEY_LABEL: "claude"}
    assert room_closed_to_direct_writes(_app_state(), member) is False
    handed = {**member, HANDED_OFF_LABEL: "Codex 2"}
    assert room_closed_to_direct_writes(_app_state(on=False), handed) is False


def test_a_failed_successor_start_reopens_the_source(store, monkeypatch):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})

    async def broken(*args, **kwargs):
        raise ZofNeutralError("Agents can't be started here.", code=ErrorCode.CONFLICT)

    monkeypatch.setattr(service, "_create_member", broken)
    with pytest.raises(ZofNeutralError):
        _start(service, store, conv)
    assert HANDED_OFF_LABEL not in store.get_conversation(member.session_id).labels
    assert _member(store, conv.id, "claude").idle is False


def _save_input(store, session):
    from zof_neutral.stores.conversation_store import (
        PENDING_INPUT_RESPONSE_ID,
        NewConversationItem,
    )
    from zof_neutral.stores.entities.conversation import MessageData

    store.append(
        session,
        [
            NewConversationItem(
                type="message",
                response_id=PENDING_INPUT_RESPONSE_ID,
                status="in_progress",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "Later"}]),
            )
        ],
    )


WAITING = "Claude Code has a message waiting. Hand off once it has run, or press Stop to clear it."


def test_handoff_refused_while_a_message_waits_for_the_source(store):
    conv, member, _, _ = _room(store)
    _save_input(store, member.session_id)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created)
    assert (refused.value.code, refused.value.message) == ("conflict", WAITING)
    assert service.calls == [] and created == []
    assert HANDED_OFF_LABEL not in store.get_conversation(member.session_id).labels
    assert _member(store, conv.id, "claude").idle is False


def test_a_message_saved_during_the_checkpoint_stops_the_handoff(store):
    conv, member, _, _ = _room(store)

    def checkpoint(payload):
        _save_input(store, member.session_id)
        return CHECKPOINT

    service = _HandoffRoom(store, {"checkpoint": checkpoint})
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created)
    assert refused.value.message == WAITING
    assert created == [] and service.runs == []
    assert HANDED_OFF_LABEL not in store.get_conversation(member.session_id).labels
    assert _member(store, conv.id, "claude").idle is False


def _runs_in_background(store, session, *commands):
    from zof_neutral.server.routes._sessions.helpers import _store_background_task_tally
    from zof_neutral.server.schemas import BackgroundTaskInfo

    store.set_background_work_running(session, True)
    tasks = [BackgroundTaskInfo(type="shell", command=command) for command in commands]
    _store_background_task_tally(session, len(tasks), tasks)


@pytest.mark.parametrize(
    ("commands", "named"),
    [
        (["npm run build"], "still has a command running: npm run build."),
        (["npm   run  build -- --watch"], "still has a command running: npm run build."),
        # More than one command: its first words would name the wrong one.
        (["cd web && npm run build"], "still has something running in the background."),
        (["sleep 5; npm test"], "still has something running in the background."),
        (["npm test | tee log"], "still has something running in the background."),
        (["npm test\nnpm run build"], "still has something running in the background."),
        (["(npm test)"], "still has something running in the background."),
        # Only the words a command opens with: options and variables are where secrets go.
        (["curl -u leila:hunter2 https://x.test"], "still has a command running: curl."),
        (["docker login -p hunter2"], "still has a command running: docker login."),
        (["DB_PASS=hunter2 npm test"], "still has something running in the background."),
        (["\u202eecho hidden"], "still has something running in the background."),
        # Not known for sure which one still runs.
        (["npm test", "npm run build"], "still has something running in the background."),
        ([None], "still has something running in the background."),
        ([], "still has something running in the background."),
    ],
)
def test_handoff_waits_for_the_persons_choice_while_a_command_runs(store, commands, named):
    conv, member, _, _ = _room(store)
    _runs_in_background(store, member.session_id, *commands)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    created: list = []
    app = _app(store, created)
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created, app=app)
    assert (refused.value.code, refused.value.message) == (
        "background_work_running",
        f"Claude Code {named} Handing off would stop it.",
    )
    # Nothing was saved, stopped or started, so waiting changes nothing.
    assert service.calls == [] and created == [] and app.stops == []
    assert _member(store, conv.id, "claude").idle is False


@pytest.mark.parametrize(
    ("flag", "count"),
    [
        # Its status file was never found, so nothing was ever reported.
        (None, 0),
        # An older Claude Code reports a background shell as idle; its last turn counted one.
        (False, 1),
    ],
)
def test_handoff_asks_when_claudes_report_may_have_missed_a_command(store, flag, count):
    from zof_neutral.server.routes._sessions.helpers import _store_background_task_tally

    conv, member, _, _ = _room(store, reported=flag)
    _store_background_task_tally(member.session_id, count, None)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv)
    assert (refused.value.code, refused.value.message) == (
        "background_work_running",
        "Neutral can't tell whether Claude Code is still running something. "
        "Handing off would stop it.",
    )
    assert service.calls == []


def test_handoff_stops_a_background_command_once_the_person_chose_to(store):
    conv, member, _, _ = _room(store)
    _runs_in_background(store, member.session_id, "npm run build")
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    app = _app(store, [])
    _start(service, store, conv, app=app, stop_background=True)
    assert app.stops == [("theo", member.session_id, "stop_session")]
    assert _member(store, conv.id, "claude").idle is True


def test_handoff_asks_when_the_agents_kind_never_reports_background_work(store):
    conv, member, _, _ = _room(store)
    cursor = replace(member, harness="cursor-native")
    store.set_labels(conv.id, {member_label("claude"): encode_member(cursor)})
    conv = store.get_conversation(conv.id)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv)
    assert (refused.value.code, refused.value.message) == (
        "background_work_running",
        "Neutral can't tell whether Cursor is still running something. Handing off would stop it.",
    )
    assert service.calls == []
    _start(service, store, conv, stop_background=True)
    assert _member(store, conv.id, "claude").idle is True


def test_a_command_started_during_the_checkpoint_stops_the_handoff(store):
    conv, member, _, _ = _room(store)

    def checkpoint(payload):
        _runs_in_background(store, member.session_id, "npm run build")
        return CHECKPOINT

    service = _HandoffRoom(store, {"checkpoint": checkpoint})
    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created)
    assert refused.value.code == "background_work_running" and created == []
    assert HANDED_OFF_LABEL not in store.get_conversation(member.session_id).labels


def test_choosing_to_stop_a_command_never_stops_a_turn(store):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    service._working[(conv.id, "claude")] = 1
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, stop_background=True)
    assert (refused.value.code, refused.value.message) == ("agent_working", WORKING)


def test_handoff_refused_when_the_source_status_is_unreadable(store, monkeypatch):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})

    def unreadable(room, agent):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(service, "agent_status", unreadable)
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv)
    assert (refused.value.code, refused.value.message) == (
        "conflict",
        "Couldn't read Claude Code's status, so nothing was handed off. Try again.",
    )
    assert service.calls == []


def test_handoff_twice_is_refused(store):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    _start(service, store, conv)
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv)
    assert refused.value.message == "Claude Code already handed its work to Codex 2."


def test_edited_brief_over_cap_refused(store):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, brief="x" * 12_001)
    assert refused.value.code == "invalid_input"
    assert refused.value.message == (
        "This brief is 12,001 characters; the limit is 12,000. Shorten it, then press Start."
    )
    assert service.calls == []


def test_handed_off_agent_gets_no_acts(store):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    successor = _start(service, store, conv)
    turned: list[str] = []

    async def agent_turn(app, room, agent, text, actor, files=None):
        turned.append(agent.key)

    service.agent_turn = agent_turn  # type: ignore[method-assign]
    service.posted.clear()
    members = room_members(store.get_conversation(conv.id).labels)
    turns = [Turn("agent", "claude", "@Claude Code, add a test."), Turn("zof", "zof", "@Zof hi")]
    asyncio.run(RoomService._run(service, None, conv.id, turns, "theo", "src", None, members))
    assert turned == []
    assert service.posted[0] == "Claude Code handed its work to Codex 2. Tag Codex 2 instead."
    assert successor.key == "codex-2"


def test_idle_agent_excluded_from_trial_merge(store):
    conv, member, _, _ = _room(store)
    idle = RoomAgent(
        "claude",
        "claude-native",
        "theo",
        member.session_id,
        added_at=1,
        idle=True,
        handed_to="codex-2",
    )
    successor = RoomAgent("codex-2", "codex-native", "theo", "successor", added_at=2)
    store.set_labels(
        conv.id,
        {
            member_label("claude"): encode_member(idle),
            member_label("codex-2"): encode_member(successor),
        },
    )
    service = _HandoffRoom(
        store, {"trial_merge_local": {"checked": True, "pairs": [], "missing": []}}
    )
    service.room_agents = lambda c: [  # type: ignore[method-assign]
        RoomAgent("codex", "codex-native", "leila", "main-lane", default=True, main_lane=True),
        *room_members(c.labels),
    ]
    asyncio.run(
        service._trial_merge(store.get_conversation(conv.id), local=True, session="successor")
    )
    ((_, step, payload),) = service.calls
    assert step == "trial_merge_local"
    assert payload["keys"] == ["codex", "codex-2"]


def test_idle_member_label_round_trips_under_256():
    agent = RoomAgent(
        "a" * 24,
        "claude-native",
        "leila.arden@example.test",
        "0" * 36,
        added_at=1_765_000_000,
        label="a" * 24,
        idle=True,
        handed_to="b" * 24,
    )
    encoded = encode_member(agent)
    assert len(encoded) < 256
    (back,) = room_members({member_label(agent.key): encoded})
    assert (back.idle, back.handed_to, back.session_id) == (True, "b" * 24, "0" * 36)


def test_successor_worktree_survives_source_cleanup(store):
    from zof_neutral.server.routes._host_worktree import WORKTREE_ROOT_LABEL_KEY
    from zof_neutral.server.routes._sessions.helpers import _remove_session_worktree_best_effort

    conv, member, worktree, branch = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    successor = _start(service, store, conv)
    assert WORKTREE_ROOT_LABEL_KEY not in store.get_conversation(successor.session_id).labels

    class _NoHost:
        def get(self, host_id):
            raise AssertionError("the shared worktree must not be removed")

    asyncio.run(
        _remove_session_worktree_best_effort(
            host_id=ROOM_HOST,
            worktree_path=worktree,
            branch=branch,
            delete_branch=True,
            host_registry=_NoHost(),
            reason="session-delete",
            conversation_store=store,
            exclude_conversation_id=member.session_id,
        )
    )


def _say(store, session, role, text, *, by=None, agent=None, response=None):
    from zof_neutral.server.routes._sessions.helpers import _build_new_item

    data = {
        "role": role,
        "content": [
            {"type": "output_text" if role == "assistant" else "input_text", "text": text}
        ],
    }
    if agent:
        data["agent"] = agent
    response_id = f"room_request_{response}" if response else "resp_1"
    item = _build_new_item(
        SessionEventInput(type="message", data=data), response_id, created_by=by
    )
    return store.append(session, [item])[0]


FILES = [
    {
        "path": "payments.py",
        "status": "modified",
        "added": 3,
        "removed": 1,
        "patch": "@@ -1 +1,3 @@\n-old\n+new",
        "truncated": False,
    },
]


def _draft_room(store):
    conv, member, _, _ = _room(store)
    _say(store, conv.id, "user", "@Claude Code, add payment retries.", by="leila")
    _say(store, conv.id, "user", "@Codex, review the docs.", by="leila")
    _say(
        store,
        member.session_id,
        "assistant",
        "Added retries in payments.py.",
        agent=member.agent_name,
    )
    service = _HandoffRoom(
        store,
        {"snapshot": {"commit": COMMIT, "head": HEAD, "base": BASE}, "diff": {"files": FILES}},
    )
    return conv, member, service


def test_handoff_draft_reports_chars_and_tokens(store):
    conv, member, service = _draft_room(store)
    draft = asyncio.run(handoff_draft(service, None, conv, "claude", "theo"))
    brief = draft["brief"]
    assert draft == {"brief": brief, "chars": len(brief), "tokens": estimate_tokens(brief)}
    assert "> leila: @Claude Code, add payment retries." in brief
    assert "review the docs" not in brief
    assert "> Added retries in payments.py." in brief
    assert "- payments.py +3 -1" in brief
    assert "No check has run." in brief
    assert "+new" not in brief
    snapshot, diff = service.calls
    assert snapshot[:2] == (member.session_id, "snapshot")
    assert diff == (member.session_id, "diff", {"from": BASE, "to": COMMIT})


def test_handoff_draft_with_diff_on_request(store):
    conv, _, service = _draft_room(store)
    draft = asyncio.run(handoff_draft(service, None, conv, "claude", "theo", with_diff=True))
    assert "> +new" in draft["brief"]


def test_handoff_draft_never_guesses_files_when_the_runner_is_old(store):
    conv, _, service = _draft_room(store)
    service.answers["snapshot"] = {"error": "x", "missing_step": True, "status": 404}
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(handoff_draft(service, None, conv, "claude", "theo"))
    assert refused.value.code == "conflict"


def test_handoff_draft_only_the_adder(store, monkeypatch):
    conv, _, service = _draft_room(store)
    monkeypatch.setattr(service, "owner", lambda room: "mina")
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(handoff_draft(service, None, conv, "claude", "mina"))
    assert (refused.value.code, refused.value.message) == ("forbidden", ONLY_ADDER)
    assert service.calls == []


def test_handoff_stops_the_source_process(store):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    app = _app(store, [])
    _start(service, store, conv, app=app)
    assert app.stops == [("theo", member.session_id, "stop_session")]
    assert service.posted == ["theo handed Claude Code's work to Codex 2."]


def test_terminals_close_before_the_stop_and_before_the_successor_starts(store):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    order: list[str] = []
    service.terminals = _Terminals(["terminal_bash_s1"])
    deleting = service.terminals.delete

    async def delete(path, timeout=None):
        order.append("close")
        return await deleting(path, timeout)

    service.terminals.delete = delete
    created: list = []
    app = _app(store, created)
    dispatch = app.state.post_session_event

    async def stop(context, session, event):
        order.append("stop")
        assert created == []
        return await dispatch(context, session, event)

    app.state.post_session_event = stop
    _start(service, store, conv, created=created, app=app)
    assert order == ["close", "stop"] and len(created) == 1


CLOSE_FAILED = "Couldn't close Claude Code's terminals, so nothing was handed off. Try again."
STOP_FAILED = "Couldn't stop Claude Code, so nothing was handed off. Try again."


def _refused_and_restored(service, store, conv, member, app=None, message=CLOSE_FAILED):
    from zof_neutral.server.room_direct_writes import handed_off_here

    created: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created, app=app or _app(store, created))
    assert (refused.value.code, refused.value.message) == ("conflict", message)
    assert created == [] and service.runs == []
    assert HANDED_OFF_LABEL not in store.get_conversation(member.session_id).labels
    assert handed_off_here(member.session_id) is None
    assert _member(store, conv.id, "claude").idle is False


def test_a_failed_stop_refuses_the_handoff(store):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    _refused_and_restored(
        service, store, conv, member, _app(store, [], stop_fails=True), message=STOP_FAILED
    )


def test_a_server_that_cannot_stop_agents_refuses_the_handoff(store):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    app = _app(store, [])
    del app.state.post_session_event
    _refused_and_restored(service, store, conv, member, app, message=STOP_FAILED)


async def test_a_server_without_managed_sandboxes_can_stop_agents(app, db_uri):
    # The real wiring: a self-hosted server has no startup queue but must still stop agents.
    from zof_neutral.server.neutral_room_handoff import _stop_source

    assert app.state.startup_inputs is None
    session = SqlAlchemyConversationStore(db_uri).create_conversation(title="Agent")
    agent = RoomAgent("claude", "claude-native", "theo", session.id)
    assert await _stop_source(app, agent) is True


def test_a_handed_off_agent_is_never_woken(store):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    app = _app(store, [])
    app.state.host_registry = SimpleNamespace(get=lambda host: "connection")
    assert asyncio.run(service._relaunchable(app, member.session_id)) is not None
    _start(service, store, conv)
    assert asyncio.run(service._relaunchable(app, member.session_id)) is None


def test_handoff_closes_every_terminal_of_the_source(store):
    conv, _, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    service.terminals = _Terminals(["terminal_claude_main", "terminal_bash_s1"])
    _start(service, store, conv)
    assert service.terminals.deleted == ["terminal_claude_main", "terminal_bash_s1"]
    assert service.posted == ["theo handed Claude Code's work to Codex 2."]


@pytest.mark.parametrize(
    "terminals",
    [_Terminals(["terminal_bash_s1"], delete_status=500), _Terminals(offline=True)],
    ids=["close refused", "runner offline"],
)
def test_a_failed_terminal_close_refuses_the_handoff(store, terminals):
    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    service.terminals = terminals
    _refused_and_restored(service, store, conv, member)


def test_the_handed_off_session_is_marked_closed_at_once(store):
    from zof_neutral.server.room_direct_writes import handed_off_here

    conv, member, _, _ = _room(store)
    service = _HandoffRoom(store, {"checkpoint": CHECKPOINT})
    _start(service, store, conv)
    assert handed_off_here(member.session_id) == "Codex 2"


@pytest.mark.parametrize("decision", [None, "decline", "approve"])
def test_only_approved_requests_reach_the_next_agents_brief(store, decision, monkeypatch):
    from zof_neutral.server.neutral_room_requests import RoomRequests, request_item
    from zof_neutral.zof import ROOM_REQUEST_RESPONSE_PREFIX

    conv, member, service = _draft_room(store)
    text = "@Claude Code, delete the old retries."
    # Only the first step waited and was shown, so approving it approves nothing else.
    whole = f"{text} @Claude Code, then drop the table."
    said = _say(store, conv.id, "user", whole, by="kai", response="a" * 32)
    assert said.response_id.startswith(ROOM_REQUEST_RESPONSE_PREFIX)
    turn = Turn("agent", "claude", text)
    asked = request_item(conv.id, said.id, member, turn, whole, [], [], "kai", {})
    store.append(conv.id, [asked])
    assert isinstance(asked.data, ResourceEventData) and asked.data.resource is not None

    async def started(request, room, turns):
        return None, []

    monkeypatch.setattr(service, "start_agents", started)
    monkeypatch.setattr(service, "run_turns", lambda *args: None)
    if decision is not None:
        request = SimpleNamespace(app=None)
        decided = RoomRequests(service).decide(
            request,
            conv,
            str(asked.stable_id),
            decision,
            str(member.added_by),
            asked.data.resource["request_digest"],
        )
        asyncio.run(decided)
    draft = asyncio.run(handoff_draft(service, None, conv, "claude", "theo"))
    assert ("delete the old retries" in draft["brief"]) is (decision == "approve")
    assert "drop the table" not in draft["brief"]
    assert "add payment retries" in draft["brief"]
