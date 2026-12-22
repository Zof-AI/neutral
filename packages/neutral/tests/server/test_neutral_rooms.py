"""Routing, ordering and context for several coding agents and people in one room."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest

from zof_neutral.inner.native_attachments import FRAMEWORK_NOTICE_BLOCK_TYPE
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.neutral_rooms import (
    HANDED_OFF_LABEL,
    MEMBER_KEY_LABEL,
    MEMBER_ROOM_LABEL,
    RoomAgent,
    RoomService,
    Turn,
    add_blocked_reason,
    encode_member,
    member_label,
    next_key,
    plan_turns,
    room_members,
    split_turns,
    take_room_context,
    turn_error,
    typed_message,
    unseen_context,
)
from zof_neutral.server.schemas import SessionEventInput
from zof_neutral.server.zof_speaker import absent_agent_notice
from zof_neutral.stores.conversation_store import STARTUP_LABEL
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.stores.entities.conversation import ErrorData, MessageData, NewConversationItem
from zof_neutral.stores.file_store import FileStore
from zof_neutral.stores.permission_store import PermissionStore

CODEX = RoomAgent("codex", "codex-native", "leila", "room", default=True)
CLAUDE = RoomAgent("claude", "claude-native", "theo", None)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The film's ordered turn: Claude Code first, then Zof.
        (
            "@Claude Code, reuse the payment ID. @Zof, retest.",
            [
                Turn("agent", "claude", "@Claude Code, reuse the payment ID."),
                Turn("zof", "zof", "@Zof, retest."),
            ],
        ),
        (
            "@Claude Code, add payment retries",
            [Turn("agent", "claude", "@Claude Code, add payment retries")],
        ),
        ("@claude-code hi", [Turn("agent", "claude", "@claude-code hi")]),
        ("@claudecode hi", [Turn("agent", "claude", "@claudecode hi")]),
        # Zof asked to test a room with members checks the combined change.
        (
            "@Zof, drop the first bank reply. Do we charge twice?",
            [Turn("zof", "zof", "@Zof, drop the first bank reply. Do we charge twice?")],
        ),
        (
            "@Codex, review it.\n@Claude Code, fix what Codex finds.",
            [
                Turn("agent", "codex", "@Codex, review it."),
                Turn("agent", "claude", "@Claude Code, fix what Codex finds."),
            ],
        ),
        # A mid-sentence tag is plain text.
        (
            "@Claude Code, ask @Codex later. Thanks",
            [Turn("agent", "claude", "@Claude Code, ask @Codex later. Thanks")],
        ),
        # A tag for a known agent that isn't in the room is its own turn.
        (
            "@Claude Code, go. @Cursor, help.",
            [
                Turn("agent", "claude", "@Claude Code, go."),
                Turn("absent", "Cursor", "@Cursor, help."),
            ],
        ),
    ],
)
def test_plan_turns_routes_tags_in_order(text, expected):
    assert plan_turns(text, CODEX, [CLAUDE]) == expected


@pytest.mark.parametrize(
    "text",
    [
        "no tag at all",
        "hello @Claude Code",
        # The default agent alone keeps today's path.
        "@Codex, wire up the checkout receipt.",
        # A lone advisory Zof question keeps the #45 path.
        "@Zof what changed?",
        # A lone tag for an agent that isn't here keeps #51's path.
        "@Cursor do it",
        "@someone else",
    ],
)
def test_plan_turns_leaves_todays_paths_alone(text):
    assert plan_turns(text, CODEX, [CLAUDE]) is None


def test_zof_check_without_members_keeps_the_advisory_path():
    assert plan_turns("@Zof, retest.", CODEX, []) is None


def test_split_turns_needs_a_leading_tag():
    assert split_turns("Thanks. @Codex, go.", [CODEX]) == []


@pytest.mark.parametrize(
    "text",
    [
        "@Claude Code @Codex each write an essay.",
        "@Codex @Claude Code each write an essay.",
        "@Claude Code, @Codex: each write an essay.",
        "@Claude Code and @Codex each write an essay.",
    ],
)
def test_one_message_tagging_two_agents_starts_both_together(text):
    turns = plan_turns(text, CODEX, [CLAUDE])
    assert turns is not None
    assert {turn.target for turn in turns} == {"claude", "codex"}
    # Each gets the whole ask, and they start together rather than one after the other.
    assert all(turn.text == text for turn in turns)
    assert len({turn.group for turn in turns}) == 1 and turns[0].group


def test_tagging_one_agent_twice_runs_it_once():
    turns = plan_turns("@Claude Code @claude-code go.", CODEX, [CLAUDE])
    assert turns == [Turn("agent", "claude", "@Claude Code @claude-code go.")]


def test_a_tag_group_then_a_later_sentence_keeps_the_order():
    turns = plan_turns("@Claude Code @Codex draft it. @Zof, retest.", CODEX, [CLAUDE])
    assert turns is not None
    assert [(t.target, t.group) for t in turns] == [("claude", 1), ("codex", 1), ("zof", 0)]


def test_members_round_trip_through_labels_in_added_order():
    later = RoomAgent("claude-2", "claude-native", "theo", "s2", added_at=20)
    earlier = RoomAgent("claude", "claude-native", "leila", None, added_at=10)
    labels = {
        member_label(later.key): encode_member(later),
        member_label(earlier.key): encode_member(earlier),
        "neutral.agent.bad": "{not json",
        "other": "x",
    }
    assert room_members(labels) == [earlier, later]
    assert [agent.name for agent in room_members(labels)] == ["Claude Code", "Claude Code 2"]
    assert all(len(encode_member(agent)) <= 256 for agent in (earlier, later))


def test_next_key_avoids_the_default_and_existing_members():
    assert next_key("codex-native", set()) == "codex"
    assert next_key("codex-native", {"codex"}) == "codex-2"
    assert next_key("codex-native", {"codex", "codex-2"}) == "codex-3"


def test_absent_agent_notice_points_to_the_agent_list():
    notice = absent_agent_notice("Cursor")
    assert "add it to this room from the agent list" in notice
    assert "Fork" not in notice


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}")


def _say(store, room, role, text, *, by=None, agent=None, response="resp_1"):
    data = {
        "role": role,
        "content": [
            {"type": "output_text" if role == "assistant" else "input_text", "text": text}
        ],
    }
    if agent:
        data["agent"] = agent
    from zof_neutral.server.routes._sessions.helpers import _build_new_item

    item = _build_new_item(SessionEventInput(type="message", data=data), response, created_by=by)
    return store.append(room, [item])[0]


def test_unseen_context_lists_only_what_the_agent_has_not_seen(store):
    room = store.create_conversation(title="Payment retries").id
    _say(store, room, "user", "@Codex, wire up the checkout receipt.", by="theo")
    seen = _say(store, room, "assistant", "Receipt change is ready.", agent="codex-native-ui")
    store.set_labels(room, {"neutral.seen.claude": seen.id})
    _say(store, room, "user", "@Zof, do we charge twice?", by="imani")
    _say(
        store,
        room,
        "assistant",
        "One authorization. Two posted debits.",
        agent="zof",
        response="zof_speaker_" + "a" * 32,
    )

    context, newest = unseen_context(store, None, room, "claude")

    assert context is not None
    assert "Receipt change is ready." not in context
    assert "imani: @Zof, do we charge twice?" in context
    assert "Zof: One authorization. Two posted debits." in context
    assert newest is not None


def test_room_context_joins_a_member_message_only_on_delivery(store):
    room = store.create_conversation(title="Payment retries").id
    _say(store, room, "assistant", "Receipt change is ready.", agent="codex-native-ui")
    member = store.create_conversation(title="Claude Code in Payment retries")
    store.set_labels(member.id, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    listed = RoomAgent("claude", "claude-native", "theo", member.id)
    store.set_labels(room, {member_label("claude"): encode_member(listed)})
    member = store.get_conversation(member.id)
    text = [{"type": "input_text", "text": "Add retries."}]
    body = SessionEventInput(type="message", data={"role": "user", "content": text})

    sent = asyncio.run(RoomService(store, None).with_room_context(member, body))

    # What the person wrote is saved untouched; the context waits for the forward.
    assert sent.data["content"] == text
    stable_id = sent.data["stable_id"]
    block = take_room_context(member.id, stable_id)
    assert block is not None and block["type"] == FRAMEWORK_NOTICE_BLOCK_TYPE
    metadata = block["source_metadata"]
    assert isinstance(metadata, dict)
    assert "Codex: Receipt change is ready." in metadata["room_context"]
    assert take_room_context(member.id, stable_id) is None
    again = asyncio.run(RoomService(store, None).with_room_context(member, body))
    assert again is body


def test_room_context_leaves_out_a_message_still_waiting_for_its_own_turn(store):
    room = store.create_conversation(title="Payment retries").id
    _say(store, room, "assistant", "Receipt change is ready.", agent="codex-native-ui")
    member = store.create_conversation(title="Claude Code in Payment retries")
    store.set_labels(member.id, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    listed = RoomAgent("claude", "claude-native", "theo", member.id)
    store.set_labels(room, {member_label("claude"): encode_member(listed)})
    member = store.get_conversation(member.id)
    later = _say(store, room, "user", "Which agent are you?", by="theo")
    service = RoomService(store, None)
    service._queue_turn_sources(room, [Turn("agent", "claude", "Which agent are you?")], later.id)

    def delivered() -> str:
        text = [{"type": "input_text", "text": "Pick up the work."}]
        body = SessionEventInput(type="message", data={"role": "user", "content": text})
        sent = asyncio.run(service.with_room_context(member, body))
        block = take_room_context(member.id, sent.data.get("stable_id"))
        return block["source_metadata"]["room_context"] if block else ""

    # An earlier turn answering it too would post the same reply twice.
    first = delivered()
    assert "Receipt change is ready." in first
    assert "Which agent are you?" not in first
    service._release_turn_source(room, "claude", later.id)
    assert "Which agent are you?" in delivered()


def test_a_room_without_members_gets_no_context(store):
    room = store.create_conversation(title="Solo").id
    _say(store, room, "user", "hi", by="leila")
    conv = store.get_conversation(room)
    body = SessionEventInput(
        type="message", data={"role": "user", "content": [{"type": "input_text", "text": "x"}]}
    )
    assert asyncio.run(RoomService(store, None).with_room_context(conv, body)) is body


class _Recorder(RoomService):
    def __init__(self, store):
        super().__init__(store, None)
        self.events: list[str] = []
        self.release = asyncio.Event()

    async def agent_turn(self, app, room, agent, text, actor, files=None):
        self.events.append(f"start {agent.key}")
        await self.release.wait()
        self.events.append(f"end {agent.key}")

    async def combined_check(self, app, room, agents):
        self.events.append("zof check " + ",".join(sorted(a.key for a in agents)))

    async def post_zof(self, room, text):  # type: ignore[override]
        self.events.append("zof: " + text)
        return SimpleNamespace(id="x")


def test_turns_run_in_order_and_zof_waits_for_the_agent(store):
    room = store.create_conversation(title="Payment retries").id
    service = _Recorder(store)
    claude = RoomAgent("claude", "claude-native", "theo", "member")
    turns = plan_turns(
        "@Claude Code, reuse the payment ID. @Zof, retest. @Cursor, look.", CODEX, [claude]
    )
    assert turns is not None

    async def scenario():
        run = asyncio.create_task(service._run(None, room, turns, "leila", "src", CODEX, [claude]))
        while not service.events:
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)  # custom-lint: disable=sleep-then-assert -- proves Zof waits
        assert service.events == ["start claude"]
        service.release.set()
        await run

    asyncio.run(scenario())
    assert service.events[:3] == ["start claude", "end claude", "zof check claude,codex"]
    assert service.events[3] == "zof: " + absent_agent_notice("Cursor")


def test_two_agents_tagged_together_both_start_before_either_finishes(store):
    room = store.create_conversation(title="Payment retries").id
    service = _Recorder(store)
    claude = RoomAgent("claude", "claude-native", "theo", "member")
    turns = plan_turns("@Claude Code @Codex each write an essay. @Zof, retest.", CODEX, [claude])
    assert turns is not None

    async def scenario():
        run = asyncio.create_task(service._run(None, room, turns, "leila", "src", CODEX, [claude]))
        async with asyncio.timeout(2):
            while len(service.events) < 2:
                await asyncio.sleep(0.01)
        assert sorted(service.events) == ["start claude", "start codex"]
        service.release.set()
        await run

    asyncio.run(scenario())
    assert sorted(service.events[2:4]) == ["end claude", "end codex"]
    assert service.events[4] == "zof check claude,codex"


def test_a_stopped_agent_in_a_tag_group_skips_only_the_later_steps(store):
    room = store.create_conversation(title="Payment retries").id

    class _Stops(_Recorder):
        async def agent_turn(self, app, room, agent, text, actor, files=None):
            self.events.append(f"ran {agent.key}")
            return "it was stopped" if agent.key == "claude" else None

    service = _Stops(store)
    claude = RoomAgent("claude", "claude-native", "theo", "member")
    turns = plan_turns("@Claude Code @Codex draft it. @Zof, retest.", CODEX, [claude])
    assert turns is not None
    asyncio.run(service._run(None, room, turns, "leila", "src", CODEX, [claude]))
    assert {"ran claude", "ran codex"} <= set(service.events)
    assert not any(event.startswith("zof check") for event in service.events)
    assert [e for e in service.events if e.startswith("zof: ")] == [
        "zof: Zof's retest didn't run because it was stopped."
    ]


def test_zof_tagged_with_an_agent_checks_only_after_the_agent_is_done(store):
    room = store.create_conversation(title="Payment retries").id
    service = _Recorder(store)
    claude = RoomAgent("claude", "claude-native", "theo", "member")
    turns = plan_turns("@Zof @Claude Code retest the retries.", CODEX, [claude])
    assert turns is not None and {t.kind for t in turns} == {"zof", "agent"}

    async def scenario():
        run = asyncio.create_task(service._run(None, room, turns, "leila", "src", CODEX, [claude]))
        async with asyncio.timeout(2):
            while not service.events:
                await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- proves Zof waits
        assert service.events == ["start claude"]
        service.release.set()
        await run

    asyncio.run(scenario())
    assert service.events == ["start claude", "end claude", "zof check claude,codex"]


@pytest.mark.parametrize(
    "text",
    [
        "@Claude Code @Codex draft it. @Zof, retest.",
        "@Codex @Claude Code draft it. @Zof, retest.",
    ],
)
def test_only_the_agent_that_needs_an_ok_waits_in_its_tag_group(store, monkeypatch, text):
    monkeypatch.setattr(RoomService, "collaboration", property(lambda self: True))
    conv = store.create_conversation(title="Payment retries")
    # Leila added Codex; Claude Code is Theo's, so Leila's ask for it waits for his OK.
    codex = RoomAgent("codex", "codex-native", "leila", "c")
    claude = RoomAgent("claude", "claude-native", "theo", "m")
    service = RoomService(store, cast(PermissionStore, SimpleNamespace()))
    turns = plan_turns(text, None, [codex, claude])
    assert turns is not None
    runnable, held, rest = service._hold(conv, "leila", [codex, claude], turns, "leila")
    assert [t.target for t in runnable] == ["codex"]
    assert held is not None and held[0].key == "claude"
    assert [t.target for t in rest] == ["zof"]


def test_turns_stop_when_the_sender_loses_access(store, monkeypatch):
    room = store.create_conversation(title="Payment retries").id
    service = _Recorder(store)
    monkeypatch.setattr(service, "_still_allowed", lambda actor, room: False)
    turns = [Turn("zof", "zof", "@Zof, retest.")]
    asyncio.run(service._run(None, room, turns, "leila", "src", CODEX, []))
    assert service.events == []


class _CheckRoom(RoomService):
    def __init__(self, store, runner, check_states):
        self.states = list(check_states)

        self.started: list[tuple[str, str, str, str, bool]] = []

        async def start(room, source, repo, commit, *, start):
            self.started.append((room, source, repo, commit, start))
            status = self.states.pop(0)
            return SimpleNamespace(
                status=status, ledger_charges=1 if status == "passed" else 2, reason=None
            )

        super().__init__(store, None, start_posted_check=start)
        self.runner = runner
        self.calls: list[tuple[str, str, dict]] = []

    async def _runner_call(self, session, step, payload):
        self.calls.append((session, step, payload))
        return self.runner(session, step, payload)


def _room_texts(store, room):
    return [
        item.data.content[0]["text"]
        for item in store.list_items(room, order="asc", type="message").data
        if isinstance(item.data, MessageData)
    ]


def _bind(monkeypatch, repo="example/payments-demo", answer=None):
    """The room works in *repo*, and the Control Plane gives *answer* (allowed by default)."""
    from zof_neutral.server import zof_repository_binding

    async def binding(asked, lookup=None, *, fresh=False):
        assert asked == repo
        return answer if answer is not None else zof_repository_binding.Allowed(asked, "c")

    monkeypatch.setattr(
        "zof_neutral.server.zof_verification.verification_configured", lambda: True
    )
    monkeypatch.setattr(zof_repository_binding, "session_repository", lambda labels: repo)
    monkeypatch.setattr(zof_repository_binding, "repository_binding", binding)


def test_combined_check_merges_every_agent_and_verifies_that_commit(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = store.create_conversation(title="Payment retries").id
    combined = "c" * 40

    def runner(session, step, payload):
        if step == "snapshot":
            return {
                "commit": ("a" if session == room else "b") * 40,
                "head": "0" * 40,
                "base": "0" * 40,
            }
        assert step == "combine"
        assert payload["commits"] == ["a" * 40, "b" * 40]
        assert payload["branch"] == f"neutral/{room}/combined"
        assert payload["lease"] is None
        return {"commit": combined, "conflicts": [], "pushed": True}

    service = _CheckRoom(store, runner, ["running", "passed"])
    default = RoomAgent("codex", "codex-native", "leila", room, default=True)
    member = RoomAgent("claude", "claude-native", "theo", "member-session")
    asyncio.run(service.combined_check(None, room, [default, member]))

    from zof_neutral.server.neutral_rooms import COMBINED_LABEL

    assert store.get_labels(room, (COMBINED_LABEL,)) == {COMBINED_LABEL: combined}

    texts = _room_texts(store, room)
    assert texts[0] == (
        "Testing the combined change from Codex and Claude Code.\n\n"
        f"https://github.com/example/payments-demo/commit/{combined}"
    )
    assert texts[1] == "Retest passed. One debit for one payment after the retry."
    source = store.list_items(room, order="asc", type="message").data[0].id
    assert service.started == [
        (room, source, "example/payments-demo", combined, True),
        (room, source, "example/payments-demo", combined, False),
    ]


@pytest.mark.parametrize(
    "refusal",
    ["not_connected", "not_bound", "couldnt_check"],
)
def test_combined_check_posts_no_result_when_the_repository_is_refused_before_posting(
    store, monkeypatch, refusal
):
    from zof_neutral.server import zof_repository_binding as binding

    repo = "example/payments-demo"
    answer = {
        "not_connected": binding.NotConnected(repo),
        "not_bound": binding.NotBound(),
        "couldnt_check": binding.CouldntCheck("unavailable", repo),
    }[refusal]
    asked: list[bool] = []

    async def lookup(asked_repo, lookup=None, *, fresh=False):
        assert asked_repo == repo
        asked.append(fresh)
        # Allowed when the check starts, refused by the time its result would be posted.
        return answer if fresh else binding.Allowed(asked_repo, "c")

    monkeypatch.setattr(
        "zof_neutral.server.zof_verification.verification_configured", lambda: True
    )
    monkeypatch.setattr(binding, "session_repository", lambda labels: repo)
    monkeypatch.setattr(binding, "repository_binding", lookup)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = store.create_conversation(title="Payment retries").id
    combined = "c" * 40

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": ("a" if session == room else "b") * 40, "head": "0" * 40}
        return {"commit": combined, "conflicts": [], "pushed": True}

    service = _CheckRoom(store, runner, ["running", "passed"])
    default = RoomAgent("codex", "codex-native", "leila", room, default=True)
    member = RoomAgent("claude", "claude-native", "theo", "member-session")
    asyncio.run(service.combined_check(None, room, [default, member]))

    texts = _room_texts(store, room)
    assert len(service.started) == 2
    assert asked == [False, True]
    assert texts[1:] == [f"Zof isn't sharing this check's result. {answer.message}"]
    assert not any("passed" in text for text in texts)


def test_combined_check_leases_the_last_combined_push_and_says_when_it_moved(store, monkeypatch):
    from zof_neutral.server.neutral_rooms import COMBINED_LABEL

    _bind(monkeypatch)
    room = store.create_conversation(title="Payment retries").id
    store.set_labels(room, {COMBINED_LABEL: "e" * 40})

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": ("a" if session == room else "b") * 40, "head": "0" * 40}
        assert payload["lease"] == "e" * 40
        return {"commit": "c" * 40, "conflicts": [], "pushed": False, "reason": "stale"}

    service = _CheckRoom(store, runner, [])
    default = RoomAgent("codex", "codex-native", "leila", room, default=True)
    member = RoomAgent("claude", "claude-native", "theo", "member-session")
    asyncio.run(service.combined_check(None, room, [default, member]))
    assert _room_texts(store, room) == [
        f"Combined the changes from Codex and Claude Code as {'c' * 12}, but the branch "
        f"neutral/{room}/combined on the remote holds someone else's commit, so Zof didn't "
        "overwrite it. Delete that branch to let Zof publish again."
    ]
    assert store.get_labels(room, (COMBINED_LABEL,)) == {COMBINED_LABEL: "e" * 40}


def test_combined_check_says_when_secret_looking_history_kept_it_unpublished(store, monkeypatch):
    from zof_neutral.server.neutral_rooms import COMBINED_LABEL

    _bind(monkeypatch)
    room = store.create_conversation(title="Payment retries").id

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": ("a" if session == room else "b") * 40, "head": "0" * 40}
        return {"commit": "c" * 40, "conflicts": [], "pushed": False, "reason": "secrets"}

    service = _CheckRoom(store, runner, [])
    default = RoomAgent("codex", "codex-native", "leila", room, default=True)
    member = RoomAgent("claude", "claude-native", "theo", "member-session")
    asyncio.run(service.combined_check(None, room, [default, member]))
    assert _room_texts(store, room) == [
        f"Combined the changes from Codex and Claude Code as {'c' * 12}, but couldn't publish "
        "it for verification: its branch has a commit that changes a file that looks like a "
        "secret (such as .env), so Zof didn't push it."
    ]
    assert service.started == []
    assert store.get_labels(room, (COMBINED_LABEL,)) == {}


def test_combined_check_reports_a_conflict_without_verifying(store, monkeypatch):
    _bind(monkeypatch)
    room = store.create_conversation(title="Payment retries").id

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": ("a" if session == room else "b") * 40, "head": "0" * 40}
        return {"commit": None, "conflicts": ["payments/retry.py"], "pushed": False}

    service = _CheckRoom(store, runner, [])
    default = RoomAgent("codex", "codex-native", "leila", room, default=True)
    member = RoomAgent("claude", "claude-native", "theo", "member-session")
    asyncio.run(service.combined_check(None, room, [default, member]))
    assert _room_texts(store, room) == [
        "The changes from Codex and Claude Code conflict in payments/retry.py, "
        "so they can't be tested together yet."
    ]


def test_mirrored_reply_keeps_the_agent_byline_and_skips_commentary(store):
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Claude").id
    commentary = _say(
        store, member, "assistant", "Let me look at retry.py", agent="claude-native-ui"
    )
    final = _say(
        store, member, "assistant", "Retry patch is up for review.", agent="claude-native-ui"
    )
    service = RoomService(store, None)
    agent = RoomAgent("claude", "claude-native", "theo", member)
    asyncio.run(service._mirror_reply(room, agent, [commentary, final]))
    (item,) = store.list_items(room, type="message").data
    api = item.to_api_dict()
    assert api["model"] == "claude-native-ui"
    assert (
        api["response_id"].startswith("room_agent_")
        and len(api["response_id"]) == len("room_agent_") + 32
    )
    assert api["content"][0]["text"] == "Retry patch is up for review."


def _fail(store, session, **error):
    data = ErrorData(**{"source": "llm", "code": "model_unavailable", **error})
    item = NewConversationItem(type="error", response_id="resp_1", data=data)
    return store.append(session, [item])[0]


def test_a_mirrored_reply_names_which_agent_of_its_kind_wrote_it(store):
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Codex 2").id
    reply = _say(store, member, "assistant", "Done.", agent="codex-native-ui")
    agent = RoomAgent("codex-2", "codex-native", "theo", member)
    asyncio.run(RoomService(store, None)._mirror_reply(room, agent, [reply]))
    (item,) = store.list_items(room, type="message").data
    assert item.to_api_dict()["room_agent"] == {"key": "codex-2", "name": "Codex 2"}


def test_a_failed_turn_tells_the_room_why(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Startup())
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Codex").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "codex"})
    error = _fail(
        store,
        member,
        title="Model unavailable with ChatGPT login",
        message="The model is not supported when using Codex with a ChatGPT account.",
    )

    class _Failing(_TurnRoom):
        async def _wait_turn(self, session, cursor, sent=None):
            return [error]

    service = _Failing(store, _snapshots("a" * 40))
    codex = RoomAgent("codex", "codex-native", "theo", member)
    asyncio.run(service.agent_turn(None, room, codex, "@Codex hi", "leila"))
    (item,) = store.list_items(room, type="message").data
    assert _room_texts(store, room) == [
        "Codex couldn't finish: Model unavailable with ChatGPT login."
    ]
    assert item.to_api_dict()["room_agent"] == {"key": "codex", "name": "Codex", "failed": True}


def test_turn_error_reads_the_failure_and_ignores_one_it_recovered_from(store):
    session = store.create_conversation(title="Codex").id
    error = _fail(store, session, message="401 from provider\nrequest id abc")
    notice = _fail(store, session, message="Started a fresh thread", level="info")
    reply = _say(store, session, "assistant", "Done.", agent="codex-native-ui")
    assert turn_error([error, notice], {}) == "401 from provider"
    assert turn_error([error, reply], {}) is None
    assert turn_error([notice], {}) is None
    labels = {
        "zof_neutral.last_task_error_code": "runner_exit",
        "zof_neutral.last_task_error_message": "Codex isn't signed in.",
    }
    assert turn_error([], labels) == "Codex isn't signed in."
    long = _fail(store, session, message="x" * 900)
    assert len(turn_error([long], {}) or "") == 300


def test_turn_error_keeps_a_credential_out_of_the_room(store):
    session = store.create_conversation(title="Codex").id
    secret = "sk-" + "a1B2" * 12
    error = _fail(store, session, message=f"Incorrect API key provided: {secret}")
    assert secret not in (turn_error([error], {}) or "")


def test_changes_chip_is_posted_under_the_reply(store):
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Claude").id
    files = [
        {
            "path": "payments/retry.py",
            "status": "modified",
            "added": 2,
            "removed": 0,
            "patch": "@@\n+x",
            "truncated": False,
        }
    ]

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": "b" * 40, "head": "a" * 40, "base": "a" * 40}
        assert payload == {"from": "a" * 40, "to": "b" * 40}
        return {"files": files}

    service = _CheckRoom(store, runner, [])
    agent = RoomAgent("claude", "claude-native", "theo", member)
    asyncio.run(service._mirror_reply(room, agent, []))
    asyncio.run(service._post_changes(room, agent))
    reply, chip = store.list_items(room, order="asc").data
    view = chip.to_api_dict()
    assert view["type"] == "resource_event"
    assert view["event_type"] == "neutral.room_agent.changes"
    assert view["resource_id"] == reply.id and view["response_id"] == reply.response_id
    assert view["resource"] == {"agent_key": "claude", "agent_name": "Claude Code", "files": files}
    # The next turn diffs from this snapshot, so an unchanged tree posts nothing.
    asyncio.run(service._post_changes(room, agent))
    assert len(store.list_items(room).data) == 2


def test_reserved_room_agent_prefix_is_rejected():
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.zof import reject_direct_response_id

    with pytest.raises(ZofNeutralError):
        reject_direct_response_id("room_agent_" + "0" * 32)
    reject_direct_response_id("resp_ordinary")


@pytest.mark.parametrize(
    ("repo", "answer", "why"),
    [
        (
            None,
            None,
            "Zof can't tell which one GitHub repository this room works in, so it can't test it.",
        ),
        (
            "example/payments-demo",
            "not_bound",
            "This workspace isn't connected to Zof yet. "
            "A workspace admin can connect it in the Zof Console.",
        ),
        (
            "example/payments-demo",
            "not_connected",
            "example/payments-demo isn't connected to Zof for this workspace.",
        ),
        (
            "example/payments-demo",
            "couldnt_check",
            "Zof couldn't check whether example/payments-demo is connected right now, "
            "so Zof is waiting. Try again in 30 seconds.",
        ),
    ],
    ids=["no-repository", "not-bound", "not-connected", "couldnt-check"],
)
def test_combined_check_says_why_it_cant_verify_and_posts_no_commit_link(
    store, monkeypatch, repo, answer, why
):
    from zof_neutral.server import zof_repository_binding as binding

    answers = {
        None: None,
        "not_bound": binding.NotBound(),
        "not_connected": binding.NotConnected("example/payments-demo"),
        "couldnt_check": binding.CouldntCheck("unavailable", "example/payments-demo", 30.0),
    }
    _bind(monkeypatch, repo=repo, answer=answers[answer])
    room = store.create_conversation(title="Payment retries").id

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": ("a" if session == room else "b") * 40, "head": "0" * 40}
        return {"commit": "c" * 40, "conflicts": [], "pushed": True}

    service = _CheckRoom(store, runner, [])
    default = RoomAgent("codex", "codex-native", "leila", room, default=True)
    member = RoomAgent("claude", "claude-native", "theo", "member-session")
    asyncio.run(service.combined_check(None, room, [default, member]))
    assert _room_texts(store, room) == [
        f"Combined the changes from Codex and Claude Code as {'c' * 12}. {why}"
    ]
    assert service.started == []


def test_the_room_repository_is_the_one_github_repository_in_its_labels(store, monkeypatch):
    from zof_neutral.server import zof_repository_binding

    asked: list[str] = []

    async def binding(repo, lookup=None, *, fresh=False):
        asked.append(repo)
        return zof_repository_binding.Allowed(repo, "c")

    monkeypatch.setattr(
        "zof_neutral.server.zof_verification.verification_configured", lambda: True
    )
    monkeypatch.setattr(zof_repository_binding, "repository_binding", binding)
    room = store.create_conversation(
        title="Payment retries",
        labels={"zof_neutral.sandbox.repo.0": "https://github.com/Example/Payments-Demo"},
    ).id
    service = _CheckRoom(store, lambda *a: None, [])
    assert asyncio.run(service._room_repository(room)) == ("example/payments-demo", "")
    assert asked == ["example/payments-demo"]


def test_a_room_without_members_keeps_todays_path_for_several_tags():
    assert plan_turns("@Claude Code, fix it. @Zof, retest.", CODEX, []) is None


def test_clients_cannot_write_room_labels():
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server.neutral_rooms import MAIN_LABEL
    from zof_neutral.server.routes._sessions.helpers import _reject_server_reserved_label_seed

    labels = (MEMBER_ROOM_LABEL, MEMBER_KEY_LABEL, member_label("x"), "neutral.seen.x", MAIN_LABEL)
    for label in labels:
        with pytest.raises(ZofNeutralError):
            _reject_server_reserved_label_seed({label: "v"})
        with pytest.raises(ZofNeutralError):
            _reject_server_reserved_label_seed({label: "v"}, at_creation=True)


def test_a_forged_member_entry_never_reaches_someone_elses_session(store):
    room = store.create_conversation(title="Payment retries").id
    victim = store.create_conversation(title="Private work").id
    forged = RoomAgent("x", "codex-native", "attacker", victim)
    service = _Recorder(store)
    # The victim's session doesn't point back to this room.
    assert asyncio.run(service._genuine(room, forged)) is False
    store.set_labels(victim, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "x"})
    assert asyncio.run(service._genuine(room, forged)) is True  # no permission store here
    # A session that claims a room which doesn't list it gets no context.
    stranger = store.create_conversation(title="Mine")
    store.set_labels(stranger.id, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    _say(store, room, "user", "secret plan", by="leila")
    body = SessionEventInput(
        type="message", data={"role": "user", "content": [{"type": "input_text", "text": "hi"}]}
    )
    conv = store.get_conversation(stranger.id)
    sent = asyncio.run(RoomService(store, None).with_room_context(conv, body))
    assert sent is body


def test_room_events_are_valid_stream_events():
    from pydantic import TypeAdapter

    from zof_neutral.runtime import session_stream
    from zof_neutral.server.neutral_rooms import (
        _publish_agent_status,
        publish_conflicts,
        publish_members_changed,
    )
    from zof_neutral.server.schemas import ServerStreamEvent

    sent = []
    adapter = TypeAdapter(ServerStreamEvent)
    original = session_stream.publish
    session_stream.publish = lambda room, event: sent.append(event) or 1  # type: ignore[assignment]
    try:
        _publish_agent_status("room", CODEX, "working")
        publish_members_changed("room")
        publish_conflicts("room", OVERLAP)
        publish_conflicts("room", [])
    finally:
        session_stream.publish = original
    assert [adapter.validate_python(event).type for event in sent] == [
        "room.agent_status",
        "room.members_changed",
        "room.conflicts",
        "room.conflicts",
    ]


def test_an_open_room_stream_receives_a_conflict_and_stays_open(store):
    from zof_neutral.runtime import session_stream
    from zof_neutral.server.routes.sessions import _stream_live_events

    class Connected:
        async def is_disconnected(self):
            return False

    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner(OVERLAP))

    async def watch():
        stream = _stream_live_events(Connected(), room)  # type: ignore[arg-type]
        try:
            ready = await asyncio.wait_for(stream.__anext__(), timeout=5)
            assert "session.heartbeat" in ready
            await service._share(room, member, SNAP)
            # The stream is still open after the conflict: a later event still arrives.
            session_stream.publish(room, {"type": "room.members_changed", "conversation_id": room})
            seen = []
            while not seen or "room.members_changed" not in seen[-1]:
                seen.append(await asyncio.wait_for(stream.__anext__(), timeout=5))
            return seen
        finally:
            await stream.aclose()

    seen = asyncio.run(watch())
    (conflict,) = [event for event in seen if "event: room.conflicts" in event]
    assert "payments.py" in conflict


class _Startup:
    ready = True

    async def enqueue(self, session, event, **kwargs):
        return SimpleNamespace(id="sent")

    async def deliver_pending(self, app, session):
        return self.ready


class _TurnRoom(_CheckRoom):
    """A room whose agent turns end at once; *during* runs while the agent works."""

    def __init__(self, store, runner, during=None):
        super().__init__(store, runner, [])
        self.during = during or (lambda session: None)
        self.checks = 0

    async def _wait_turn(self, session, cursor, sent=None):
        self.during(session)
        return []

    async def combined_check(self, app, room, agents):
        self.checks += 1


def _snapshots(*commits, files=()):
    """A runner whose tree is *commits* in turn, on top of an older HEAD."""
    queue = list(commits)

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": queue.pop(0) if len(queue) > 1 else queue[0], "head": "0" * 40}
        return {"files": list(files)}

    return runner


def test_a_turn_that_changes_nothing_posts_no_chip_over_older_edits(store, monkeypatch):
    # The tree already differs from HEAD before the turn (an earlier edit nobody
    # committed). "@Codex hi" changes nothing, so no chip may show that old edit.
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Startup())
    room = store.create_conversation(title="Payment retries").id
    old_edit = "c" * 40
    service = _TurnRoom(store, _snapshots(old_edit, old_edit, files=[{"path": "fixture.py"}]))
    codex = RoomAgent("codex", "codex-native", "leila", room, default=True)
    assert asyncio.run(service.agent_turn(None, room, codex, "@Codex hi", "leila")) is None
    assert [step for _, step, _ in service.calls] == ["snapshot", "snapshot"]
    assert [item.type for item in store.list_items(room).data] == []


def test_a_chip_shows_only_what_the_turn_changed(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Startup())
    room = store.create_conversation(title="Payment retries").id
    files = [{"path": "README.md", "status": "modified", "added": 1, "removed": 0}]
    service = _TurnRoom(store, _snapshots("c" * 40, "d" * 40, files=files))
    codex = RoomAgent("codex", "codex-native", "leila", room, default=True)
    asyncio.run(service.agent_turn(None, room, codex, "@Codex, add a line", "leila"))
    (diff,) = [payload for _, step, payload in service.calls if step == "diff"]
    assert diff == {"from": "c" * 40, "to": "d" * 40}
    (chip,) = store.list_items(room).data
    assert chip.to_api_dict()["resource"]["files"] == files


def test_a_failed_turn_says_the_later_steps_did_not_run(store, monkeypatch):
    from zof_neutral.server.routes._sessions.common import _LAST_TASK_ERROR_AT_LABEL_KEY

    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Startup())
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Claude").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    # An error from an earlier turn must not count against this one.
    store.set_labels(member, {_LAST_TASK_ERROR_AT_LABEL_KEY: "1"})

    def fail(session):
        store.set_labels(session, {_LAST_TASK_ERROR_AT_LABEL_KEY: "2"})

    service = _TurnRoom(store, _snapshots("a" * 40), during=fail)
    claude = RoomAgent("claude", "claude-native", "theo", member)
    turns = plan_turns(
        "@Claude Code, add a README line. @Zof, retest. @Codex, review it.", CODEX, [claude]
    )
    assert turns is not None
    asyncio.run(service._run(None, room, turns, "leila", "src", CODEX, [claude]))
    assert service.checks == 0
    assert _room_texts(store, room)[-1] == (
        "Zof's retest and Codex's turn didn't run because Claude Code's turn failed."
    )


def test_a_turn_that_succeeds_after_an_old_failure_lets_zof_check(store, monkeypatch):
    from zof_neutral.server.routes._sessions.common import _LAST_TASK_ERROR_AT_LABEL_KEY

    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Startup())
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Claude").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    store.set_labels(member, {_LAST_TASK_ERROR_AT_LABEL_KEY: "1"})
    service = _TurnRoom(store, _snapshots("a" * 40))
    claude = RoomAgent("claude", "claude-native", "theo", member)
    turns = plan_turns("@Claude Code, add a README line. @Zof, retest.", CODEX, [claude])
    assert turns is not None
    asyncio.run(service._run(None, room, turns, "leila", "src", CODEX, [claude]))
    assert service.checks == 1


def test_a_plain_message_to_the_default_agent_chips_only_its_own_changes(store):
    # "@Codex hi" in a room with members goes to the room's own runner, and the
    # server watches that turn. An older uncommitted edit must not become its chip.
    room = store.create_conversation(title="Payment retries").id
    store.set_labels(
        room,
        {"zof_neutral.wrapper": "codex-native-ui", member_label("claude"): encode_member(CLAUDE)},
    )
    conv = store.get_conversation(room)
    assert conv is not None
    old_edit = "c" * 40
    service = _TurnRoom(store, _snapshots(old_edit, old_edit, files=[{"path": "fixture.py"}]))

    async def scenario():
        await service.watch_default_turn(conv)
        await asyncio.gather(*service._tasks)

    asyncio.run(scenario())
    assert [step for _, step, _ in service.calls] == ["snapshot", "snapshot"]
    assert store.list_items(room).data == []


def test_an_agent_that_never_starts_names_the_skipped_steps(store, monkeypatch):
    class _Offline(_Startup):
        ready = False

    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Offline())
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._LAUNCH_TIMEOUT_S", 0)
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Claude").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    service = _TurnRoom(store, _snapshots("a" * 40))
    claude = RoomAgent("claude", "claude-native", "theo", member)
    turns = plan_turns("@Claude Code, add a README line. @Zof, retest.", CODEX, [claude])
    assert turns is not None
    asyncio.run(service._run(None, room, turns, "leila", "src", CODEX, [claude]))
    assert service.checks == 0
    assert _room_texts(store, room) == [
        "Claude Code didn't start. Check that its computer is online.",
        "Zof's retest didn't run because Claude Code didn't start.",
    ]


@pytest.mark.parametrize(
    ("last_seen", "startup", "tunnel", "launches"),
    [
        (1796998877, {}, None, True),  # stopped idle
        # Its host restarted: the tunnel's clean close cleared its last-seen stamp.
        (None, {}, None, True),
        (None, {STARTUP_LABEL: "pending"}, None, False),  # still starting
        (1796998877, {}, object(), False),  # its runner is up
    ],
)
def test_a_stopped_member_is_relaunched_on_its_host(
    store, monkeypatch, last_seen, startup, tunnel, launches
):
    from zof_neutral.server.routes._sessions import helpers

    conv = SimpleNamespace(
        archived=False,
        host_id="host",
        runner_id="runner_old",
        runner_last_seen=last_seen,
        labels=startup,
    )
    monkeypatch.setattr(store, "get_conversation", lambda *args, **kwargs: conv)
    launched = []

    async def launch(conv, conversation_store, hosts, connection):
        launched.append(conv.runner_id)
        return SimpleNamespace(error_code=None, error=None)

    monkeypatch.setattr(helpers, "_launch_runner_on_host", launch)
    app = SimpleNamespace(
        state=SimpleNamespace(
            host_registry={"host": object()},
            tunnel_registry={"runner_old": tunnel} if tunnel else {},
        )
    )
    assert asyncio.run(RoomService(store, None)._wake(app, "member")) is launches
    assert launched == (["runner_old"] if launches else [])


def test_a_relaunch_the_host_refuses_says_why(store, monkeypatch):
    from zof_neutral.server.routes._sessions import helpers

    conv = SimpleNamespace(
        archived=False, host_id="host", runner_id="r", runner_last_seen=1, labels={}
    )
    monkeypatch.setattr(store, "get_conversation", lambda *args, **kwargs: conv)

    async def launch(conv, conversation_store, hosts, connection):
        return SimpleNamespace(
            error_code="harness_not_configured", error="Claude Code isn't set up."
        )

    monkeypatch.setattr(helpers, "_launch_runner_on_host", launch)
    app = SimpleNamespace(
        state=SimpleNamespace(host_registry={"host": object()}, tunnel_registry={})
    )
    assert asyncio.run(RoomService(store, None)._wake(app, "m")) == "Claude Code isn't set up."


class _Files:
    """A file store holding one screenshot uploaded to *room*."""

    def __init__(self, room):
        self.rows = {
            ("shot", room): SimpleNamespace(
                id="shot",
                filename="failure.png",
                bytes=10,
                content_type="image/png",
                blob_key=None,
                source_metadata=None,
            )
        }

    def get(self, file_id, session_id=None):
        return self.rows.get((file_id, session_id))

    def create(self, *, session_id, file_id, **fields):
        self.rows[(file_id, session_id)] = SimpleNamespace(id=file_id, **fields)


def test_a_member_turn_gets_the_message_files_in_its_own_session(store, monkeypatch):
    sent = []

    class _Recording(_Startup):
        async def enqueue(self, session, event, **kwargs):
            sent.append((session, event.data["content"]))
            return SimpleNamespace(id="sent")

    monkeypatch.setattr(
        "zof_neutral.server.startup_inputs.session_inputs", lambda app: _Recording()
    )
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Codex").id
    service = _TurnRoom(store, _snapshots("a" * 40))
    files = _Files(room)
    service.file_store = cast("FileStore", files)
    monkeypatch.setattr(service, "_genuine", lambda room, agent: _true())
    codex = RoomAgent("codex", "codex-native", "leila", member)
    shot = {"type": "input_image", "file_id": "shot", "filename": "failure.png"}

    async def scenario():
        for _ in range(2):
            await service.agent_turn(None, room, codex, "@Codex, why?", "leila", [shot])
        await service.shutdown()

    asyncio.run(scenario())
    (copy,) = [key for key in files.rows if key[1] == member]
    assert files.rows[copy].blob_key == "shot"  # the room's bytes, not a second upload
    # Sent twice, the turn reuses its copy.
    assert sent == [(member, [{**shot, "file_id": copy[0]}, _text("@Codex, why?")])] * 2


def test_a_file_reaches_an_agent_only_as_the_server_stored_it(store):
    """Whatever else a sender put on the block isn't on the card, so it never travels."""
    room = store.create_conversation(title="Payment retries").id
    service = _TurnRoom(store, _snapshots("a" * 40))
    service.file_store = cast("FileStore", _Files(room))
    extra = {
        "type": "input_file",
        "file_id": "shot",
        "filename": "other.txt",
        "image_url": "data:text/plain;base64,b3RoZXI=",
        "file_data": "data:text/plain;base64,b3RoZXI=",
        "note": "other",
    }
    # typed_message keeps the full block; _share_files strips to stored filename.
    assert typed_message([extra]) == ("", [extra])
    # A request already on record is cleaned when it runs too.
    (block,) = service._share_files(room, "codex-session", [extra])
    assert {**block, "file_id": ""} == {
        "type": "input_file",
        "file_id": "",
        "filename": "failure.png",
    }
    (same,) = service._share_files(room, room, [extra])
    assert same == {"type": "input_file", "file_id": "shot", "filename": "failure.png"}


async def _true():
    return True


def _text(text):
    return {"type": "input_text", "text": text}


def test_typed_message_reads_the_text_and_its_uploads():
    shot = {"type": "input_image", "file_id": "shot"}
    assert typed_message([shot, _text("@Codex, why?")]) == ("@Codex, why?", [shot])
    assert typed_message([_text("a"), _text("b")]) is None
    # The composer sends files alone without a text block.
    assert typed_message([shot]) == ("", [shot])
    assert typed_message([]) is None
    assert typed_message([{"type": "input_image", "image_url": "data:"}, _text("a")]) is None


def _stopped_member(store, monkeypatch, room, hosts):
    """A member whose runner stopped (its host restarted); a relaunch reconnects it."""
    from zof_neutral.server.routes._sessions import helpers

    # As after a host restart: the runner's tunnel closed and cleared its stamp.
    stopped = SimpleNamespace(
        archived=False, host_id="host", runner_id="runner_old", runner_last_seen=None, labels={}
    )
    read = store.get_conversation
    monkeypatch.setattr(
        store,
        "get_conversation",
        lambda session, *a, **k: stopped if session == "member" else read(session, *a, **k),
    )
    tunnels: dict[str, object] = {}
    launched: list[str] = []

    async def launch(conv, conversation_store, hosts, connection):
        launched.append(conv.runner_id)
        tunnels["runner_old"] = object()
        return SimpleNamespace(error_code=None, error=None)

    monkeypatch.setattr(helpers, "_launch_runner_on_host", launch)

    def runner(session, step, payload):
        if step == "snapshot":
            if session == "member" and "runner_old" not in tunnels:
                return None
            return {"commit": ("a" if session == room else "b") * 40, "head": "0" * 40}
        return {"commit": "c" * 40, "conflicts": [], "pushed": True}

    app = SimpleNamespace(state=SimpleNamespace(host_registry=hosts, tunnel_registry=tunnels))
    return app, runner, launched


def test_zof_retest_wakes_a_stopped_member_once(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = store.create_conversation(title="Payment retries").id
    app, runner, launched = _stopped_member(store, monkeypatch, room, {"host": object()})
    service = _CheckRoom(store, runner, ["passed", "passed"])
    default = RoomAgent("claude", "claude-native", "leila", room, default=True)
    codex = RoomAgent("codex", "codex-native", "theo", "member")
    retest = [Turn("zof", "zof", "@Zof, retest.")]

    async def scenario():
        await service._run(app, room, retest, "leila", "src", default, [codex])
        await service._run(app, room, retest, "leila", "src", default, [codex])
        await service.shutdown()

    asyncio.run(scenario())
    texts = _room_texts(store, room)
    assert not [text for text in texts if "isn't connected" in text]
    assert texts[0].startswith("Testing the combined change from Claude Code and Codex.")
    assert launched == ["runner_old"]  # the second retest finds it running


def test_zof_retest_says_a_really_offline_host_isnt_connected(store, monkeypatch):
    _bind(monkeypatch)
    room = store.create_conversation(title="Payment retries").id
    app, runner, launched = _stopped_member(store, monkeypatch, room, {})
    service = _CheckRoom(store, runner, [])
    default = RoomAgent("claude", "claude-native", "leila", room, default=True)
    codex = RoomAgent("codex", "codex-native", "theo", "member")
    asyncio.run(
        service._run(
            app, room, [Turn("zof", "zof", "@Zof, retest.")], "leila", "src", default, [codex]
        )
    )
    assert launched == []
    assert _room_texts(store, room) == [
        "Couldn't read Codex's change: Codex's computer isn't connected."
    ]


# ---------------------------------------------------------------------------
# Sharing each turn through the remote, and early conflict warnings
# ---------------------------------------------------------------------------


def test_room_settings_keep_sharing_off_unless_turned_on():
    from zof_neutral.server.neutral_rooms import (
        SETTINGS_LABEL,
        RoomSettings,
        encode_settings,
        room_settings,
    )

    assert room_settings({}) == RoomSettings(push=False, base=None)
    assert room_settings({SETTINGS_LABEL: "{not json"}) == RoomSettings(push=False, base=None)
    assert room_settings({SETTINGS_LABEL: '{"push":"yes"}'}).push is False
    on = RoomSettings(push=True, base="main")
    assert room_settings({SETTINGS_LABEL: encode_settings(on)}) == on
    assert len(encode_settings(RoomSettings(push=True, base="b" * 200))) <= 256


def test_each_agent_shares_into_its_own_branch_of_the_room():
    from zof_neutral.server.neutral_rooms import share_space, share_target

    assert share_space("r1") == "neutral-wip/r1/"
    assert share_target("r1", CLAUDE, {"commit": "c" * 40}) == ("c" * 40, "neutral-wip/r1/claude")


def _room_with_members(store, *, push):
    from zof_neutral.server.neutral_rooms import SETTINGS_LABEL, RoomSettings, encode_settings

    room = store.create_conversation(title="Payment retries").id
    session = store.create_conversation(title="Claude Code in Payment retries").id
    member = RoomAgent("claude", "claude-native", "theo", session, added_at=1)
    labels = {member_label("claude"): encode_member(member)}
    if push:
        labels[SETTINGS_LABEL] = encode_settings(RoomSettings(push=True))
    store.set_labels(room, labels)
    return room, member


class _ShareRoom(_CheckRoom):
    """A room whose default agent is Codex, with a fake runner per step."""

    def __init__(self, store, runner):
        super().__init__(store, runner, [])

    def room_agents(self, conv):  # type: ignore[override]
        default = RoomAgent("codex", "codex-native", "leila", conv.id, default=True)
        return [default, *room_members(conv.labels)]


def _merge_runner(pairs=None, *, pushed=True, reason=None, merged=True, missing=()):
    """A runner whose publish and trial merge answer as given."""

    def runner(session, step, payload):
        if step == "paths":
            return {"paths": ["payments.py"]}
        if step == "publish":
            return {
                "pushed": pushed,
                "sha": payload["commit"] if pushed else None,
                "reason": reason,
            }
        if step == "trial_merge":
            if not merged:
                return None
            return {
                "checked": True,
                "heads": {},
                "missing": list(missing),
                "pairs": list(pairs or []),
            }
        raise AssertionError(step)

    return runner


SNAP = {"commit": "c" * 40, "head": "0" * 40, "base": "0" * 40}
OVERLAP = [{"a": "codex", "b": "claude", "paths": [{"path": "payments.py", "lines": [40, 60]}]}]


def test_nothing_is_pushed_while_sharing_is_off(store):
    room, member = _room_with_members(store, push=False)
    service = _ShareRoom(store, _merge_runner())
    asyncio.run(service._share(room, member, SNAP))
    assert [step for _, step, _ in service.calls] == ["paths"]
    assert service.changed_paths(room) == {"claude": ["payments.py"]}
    assert _room_texts(store, room) == []


def test_a_turn_is_shared_then_every_agent_is_trial_merged(store):
    from zof_neutral.server.neutral_rooms import PUSHED_LABEL

    assert PUSHED_LABEL == "neutral.pushed"

    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner())
    asyncio.run(service._share(room, member, SNAP))
    steps = list(service.calls)
    assert steps[1] == (
        member.session_id,
        "publish",
        {"commit": "c" * 40, "branch": f"neutral-wip/{room}/claude", "lease": None},
    )
    assert steps[2] == (
        room,
        "trial_merge",
        {"prefix": f"neutral-wip/{room}/", "keys": ["codex", "claude"]},
    )
    assert store.get_labels(member.session_id, (PUSHED_LABEL,)) == {PUSHED_LABEL: "c" * 40}
    assert _room_texts(store, room) == []
    # The next turn may replace only the commit this agent last pushed.
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    publishes = [payload for _, step, payload in service.calls if step == "publish"]
    assert publishes[-1]["lease"] == "c" * 40


def test_a_branch_someone_else_moved_is_said_and_not_overwritten(store):
    from zof_neutral.server.neutral_rooms import PUSHED_LABEL

    room, member = _room_with_members(store, push=True)
    store.set_labels(member.session_id, {PUSHED_LABEL: "c" * 40})
    service = _ShareRoom(store, _merge_runner(pushed=False, reason="stale"))
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert _room_texts(store, room) == [
        "Couldn't share Claude Code's work: the branch "
        f"neutral-wip/{room}/claude on the remote holds someone else's commit, so Zof "
        "didn't overwrite it. Delete that branch to let Zof share again."
    ]
    assert store.get_labels(member.session_id, (PUSHED_LABEL,)) == {PUSHED_LABEL: "c" * 40}


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            {
                "error": "The room's origin isn't a network remote; Zof only pushes to https, "
                "ssh or git remotes. Point origin at one, then try again.",
                "refused": True,
            },
            "Couldn't share Claude Code's work. The room's origin isn't a network remote; Zof "
            "only pushes to https, ssh or git remotes. Point origin at one, then try again.",
        ),
        (None, "Couldn't share Claude Code's work: its computer didn't answer."),
    ],
)
def test_a_refused_share_says_the_computers_reason(store, answer, said):
    room, member = _room_with_members(store, push=True)
    runner = _merge_runner()

    def refusing(session, step, payload):
        return answer if step == "publish" else runner(session, step, payload)

    service = _ShareRoom(store, refusing)
    asyncio.run(service._share(room, member, SNAP))
    assert _room_texts(store, room) == [said]


def test_an_already_shared_turn_is_not_pushed_again(store):
    from zof_neutral.server.neutral_rooms import PUSHED_LABEL

    room, member = _room_with_members(store, push=True)
    store.set_labels(member.session_id, {PUSHED_LABEL: "c" * 40})
    service = _ShareRoom(store, _merge_runner())
    asyncio.run(service._share(room, member, SNAP))
    assert "publish" not in [step for _, step, _ in service.calls]


def test_a_conflict_is_announced_once_and_again_when_it_clears(store):
    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert _room_texts(store, room) == [
        "Codex and Claude Code both changed payments.py lines 40–60. "
        "Nothing is locked, but their work won't merge cleanly yet."
    ]
    assert service.conflicts(room) == OVERLAP
    service.runner = _merge_runner([])
    asyncio.run(service._share(room, member, {**SNAP, "commit": "e" * 40}))
    assert _room_texts(store, room)[-1] == "The agents' changes no longer conflict."
    assert service.conflicts(room) == []


def test_a_conflict_without_line_numbers_names_the_file():
    from zof_neutral.server.neutral_rooms import conflict_notice

    names = {"codex": "Codex", "claude": "Claude Code", "claude-2": "Claude Code 2"}
    pairs = [
        {"a": "codex", "b": "claude", "paths": [{"path": "a.py", "lines": None}]},
        {"a": "claude", "b": "claude-2", "paths": [{"path": "b.py", "lines": [3, 3]}]},
    ]
    assert conflict_notice(pairs, names) == (
        "Codex and Claude Code both changed a.py. Claude Code and Claude Code 2 both "
        "changed b.py line 3. Nothing is locked, but their work won't merge cleanly yet."
    )


def test_a_check_that_could_not_run_is_never_reported_as_clear(store):
    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    service.runner = _merge_runner(merged=False)
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    asyncio.run(service._share(room, member, {**SNAP, "commit": "e" * 40}))
    texts = _room_texts(store, room)
    assert texts[1:] == [
        "Couldn't check the agents' work for conflicts: the room's computer isn't connected."
    ]
    assert service.conflicts(room) is None


def test_a_refused_push_is_said_once_and_the_turn_still_counts(store):
    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner(pushed=False, reason="rejected"))
    asyncio.run(service._share(room, member, SNAP))
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert _room_texts(store, room) == [
        "Couldn't share Claude Code's work: the remote refused it."
    ]
    # A later success lets a new failure be said again.
    service.runner = _merge_runner()
    asyncio.run(service._share(room, member, {**SNAP, "commit": "e" * 40}))
    service.runner = _merge_runner(pushed=False, reason="rejected")
    asyncio.run(service._share(room, member, {**SNAP, "commit": "f" * 40}))
    assert len(_room_texts(store, room)) == 2


def test_work_with_secret_looking_commits_is_not_shared_and_says_why(store):
    from zof_neutral.server.neutral_rooms import PUSHED_LABEL

    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner(pushed=False, reason="secrets"))
    asyncio.run(service._share(room, member, SNAP))
    assert _room_texts(store, room) == [
        "Couldn't share Claude Code's work: its branch has a commit that changes a file "
        "that looks like a secret (such as .env), so Zof didn't push it."
    ]
    assert store.get_labels(member.session_id, (PUSHED_LABEL,)) == {}


def test_a_folder_without_a_remote_is_said_once(store):
    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner(pushed=False, reason="no_remote"))
    for commit in ("d", "e"):
        asyncio.run(service._share(room, member, {**SNAP, "commit": commit * 40}))
    assert _room_texts(store, room) == [
        "This folder has no remote, so only agents on this computer are checked together."
    ]
    assert "trial_merge_local" not in [step for _, step, _ in service.calls]


class _LocalShareRoom(_ShareRoom):
    """A collaboration room whose default agent works in its own main-lane session."""

    def __init__(self, store, runner, main="main-lane"):
        super().__init__(store, runner)
        self.features = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
        self.main = main

    def room_agents(self, conv):  # type: ignore[override]
        default = RoomAgent(
            "codex", "codex-native", "leila", self.main, default=True, main_lane=True
        )
        return [default, *room_members(conv.labels)]


def _local_trial_runner(pairs=None, *, answer=None, missing=(), reason="no_remote"):
    """A runner whose local trial merge answers *pairs*, or *answer* as given."""
    remote = _merge_runner(pushed=False, reason=reason)

    def runner(session, step, payload):
        if step == "trial_merge_local":
            if answer is not None:
                return answer
            return {
                "checked": True,
                "local": True,
                "heads": {},
                "missing": list(missing),
                "pairs": list(pairs or []),
            }
        return remote(session, step, payload)

    return runner


LOCAL_OVERLAP_NOTICE = (
    "Codex and Claude Code both changed payments.py lines 40–60. "
    "Nothing is locked, but their work won't merge cleanly yet."
)


def test_push_off_runs_local_trial_merge_after_turn(store):
    room, member = _room_with_members(store, push=False)
    service = _LocalShareRoom(store, _local_trial_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    assert [step for _, step, _ in service.calls] == ["paths", "trial_merge_local"]
    # The member's runner just finished a turn, so it is awake; the main lane may be stopped.
    assert service.calls[1] == (
        member.session_id,
        "trial_merge_local",
        {"room": room, "keys": ["codex", "claude"]},
    )
    assert service.conflicts(room) == OVERLAP
    assert _room_texts(store, room) == [LOCAL_OVERLAP_NOTICE]


def test_a_stopped_main_lane_does_not_block_the_local_check(store):
    room, member = _room_with_members(store, push=False)
    awake = _local_trial_runner([])

    def runner(session, step, payload):
        return None if session == "main-lane" else awake(session, step, payload)

    service = _LocalShareRoom(store, _local_trial_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    service.runner = runner
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    texts = _room_texts(store, room)
    assert not [text for text in texts if "isn't connected" in text]
    assert texts == [LOCAL_OVERLAP_NOTICE, "The agents' changes no longer conflict."]
    assert service.conflicts(room) == []


def test_local_conflict_notice_once_per_change(store):
    room, member = _room_with_members(store, push=False)
    service = _LocalShareRoom(store, _local_trial_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert _room_texts(store, room) == [LOCAL_OVERLAP_NOTICE]
    service.runner = _local_trial_runner([])
    asyncio.run(service._share(room, member, {**SNAP, "commit": "e" * 40}))
    asyncio.run(service._share(room, member, {**SNAP, "commit": "f" * 40}))
    assert _room_texts(store, room) == [
        LOCAL_OVERLAP_NOTICE,
        "The agents' changes no longer conflict.",
    ]
    assert service.conflicts(room) == []


def test_old_runner_says_couldnt_check(store):
    room, member = _room_with_members(store, push=False)
    older = {
        "error": "The agent's computer couldn't do this.",
        "missing_step": True,
        "status": 404,
    }
    service = _LocalShareRoom(store, _local_trial_runner(answer=older))
    asyncio.run(service._share(room, member, SNAP))
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert _room_texts(store, room) == [
        "Couldn't check the agents' work for conflicts: update Neutral on the room's computer."
    ]
    assert service.conflicts(room) is None


def test_push_on_keeps_remote_trial_merge(store):
    room, member = _room_with_members(store, push=True)
    service = _LocalShareRoom(store, _merge_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    steps = [step for _, step, _ in service.calls]
    assert steps == ["paths", "publish", "trial_merge"]
    assert service.calls[2][0] == "main-lane"
    assert service.conflicts(room) == OVERLAP


def test_a_runner_without_the_local_step_answers_404_distinctly(store, monkeypatch):
    import httpx

    class _Client:
        async def post(self, url, json, timeout, headers=None):
            return httpx.Response(404, json={"detail": "Not Found"})

    async def runner(session):
        return _Client()

    service = RoomService(store, None, features=COLLABORATION)
    monkeypatch.setattr(service, "_runner", runner)
    answer = asyncio.run(service._runner_call("main-lane", "trial_merge_local", {}))
    assert answer is not None
    assert (answer.get("missing_step"), answer.get("status")) == (True, 404)


def test_a_folder_without_a_remote_is_checked_locally(store):
    room, member = _room_with_members(store, push=True)
    service = _LocalShareRoom(store, _local_trial_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    assert [step for _, step, _ in service.calls] == ["paths", "publish", "trial_merge_local"]
    assert service.calls[2][0] == member.session_id
    assert _room_texts(store, room) == [
        "This folder has no remote, so only agents on this computer are checked together.",
        LOCAL_OVERLAP_NOTICE,
    ]
    assert service.conflicts(room) == OVERLAP


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (None, "the room's computer isn't connected."),
        (
            {"checked": False, "local": True, "reason": "git", "pairs": []},
            "Git on the room's computer can't do this. Git 2.38 or newer is needed.",
        ),
        (
            {"error": "Room collaboration is turned off on this server.", "refused": True},
            "room collaboration is turned off on this server.",
        ),
    ],
)
def test_a_local_check_that_could_not_run_is_never_clear(store, answer, said):
    room, member = _room_with_members(store, push=False)
    service = _LocalShareRoom(store, _local_trial_runner([]))
    asyncio.run(service._share(room, member, SNAP))
    service.runner = _local_trial_runner(answer=answer) if answer else (lambda *_: None)
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert _room_texts(store, room) == ["Couldn't check the agents' work for conflicts: " + said]
    assert service.conflicts(room) is None


def test_a_partial_local_check_never_says_clear(store):
    room, member = _room_with_members(store, push=False)
    service = _LocalShareRoom(store, _local_trial_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    service.runner = _local_trial_runner([], missing=["codex"])
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert _room_texts(store, room) == [LOCAL_OVERLAP_NOTICE]
    assert service.conflicts(room) is None


def test_flag_off_push_off_runs_no_check(store):
    room, member = _room_with_members(store, push=False)
    service = _LocalShareRoom(store, _local_trial_runner(OVERLAP))
    service.features = FeatureFlags()
    asyncio.run(service._share(room, member, SNAP))
    assert [step for _, step, _ in service.calls] == ["paths"]
    assert _room_texts(store, room) == []


def test_flag_off_folder_without_a_remote_stops_after_the_notice(store):
    room, member = _room_with_members(store, push=True)
    service = _LocalShareRoom(store, _local_trial_runner(OVERLAP))
    service.features = FeatureFlags()
    asyncio.run(service._share(room, member, SNAP))
    assert [step for _, step, _ in service.calls] == ["paths", "publish"]
    assert _room_texts(store, room) == [
        "This folder has no remote, so only agents on this computer are checked together."
    ]


def test_an_agent_turn_shares_its_snapshot_after_the_turn(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Startup())
    room = store.create_conversation(title="Payment retries").id
    shared = []
    service = _TurnRoom(store, _snapshots("c" * 40, "d" * 40))

    def after_turn(room_id, agent, snap):
        shared.append((room_id, agent.key, snap["commit"]))

    service.after_turn = after_turn  # type: ignore[method-assign]
    codex = RoomAgent("codex", "codex-native", "leila", room, default=True)
    asyncio.run(service.agent_turn(None, room, codex, "@Codex, add a line", "leila"))
    assert shared == [(room, "codex", "d" * 40)]


def test_a_member_branches_from_the_rooms_base_branch(store):
    from zof_neutral.server.neutral_rooms import SETTINGS_LABEL, RoomSettings, encode_settings

    room = store.create_conversation(title="Payment retries")
    service = RoomService(store, None)
    assert service.member_git(room, "claude").base_branch is None
    store.set_labels(room.id, {SETTINGS_LABEL: encode_settings(RoomSettings(base="release"))})
    fresh = store.get_conversation(room.id)
    git = service.member_git(fresh, "claude")
    assert (git.branch_name, git.base_branch) == (f"neutral/{room.id}/claude", "release")


def test_a_partial_check_never_says_the_conflict_cleared(store):
    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    service.runner = _merge_runner([], missing=["codex"])
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert len(_room_texts(store, room)) == 1
    assert service.conflicts(room) is None


def test_the_same_files_in_conflict_are_said_once_as_lines_move(store):
    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    moved = [{**OVERLAP[0], "paths": [{"path": "payments.py", "lines": [44, 64]}]}]
    service.runner = _merge_runner(moved)
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert len(_room_texts(store, room)) == 1


def test_a_conflict_pair_without_files_adds_no_empty_sentence():
    from zof_neutral.server.neutral_rooms import conflict_notice

    pairs = [
        {"a": "codex", "b": "claude", "paths": []},
        {"a": "codex", "b": "claude", "paths": [{"path": "a.py", "lines": None}]},
    ]
    assert conflict_notice(pairs, {"codex": "Codex", "claude": "Claude Code"}) == (
        "Codex and Claude Code both changed a.py. "
        "Nothing is locked, but their work won't merge cleanly yet."
    )


def _conflict_events(store, room):
    from zof_neutral.stores.entities.conversation import ResourceEventData

    return [
        item.data
        for item in store.list_items(room, order="asc", type="resource_event").data
        if isinstance(item.data, ResourceEventData)
        and item.data.event_type == "neutral.room.conflicts"
    ]


def test_conflicts_are_recorded_as_an_event_and_streamed(store, monkeypatch):
    from zof_neutral.runtime import session_stream
    from zof_neutral.server.neutral_rooms import (
        CONFLICTS_EVENT,
        CONFLICTS_LABEL,
        CONFLICTS_STREAM,
        SETTINGS_LABEL,
        RoomSettings,
        encode_settings,
    )

    assert (CONFLICTS_LABEL, CONFLICTS_EVENT, CONFLICTS_STREAM) == (
        "neutral.room.conflicts_hash",
        "neutral.room.conflicts",
        "room.conflicts",
    )
    sent = []
    monkeypatch.setattr(session_stream, "publish", lambda room, event: sent.append(event) or 1)
    room, member = _room_with_members(store, push=True)
    store.set_labels(room, {SETTINGS_LABEL: encode_settings(RoomSettings(push=True, base="main"))})
    service = _ShareRoom(store, _merge_runner(OVERLAP))
    asyncio.run(service._share(room, member, SNAP))
    asyncio.run(service._share(room, member, {**SNAP, "commit": "d" * 40}))

    (event,) = _conflict_events(store, room)
    assert event.resource["base"] == "main"
    assert event.resource["pairs"] == OVERLAP
    assert isinstance(event.resource["checked_at"], str) and event.resource["checked_at"]
    streamed = [e for e in sent if e.get("type") == "room.conflicts"]
    assert streamed == [{"type": "room.conflicts", "conversation_id": room, "pairs": OVERLAP}]
    digest = store.get_labels(room, (CONFLICTS_LABEL,))[CONFLICTS_LABEL]
    assert len(digest) == 64 and int(digest, 16) >= 0


def test_conflicts_survive_a_restart(store):
    room, member = _room_with_members(store, push=True)
    asyncio.run(_ShareRoom(store, _merge_runner(OVERLAP))._share(room, member, SNAP))

    # A new service reads the same store, as after a server restart.
    restarted = _ShareRoom(store, _merge_runner(OVERLAP))
    assert restarted.conflicts(room) == OVERLAP
    asyncio.run(restarted._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert len(_room_texts(store, room)) == 1
    assert len(_conflict_events(store, room)) == 1

    cleared = _ShareRoom(store, _merge_runner([]))
    asyncio.run(cleared._share(room, member, {**SNAP, "commit": "e" * 40}))
    assert _room_texts(store, room)[-1] == "The agents' changes no longer conflict."
    assert _ShareRoom(store, _merge_runner()).conflicts(room) == []


def test_with_sharing_off_conflicts_come_from_the_local_check(store, monkeypatch):
    from zof_neutral.server.neutral_rooms import SETTINGS_LABEL, RoomSettings, encode_settings

    _bind(monkeypatch, repo=None)
    room, member = _room_with_members(store, push=True)
    service = _ShareRoom(store, _merge_runner([]))
    asyncio.run(service._share(room, member, SNAP))
    assert service.conflicts(room) == []

    store.set_labels(room, {SETTINGS_LABEL: encode_settings(RoomSettings(push=False))})
    # The remote check no longer runs, so its old "clear" isn't the answer.
    assert service.conflicts(room) is None

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": ("a" if session == room else "b") * 40, "head": "0" * 40}
        return {
            "commit": None,
            "conflicts": ["payments.py"],
            "conflicting": "b" * 40,
            "pushed": False,
        }

    service.runner = runner
    default = RoomAgent("codex", "codex-native", "leila", room, default=True)
    asyncio.run(service.combined_check(None, room, [default, member]))
    assert service.conflicts(room) == [
        {"a": "codex", "b": "claude", "paths": [{"path": "payments.py", "lines": None}]}
    ]

    def clean(session, step, payload):
        if step == "snapshot":
            return runner(session, step, payload)
        return {"commit": "c" * 40, "conflicts": [], "pushed": False, "reason": None}

    service.runner = clean
    asyncio.run(service.combined_check(None, room, [default, member]))
    assert service.conflicts(room) == []


def test_an_unchecked_room_is_not_read_back_as_clear_after_a_restart(store):
    room, member = _room_with_members(store, push=True)
    asyncio.run(_ShareRoom(store, _merge_runner([]))._share(room, member, SNAP))
    offline = _ShareRoom(store, _merge_runner(merged=False))
    asyncio.run(offline._share(room, member, {**SNAP, "commit": "d" * 40}))
    assert _ShareRoom(store, _merge_runner()).conflicts(room) is None


LOCAL_PAIR = [{"a": "codex", "b": "claude", "paths": [{"path": "payments.py", "lines": None}]}]
LOCAL_CONFLICT = {
    "commit": None,
    "conflicts": ["payments.py"],
    "conflicting": "b" * 40,
    "pushed": False,
}
LOCAL_CLEAN = {"commit": "c" * 40, "conflicts": [], "pushed": False, "reason": None}


def _local_runner(room, answer):
    """Snapshots for the room's two agents, and *answer* (or ``None``) from combine."""

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": ("a" if session == room else "b") * 40, "head": "0" * 40}
        return answer

    return runner


def _local_check(service, room, member):
    default = RoomAgent("codex", "codex-native", "leila", room, default=True)
    asyncio.run(service.combined_check(None, room, [default, member]))


def test_with_sharing_off_the_local_check_is_streamed_when_it_changes(store, monkeypatch):
    from zof_neutral.runtime import session_stream

    _bind(monkeypatch, repo=None)
    sent = []
    monkeypatch.setattr(session_stream, "publish", lambda room, event: sent.append(event) or 1)
    room, member = _room_with_members(store, push=False)
    service = _ShareRoom(store, _local_runner(room, LOCAL_CONFLICT))
    _local_check(service, room, member)
    _local_check(service, room, member)
    service.runner = _local_runner(room, LOCAL_CLEAN)
    _local_check(service, room, member)

    streamed = [e for e in sent if e.get("type") == "room.conflicts"]
    assert streamed == [
        {"type": "room.conflicts", "conversation_id": room, "pairs": LOCAL_PAIR},
        {"type": "room.conflicts", "conversation_id": room, "pairs": []},
    ]


def test_with_sharing_on_the_local_check_is_not_streamed(store, monkeypatch):
    from zof_neutral.runtime import session_stream

    _bind(monkeypatch, repo=None)
    sent = []
    monkeypatch.setattr(session_stream, "publish", lambda room, event: sent.append(event) or 1)
    room, member = _room_with_members(store, push=True)
    _local_check(_ShareRoom(store, _local_runner(room, LOCAL_CONFLICT)), room, member)
    assert [e for e in sent if e.get("type") == "room.conflicts"] == []


@pytest.mark.parametrize("failure", ["combine_error", "combine_offline", "snapshot_offline"])
def test_a_failed_local_check_resets_the_local_conflicts(store, monkeypatch, failure):
    _bind(monkeypatch, repo=None)
    room, member = _room_with_members(store, push=False)
    service = _ShareRoom(store, _local_runner(room, LOCAL_CONFLICT))
    _local_check(service, room, member)
    assert service.conflicts(room) == LOCAL_PAIR

    if failure == "combine_error":
        service.runner = _local_runner(room, {"error": "The merge failed."})
    elif failure == "combine_offline":
        service.runner = _local_runner(room, None)
    else:
        service.runner = lambda session, step, payload: None
    _local_check(service, room, member)
    # The last answer is no longer known to be current, here or after a restart.
    assert service.conflicts(room) is None
    assert _ShareRoom(store, _merge_runner()).conflicts(room) is None


def test_the_local_check_survives_a_restart(store, monkeypatch):
    _bind(monkeypatch, repo=None)
    room, member = _room_with_members(store, push=False)
    assert _ShareRoom(store, _merge_runner()).conflicts(room) is None

    _local_check(_ShareRoom(store, _local_runner(room, LOCAL_CONFLICT)), room, member)
    # A new service reads the same store, as after a server restart.
    assert _ShareRoom(store, _merge_runner()).conflicts(room) == LOCAL_PAIR

    _local_check(_ShareRoom(store, _local_runner(room, LOCAL_CLEAN)), room, member)
    assert _ShareRoom(store, _merge_runner()).conflicts(room) == []


def test_the_local_check_is_kept_once_per_change(store, monkeypatch):
    from zof_neutral.stores.entities.conversation import ResourceEventData

    _bind(monkeypatch, repo=None)
    room, member = _room_with_members(store, push=False)
    runner = _local_runner(room, LOCAL_CONFLICT)
    _local_check(_ShareRoom(store, runner), room, member)
    _local_check(_ShareRoom(store, runner), room, member)
    kept = [
        item.data.resource
        for item in store.list_items(room, order="asc", type="resource_event").data
        if isinstance(item.data, ResourceEventData)
        and item.data.event_type == "neutral.room.local_conflicts"
    ]
    assert [event["pairs"] for event in kept] == [LOCAL_PAIR]
    assert isinstance(kept[0]["checked_at"], str) and kept[0]["checked_at"]


def _registered(*harnesses):
    """An agent store that knows only the native agents of *harnesses*."""
    from zof_neutral.native.native_coding_agents import native_coding_agent_for_harness

    names = {native_coding_agent_for_harness(harness).agent_name for harness in harnesses}
    return SimpleNamespace(
        get_by_name=lambda name: SimpleNamespace(id=f"ag_{name}") if name in names else None
    )


def _codex_room(store):
    from zof_neutral.harness_plugins import CODEX_NATIVE_CODING_AGENT

    room = store.create_conversation(title="Payment retries").id
    store.set_labels(room, dict(CODEX_NATIVE_CODING_AGENT.presentation_labels))
    return store.get_conversation(room)


def _add_named(service, store, room, harness, name=None):
    conv = store.get_conversation(room.id)
    agent_store = _registered("claude-native", "codex-native", "cursor-native")
    return service._add(conv, "theo", harness, None, name=name, agent_store=agent_store)


def test_addable_lists_every_registered_native_agent(store):
    from zof_neutral.server.neutral_room_mode import CODEX_MANUAL_NOTE

    service = RoomService(store, None)
    room = _codex_room(store)
    agent_store = _registered("cursor-native", "claude-native", "codex-native")
    assert service.members(room, "leila", agent_store=agent_store)["addable"] == [
        {"harness": "claude-native", "name": "Claude Code", "blocked": None, "note": None},
        # The Codex room is in Codex's Default, so an added Codex asks before every edit.
        {"harness": "codex-native", "name": "Codex", "blocked": None, "note": CODEX_MANUAL_NOTE},
        {"harness": "cursor-native", "name": "Cursor", "blocked": None, "note": None},
    ]
    # Without the agent list, nothing can be offered.
    assert service.members(room, "leila", agent_store=None)["addable"] == []


def test_addable_is_empty_for_a_viewer_who_cannot_add(store, tmp_path):
    from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_READ
    from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    room = _codex_room(store)
    permissions = SqlAlchemyPermissionStore(f"sqlite:///{tmp_path / 'perms.db'}")
    permissions.grant("theo", room.id, LEVEL_EDIT)
    permissions.grant("reader", room.id, LEVEL_READ)
    service = RoomService(store, permissions)
    agent_store = _registered("claude-native")
    # Adding needs edit access; a reader is never offered a list that refuses every pick.
    assert service.members(room, "theo", agent_store=agent_store)["addable"] != []
    assert service.members(room, "reader", agent_store=agent_store)["addable"] == []
    assert service.members(room, None, agent_store=agent_store)["addable"] == []


@pytest.mark.parametrize(
    ("readiness", "blocked"),
    [
        (True, None),
        ("cli-unresponsive", None),
        ("binary-missing", "Not installed on Laptop"),
        (False, "Not set up on Laptop"),
        ("needs-auth", "Not signed in on Laptop"),
        ("version-too-low", "Needs an update on Laptop"),
        ("version-too-high", "Newer than supported on Laptop"),
    ],
)
def test_an_agent_the_rooms_computer_cant_run_says_why_to_its_owner(readiness, blocked):
    host = SimpleNamespace(
        user_id="leila", name="Laptop", configured_harnesses={"cursor-native": readiness}
    )
    assert add_blocked_reason("cursor-native", host, "leila") == blocked
    # Sharing a room doesn't share what its computer has set up.
    assert add_blocked_reason("cursor-native", host, "theo") is None
    assert add_blocked_reason("cursor-native", None, "leila") is None


def test_pi_is_never_called_signed_out_since_its_own_login_is_unseen():
    host = SimpleNamespace(
        user_id="leila", name="Laptop", configured_harnesses={"pi-native": "needs-auth"}
    )
    assert add_blocked_reason("pi-native", host, "leila") is None


def test_add_any_registered_native_harness(store):
    service = RoomService(store, None)
    room = _codex_room(store)
    agent = _add_named(service, store, room, "cursor-native")
    assert (agent.key, agent.name) == ("cursor", "Cursor")
    assert [member.key for member in room_members(store.get_conversation(room.id).labels)] == [
        "cursor"
    ]


@pytest.mark.parametrize("harness", ["kiro-native", "not-a-harness"])
def test_add_unregistered_harness_refused(store, harness):
    from zof_neutral.errors import ErrorCode, ZofNeutralError

    service = RoomService(store, None)
    room = _codex_room(store)
    with pytest.raises(ZofNeutralError) as refused:
        _add_named(service, store, room, harness)
    assert refused.value.code == ErrorCode.INVALID_INPUT
    with pytest.raises(ZofNeutralError):
        service._add(room, "theo", "claude-native", None, agent_store=None)


def test_named_agent_key_is_its_name(store):
    import json

    service = RoomService(store, None)
    room = _codex_room(store)
    agent = _add_named(service, store, room, "claude-native", name="frontend")
    assert (agent.key, agent.label) == ("frontend", "frontend")
    labels = store.get_conversation(room.id).labels
    assert json.loads(labels[member_label("frontend")])["n"] == "frontend"
    assert room_members(labels) == [agent]
    assert service.member_git(room, agent.key).branch_name == f"neutral/{room.id}/frontend"


def test_named_agent_display_name():
    named = RoomAgent("frontend", "claude-native", "theo", None, label="frontend")
    assert named.name == "Claude Code · frontend"
    assert RoomAgent("cursor", "cursor-native", "theo", None).name == "Cursor"


def test_tag_by_name_and_kind_dash_name_routes():
    claude = RoomAgent("claude", "claude-native", "leila", "room", default=True)
    named = RoomAgent("frontend", "claude-native", "theo", "s2", label="frontend")
    assert plan_turns("@frontend, fix it. @Claude-frontend, again.", claude, [named]) == [
        Turn("agent", "frontend", "@frontend, fix it."),
        Turn("agent", "frontend", "@Claude-frontend, again."),
    ]
    # The default agent keeps the kind's own tags; the named agent never takes them.
    assert plan_turns("@Claude, go. @frontend, review.", claude, [named]) == [
        Turn("agent", "claude", "@Claude, go."),
        Turn("agent", "frontend", "@frontend, review."),
    ]


@pytest.mark.parametrize(
    ("name", "sentence"),
    [
        ("frontend", "Pick another name: frontend is taken."),
        ("codex", "Pick another name: codex is taken."),
        ("zof", "Pick another name: zof is taken."),
        ("combined", "Pick another name: combined is taken."),
        ("main", "Pick another name: main is taken."),
        ("remote", "Pick another name: remote is taken."),
        ("side-notes", "Pick another name: side-notes is taken."),
        ("import-1", "Pick another name: import-1 is taken."),
        ("cursor", "Pick another name: cursor is taken."),
        ("claude-code", "Pick another name: claude-code is taken."),
        ("claude-2", "Pick another name: claude-2 is taken."),
        # Would share the "@Claude-frontend" tag of the agent named frontend.
        ("claude-frontend", "Pick another name: claude-frontend is taken."),
        # The same key as the agent named frontend.
        ("Frontend", "Pick another name: Frontend is taken."),
        # Would take "@Zof check this", "@Codex help" or "@frontend two" from their owners.
        ("Zof check", "Pick another name: Zof check is taken."),
        ("Codex help", "Pick another name: Codex help is taken."),
        ("frontend two", "Pick another name: frontend two is taken."),
        ("-front", None),
        ("   ", None),
        ("front\nend", None),
        ("front: end", None),
        ("@front", None),
        ("a" * 25, None),
    ],
)
def test_name_taken_or_reserved_refused(store, name, sentence):
    from zof_neutral.errors import ErrorCode, ZofNeutralError

    service = RoomService(store, None)
    room = _codex_room(store)
    _add_named(service, store, room, "claude-native", name="frontend")
    with pytest.raises(ZofNeutralError) as refused:
        _add_named(service, store, room, "cursor-native", name=name)
    assert refused.value.code == ErrorCode.INVALID_INPUT
    if sentence is not None:
        assert str(refused.value) == sentence


@pytest.mark.parametrize(
    ("typed", "label", "key"),
    [
        ("Menu finisher", "Menu finisher", "menu-finisher"),
        ("  Menu   finisher ", "Menu finisher", "menu-finisher"),
        ("Café tests", "Café tests", "cafe-tests"),
        # No letter a branch name can use; never its kind's key, which plain agents answer to.
        ("菜单", "菜单", "agent"),
    ],
)
def test_friendly_name_is_kept_and_its_key_is_a_slug(store, typed, label, key):
    service = RoomService(store, None)
    room = _codex_room(store)
    agent = _add_named(service, store, room, "claude-native", name=typed)
    assert (agent.key, agent.label) == (key, label)
    assert agent.name == f"Claude Code · {label}"
    assert room_members(store.get_conversation(room.id).labels) == [agent]
    assert service.member_git(room, agent.key).branch_name == f"neutral/{room.id}/{key}"


@pytest.mark.parametrize(
    "name",
    [
        "Claude help",
        "Claude Code 2",
        "claude code tests",
        "Goose notes",
        "goose-2",
        # Would take "@claude-2 x" from the second plain Claude Code.
        "Claude-2 x",
        # Their own "@Claude-2" and "@Claude-Code" tags would be a plain agent's.
        "2",
        "Code",
    ],
)
def test_name_cannot_take_a_kinds_tags_before_that_kind_joins(store, name):
    from zof_neutral.errors import ZofNeutralError

    service = RoomService(store, None)
    room = _codex_room(store)
    with pytest.raises(ZofNeutralError, match="is taken"):
        _add_named(service, store, room, "claude-native", name=name)


def test_plain_agent_added_after_named_ones_keeps_its_kinds_tags(store):
    service = RoomService(store, None)
    room = _codex_room(store)
    for name in ("Menu finisher", "菜单", "点心"):
        _add_named(service, store, room, "claude-native", name=name)
    _add_named(service, store, room, "claude-native")
    members = room_members(store.get_conversation(room.id).labels)
    assert {agent.key for agent in members} == {"menu-finisher", "agent", "agent-2", "claude"}
    codex = RoomAgent("codex", "codex-native", "leila", "room", default=True)
    text = "@Claude help me. @菜单, go."
    assert [(t.kind, t.target) for t in plan_turns(text, codex, members) or []] == [
        ("agent", "claude"),
        ("agent", "agent"),
    ]


@pytest.mark.parametrize("plain_first", [True, False])
@pytest.mark.parametrize(
    ("name", "key", "text", "reached"),
    [
        ("Code review", "code-review", "@claude-code review this", "claude"),
        ("2 fast", "2-fast", "@claude-2 fast fix", "claude-2"),
    ],
)
def test_spaced_name_never_takes_a_plain_agents_dashed_tag(
    store, plain_first, name, key, text, reached
):
    service = RoomService(store, None)
    room = _codex_room(store)
    order = [None, None, name] if plain_first else [name, None, None]
    for each in order:
        _add_named(service, store, room, "claude-native", name=each)
    members = room_members(store.get_conversation(room.id).labels)
    codex = RoomAgent("codex", "codex-native", "leila", "room", default=True)
    assert plan_turns(text, codex, members) == [Turn("agent", reached, text)]
    for tag in (f"@{name}", f"@{key}", f"@Claude Code · {name}"):
        assert plan_turns(f"{tag}, go.", codex, members) == [Turn("agent", key, f"{tag}, go.")]


def test_friendly_name_is_a_tag():
    codex = RoomAgent("codex", "codex-native", "leila", "room", default=True)
    named = RoomAgent("menu-finisher", "claude-native", "theo", "s2", label="Menu finisher")
    for tag in ("@Menu finisher", "@menu finisher", "@menu-finisher"):
        assert plan_turns(f"{tag}, add a test.", codex, [named]) == [
            Turn("agent", "menu-finisher", f"{tag}, add a test.")
        ]


def test_unnamed_second_agent_keeps_numbered_key(store):
    service = RoomService(store, None)
    room = _codex_room(store)
    first = _add_named(service, store, room, "claude-native")
    _add_named(service, store, room, "claude-native", name="frontend")
    second = _add_named(service, store, room, "claude-native")
    assert [(a.key, a.name) for a in (first, second)] == [
        ("claude", "Claude Code"),
        ("claude-2", "Claude Code 2"),
    ]


def test_member_label_with_name_under_256_chars():
    from zof_neutral.errors import ZofNeutralError

    named = RoomAgent(
        "n" * 24,
        "antigravity-native",
        "someone.with.a.long.name@example.test",
        "s" * 36,
        added_at=2**40,
        model="m" * 40,
        label="n" * 24,
    )
    encoded = encode_member(named)
    assert len(encoded) <= 256
    assert room_members({member_label(named.key): encoded}) == [named]
    with pytest.raises(ZofNeutralError):
        encode_member(RoomAgent("k", "claude-native", "x" * 300, None))


# ---------------------------------------------------------------------------
# The room's git folder
# ---------------------------------------------------------------------------


ROOM_HOST = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"
OTHER_HOST = "1a2b3c4d5e6f708192a3b4c5d6e7f809"


class _FolderRoom(RoomService):
    """A room whose runner answers the folder step with *answers*, in order."""

    def __init__(self, store, answers):
        super().__init__(store, None)
        self.answers = list(answers)
        self.calls: list[tuple[str, str, dict]] = []

    async def _runner_call(self, session, step, payload):
        if step == "rooms_ready":
            return {"ready": True}
        if step in ("close_typing", "reopen_typing"):
            self.typing = [*getattr(self, "typing", []), step]
            return getattr(self, "typing_answer", {"closed": True, "terminals": []})
        self.calls.append((session, step, payload))
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]

    async def post_zof(self, room, text):  # type: ignore[override]
        self.posted = [*getattr(self, "posted", []), text]
        return SimpleNamespace(id="x")


def _host(host_id, user_id, *, live=True):
    import time

    return SimpleNamespace(
        host_id=host_id,
        user_id=user_id,
        status="online" if live else "offline",
        updated_at=int(time.time()),
    )


def _folder_app(store, hosts=(), created=None, *, create_error=None):
    """An app with *hosts* and a session create that records each body."""
    from zof_neutral.errors import ZofNeutralError

    made = [] if created is None else created

    async def create(request, adder, body):
        made.append(body)
        if create_error is not None:
            raise ZofNeutralError(create_error, code="invalid_input")
        return store.create_conversation(title="Member")

    by_id = {host.host_id: host for host in hosts}
    host_store = SimpleNamespace(
        get_host=by_id.get,
        list_hosts=lambda user: [host for host in hosts if host.user_id == user],
    )
    return SimpleNamespace(
        state=SimpleNamespace(
            agent_store=_registered("claude-native", "codex-native"),
            host_store=host_store,
            session_create=create,
            host_registry=None,
            tunnel_registry=None,
        )
    )


def _folder_room(store, *, workspace="/work/shop", git_branch=None, host_id=ROOM_HOST):
    from zof_neutral.harness_plugins import CODEX_NATIVE_CODING_AGENT

    room = store.create_conversation(
        title="Payment retries", host_id=host_id, workspace=workspace, git_branch=git_branch
    ).id
    store.set_labels(room, dict(CODEX_NATIVE_CODING_AGENT.presentation_labels))
    return store.get_conversation(room)


async def _start_member(service, store, conv, app, adder="leila"):
    agent = RoomAgent("claude", "claude-native", adder, None, added_at=1)
    store.set_labels(conv.id, {member_label("claude"): encode_member(agent)})
    return await service._create_member(SimpleNamespace(app=app), conv, agent)


_FOLDER = {"folder": "/work/shop", "toplevel": "/work/shop", "created": False}


def test_first_add_resolves_room_folder_once(store):
    from zof_neutral.server.neutral_room_folder import FOLDER_LABEL

    conv = _folder_room(store)
    service = _FolderRoom(store, [_FOLDER])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    agents = app.state.agent_store

    async def scenario():
        await service.add(conv, "leila", "claude-native", agent_store=agents, app=app)
        await service.add(conv, "leila", "codex-native", agent_store=agents, app=app)

    asyncio.run(scenario())
    slug = conv.id.replace("-", "")[:12]
    assert service.calls == [(conv.id, "room_folder", {"slug": slug})]
    assert store.get_conversation(conv.id).labels[FOLDER_LABEL] == "/work/shop"
    members = service.members(store.get_conversation(conv.id), "leila")
    assert members["folder"] == "/work/shop"


def test_created_folder_posts_notice_once(store):
    conv = _folder_room(store, workspace="/work/notes")
    slug = conv.id.replace("-", "")[:12]
    made = {"folder": f"/work/notes/rooms/{slug}", "toplevel": "x", "created": True}
    service = _FolderRoom(store, [made])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    agents = app.state.agent_store

    async def scenario():
        await service.add(conv, "leila", "claude-native", agent_store=agents, app=app)
        await service.add(conv, "leila", "codex-native", agent_store=agents, app=app)

    asyncio.run(scenario())
    assert service.posted == [
        f"This room works in a new git folder, rooms/{slug}. Agents get their own copies of it."
    ]


def test_member_created_in_room_folder(store):
    conv = _folder_room(store, workspace="/work/notes")
    folder = "/work/notes/rooms/abc"
    service = _FolderRoom(store, [{"folder": folder, "toplevel": folder, "created": True}])
    made: list = []
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], made)
    created = asyncio.run(_start_member(service, store, conv, app))
    assert created.session_id is not None
    assert [(body.workspace, body.host_id) for body in made] == [(folder, ROOM_HOST)]


def test_no_folder_refuses_with_sentence(store):
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server.neutral_room_folder import NOT_CONNECTED

    conv = _folder_room(store, workspace="/work/notes")
    service = _FolderRoom(store, [None])
    made: list = []
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], made)
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(_start_member(service, store, conv, app))
    assert refused.value.message == NOT_CONNECTED
    assert made == []


def test_a_folder_the_runner_refuses_is_said(store):
    from zof_neutral.errors import ZofNeutralError

    conv = _folder_room(store, workspace="/work/notes")
    taken = "A folder named rooms/abc already exists and isn't a room folder."
    service = _FolderRoom(store, [{"error": taken, "refused": True}])
    made: list = []
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(
            _start_member(
                service, store, conv, _folder_app(store, [_host(ROOM_HOST, "leila")], made)
            )
        )
    assert refused.value.message == taken
    assert made == []


def test_add_from_other_host_refused(store):
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server.neutral_room_folder import FOLDER_LABEL

    conv = _folder_room(store)
    service = _FolderRoom(store, [_FOLDER])
    app = _folder_app(store, [_host(ROOM_HOST, "leila"), _host(OTHER_HOST, "theo")])
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(
            service.add(conv, "theo", "claude-native", agent_store=app.state.agent_store, app=app)
        )
    assert refused.value.message == (
        "theo's agent would run on another computer, "
        "and this room's folder is only on leila's computer."
    )
    labels = store.get_conversation(conv.id).labels
    assert room_members(labels) == [] and FOLDER_LABEL not in labels
    # One added before this rule is refused when it would start.
    with pytest.raises(ZofNeutralError) as later:
        asyncio.run(_start_member(service, store, conv, app, adder="theo"))
    assert "only on leila's computer" in later.value.message


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            "worktree creation failed: not a git repository: /work/notes",
            "Claude Code couldn't get its own copy: the room's folder isn't a git folder "
            "on this computer.",
        ),
        (
            "worktree creation failed: could not resolve worktree revision (exit 128): "
            "fatal: Needed a single revision",
            "Claude Code couldn't get its own copy: the room's folder has no git commit yet. "
            "Commit once in it, then try again.",
        ),
        (
            "worktree creation failed: git worktree add failed (exit 128): "
            "fatal: invalid reference: HEAD",
            "Claude Code couldn't get its own copy: the room's folder has no git commit yet. "
            "Commit once in it, then try again.",
        ),
    ],
)
def test_worktree_not_git_error_is_readable(store, error, expected):
    from zof_neutral.errors import ErrorCode, ZofNeutralError

    conv = _folder_room(store)
    service = _FolderRoom(store, [_FOLDER])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], create_error=error)
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(_start_member(service, store, conv, app))
    assert refused.value.message == expected
    assert refused.value.code == ErrorCode.CONFLICT


@pytest.mark.parametrize(
    "error",
    [
        "worktree creation failed: base branch does not exist: release/9",
        "worktree creation failed: git worktree add failed (exit 128): "
        "fatal: invalid reference: release/9",
        "worktree creation failed: could not resolve worktree revision (exit 128): "
        "fatal: ambiguous argument 'release/9': unknown revision or path not in the working tree.",
    ],
)
def test_a_missing_base_branch_is_not_read_as_no_commit(store, error):
    from zof_neutral.errors import ErrorCode, ZofNeutralError
    from zof_neutral.server.neutral_rooms import SETTINGS_LABEL

    conv = _folder_room(store)
    store.set_labels(conv.id, {SETTINGS_LABEL: '{"base": "release/9"}'})
    conv = store.get_conversation(conv.id)
    service = _FolderRoom(store, [_FOLDER, {**_FOLDER, "has_commit": True}])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], create_error=error)
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(_start_member(service, store, conv, app))
    assert refused.value.message == (
        "The room's base branch release/9 isn't in this repository. Pick another base branch."
    )
    assert refused.value.code == ErrorCode.CONFLICT


@pytest.mark.parametrize(
    ("has_commit", "expected"),
    [
        (
            False,
            "Claude Code couldn't get its own copy: the room's folder has no git commit yet. "
            "Commit once in it, then try again.",
        ),
        # An older runner doesn't say, so both causes are named.
        (
            None,
            "The room's base branch main isn't in this repository, or it has no commit yet. "
            "Pick another base branch, or commit once in it.",
        ),
    ],
)
def test_empty_repo_with_a_base_branch_is_said_right(store, has_commit, expected):
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server.neutral_rooms import SETTINGS_LABEL

    conv = _folder_room(store)
    store.set_labels(conv.id, {SETTINGS_LABEL: '{"base": "main"}'})
    conv = store.get_conversation(conv.id)
    error = "worktree creation failed: base branch does not exist: main"
    later = _FOLDER if has_commit is None else {**_FOLDER, "has_commit": has_commit}
    service = _FolderRoom(store, [_FOLDER, later])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], create_error=error)
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(_start_member(service, store, conv, app))
    assert refused.value.message == expected


def test_no_commit_with_a_base_branch_set_still_says_no_commit(store):
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server.neutral_rooms import SETTINGS_LABEL

    conv = _folder_room(store)
    store.set_labels(conv.id, {SETTINGS_LABEL: '{"base": "main"}'})
    conv = store.get_conversation(conv.id)
    error = (
        "worktree creation failed: git worktree add failed (exit 128): "
        "fatal: invalid reference: HEAD"
    )
    service = _FolderRoom(store, [_FOLDER])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], create_error=error)
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(_start_member(service, store, conv, app))
    assert "has no git commit yet" in refused.value.message


def test_other_worktree_errors_pass_through(store):
    from zof_neutral.errors import ZofNeutralError

    conv = _folder_room(store)
    service = _FolderRoom(store, [_FOLDER])
    error = "worktree creation failed: a branch named 'x' already exists"
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], create_error=error)
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(_start_member(service, store, conv, app))
    assert refused.value.message == error


@pytest.mark.parametrize(
    ("answer", "git_branch"),
    [
        # An older runner doesn't know the step; its worktree create still checks git.
        ({"error": "The agent's computer couldn't do this.", "missing_step": True}, None),
        # No runner answers, but the room already works in a git worktree.
        (None, "feature/retries"),
    ],
)
def test_older_runner_keeps_git_backed_room_workspace(store, answer, git_branch):
    from zof_neutral.server.neutral_room_folder import FOLDER_LABEL

    conv = _folder_room(store, workspace="/work/shop", git_branch=git_branch)
    service = _FolderRoom(store, [answer])
    made: list = []
    asyncio.run(
        _start_member(service, store, conv, _folder_app(store, [_host(ROOM_HOST, "leila")], made))
    )
    assert [body.workspace for body in made] == ["/work/shop"]
    # Not kept: an updated runner resolves the folder next time.
    assert FOLDER_LABEL not in store.get_conversation(conv.id).labels


def _sleeping_app(store, made=None):
    """A room host that is connected while the room's own runner is asleep."""
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], made)
    app.state.host_registry = SimpleNamespace(get=lambda host_id: object())
    return app


def test_sleeping_room_runner_woken_for_folder(store, monkeypatch):
    from zof_neutral.server.neutral_room_folder import WAKING, RetryLater

    conv = _folder_room(store)
    service = _FolderRoom(store, [None])
    woken: list[str] = []

    async def wake(app, session):
        woken.append(session)
        service.answers = [_FOLDER]
        return True

    monkeypatch.setattr(service, "_wake", wake)
    made: list = []
    app = _sleeping_app(store, made)

    async def scenario():
        # The first ask starts the wake and says so; the retry finds the runner up.
        with pytest.raises(RetryLater) as waking:
            await _start_member(service, store, conv, app)
        assert waking.value.message == WAKING
        await asyncio.sleep(0)
        await _start_member(service, store, conv, app)

    asyncio.run(scenario())
    assert woken == [conv.id]
    assert [body.workspace for body in made] == ["/work/shop"]


def test_add_with_a_sleeping_runner_answers_waking_without_holding_the_lock(store, monkeypatch):
    from zof_neutral.errors import ErrorCode
    from zof_neutral.server.neutral_room_folder import FOLDER_LABEL, WAKING, RetryLater

    conv = _folder_room(store)
    service = _FolderRoom(store, [None])
    started: list[str] = []

    async def slow_wake(app, session):
        started.append(session)
        await asyncio.Event().wait()  # A host that takes minutes to start the runner.
        return True

    monkeypatch.setattr(service, "_wake", slow_wake)
    app = _sleeping_app(store)

    async def scenario():
        add = service.add(
            conv, "leila", "claude-native", agent_store=app.state.agent_store, app=app
        )
        with pytest.raises(RetryLater) as waking:
            await asyncio.wait_for(add, timeout=2)
        assert not service._member_locks[conv.id].locked()
        # A second try while it wakes doesn't start another wake.
        with pytest.raises(RetryLater):
            await asyncio.wait_for(
                service.add(
                    conv, "leila", "claude-native", agent_store=app.state.agent_store, app=app
                ),
                timeout=2,
            )
        return waking.value

    error = asyncio.run(scenario())
    assert error.message == WAKING
    assert error.code == ErrorCode.RUNNER_UNAVAILABLE and error.retry_after > 0
    assert started == [conv.id]
    labels = store.get_conversation(conv.id).labels
    # Nothing was saved, so retrying the add can't make a second agent.
    assert room_members(labels) == [] and FOLDER_LABEL not in labels


def test_a_booting_runner_is_not_relaunched_on_retry(store, monkeypatch):
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server.neutral_room_folder import NOT_CONNECTED, WAKING, RetryLater

    conv = _folder_room(store, workspace="/work/notes")
    service = _FolderRoom(store, [None])
    launches: list[str] = []

    async def wake(app, session):
        launches.append(session)  # The host took the launch; the runner is still booting.
        return True

    monkeypatch.setattr(service, "_wake", wake)
    app = _sleeping_app(store)

    async def scenario():
        for _ in range(3):
            with pytest.raises(RetryLater) as waking:
                await service.room_folder(app, conv)
            assert waking.value.message == WAKING
            await asyncio.sleep(0)
        assert launches == [conv.id]
        # Past the launch timeout it stops saying "waking".
        service._woke_at[conv.id] -= 10_000
        with pytest.raises(ZofNeutralError) as gone:
            await service.room_folder(app, conv)
        assert not isinstance(gone.value, RetryLater)
        assert gone.value.message == NOT_CONNECTED
        assert launches == [conv.id]

    asyncio.run(scenario())


def test_unexpected_folder_failure_has_a_reason_code(store):
    from zof_neutral.errors import ErrorCode
    from zof_neutral.server.neutral_room_folder import FOLDER_LABEL, UNREACHABLE, RetryLater

    conv = _folder_room(store)

    class _Broken(_FolderRoom):
        async def _runner_call(self, session, step, payload):
            raise RuntimeError("tunnel closed mid-call")

    service = _Broken(store, [None])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    with pytest.raises(RetryLater) as failed:
        asyncio.run(
            service.add(conv, "leila", "claude-native", agent_store=app.state.agent_store, app=app)
        )
    assert failed.value.message == UNREACHABLE
    assert failed.value.code == ErrorCode.RUNNER_UNAVAILABLE
    labels = store.get_conversation(conv.id).labels
    assert room_members(labels) == [] and FOLDER_LABEL not in labels


def test_runner_error_fallback_to_the_workspace_is_logged(store, caplog):
    conv = _folder_room(store, workspace="/work/shop", git_branch="feature/retries")
    answer = {"error": "The agent's computer couldn't do this.", "missing_step": False}
    service = _FolderRoom(store, [{**answer, "status": 500}])
    made: list = []
    with caplog.at_level("WARNING", logger="zof_neutral.server.neutral_rooms"):
        asyncio.run(
            _start_member(
                service, store, conv, _folder_app(store, [_host(ROOM_HOST, "leila")], made)
            )
        )
    assert [body.workspace for body in made] == ["/work/shop"]
    (line,) = [r.getMessage() for r in caplog.records if "room folder" in r.getMessage()]
    assert f"room={conv.id}" in line and "status=500" in line and "session=" not in line


def test_an_older_runner_without_the_step_is_marked_missing(store, monkeypatch):
    import httpx

    service = RoomService(store, None)

    class _Client:
        async def post(self, url, json, timeout, headers=None):
            return httpx.Response(404, json={"detail": "Not Found"})

    async def runner(session):
        return _Client()

    monkeypatch.setattr(service, "_runner", runner)
    answer = asyncio.run(service._runner_call("room", "room_folder", {"slug": "abc"}))
    assert answer is not None and answer.get("missing_step") is True


def _recording_runner(service, monkeypatch, posted):
    import httpx

    class _Client:
        async def post(self, url, json, timeout, headers=None):
            posted.append(url)
            return httpx.Response(200, json={"ok": True})

    async def runner(session):
        return _Client()

    monkeypatch.setattr(service, "_runner", runner)


@pytest.mark.parametrize("features", [None, FeatureFlags()])
@pytest.mark.parametrize(
    "step",
    [
        "land",
        "checkpoint",
        "push_branch",
        "fetch_branch",
        "branch_from",
        "rebase_onto",
        "restore",
        "ask_tree",
        "drop_tree",
        "trial_merge_local",
        "file_at",
    ],
)
def test_collaboration_steps_are_refused_while_the_flag_is_off(store, monkeypatch, features, step):
    posted: list[str] = []
    service = RoomService(store, None, features=features)
    _recording_runner(service, monkeypatch, posted)

    answer = asyncio.run(service._runner_call("room", step, {}))

    assert answer == {"error": "Room collaboration is turned off on this server.", "refused": True}
    assert posted == []


def test_collaboration_steps_reach_the_runner_while_the_flag_is_on(store, monkeypatch):
    posted: list[str] = []
    service = RoomService(
        store, None, features=FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
    )
    _recording_runner(service, monkeypatch, posted)

    answer = asyncio.run(service._runner_call("room", "checkpoint", {}))

    assert answer == {"ok": True}
    assert posted == ["/v1/sessions/room/neutral/checkpoint"]


@pytest.mark.parametrize(
    "step", ["snapshot", "diff", "paths", "publish", "trial_merge", "combine", "room_folder"]
)
def test_the_steps_rooms_use_today_ignore_the_flag(store, monkeypatch, step):
    posted: list[str] = []
    service = RoomService(store, None, features=FeatureFlags())
    _recording_runner(service, monkeypatch, posted)

    assert asyncio.run(service._runner_call("room", step, {})) == {"ok": True}
    assert posted == [f"/v1/sessions/room/neutral/{step}"]


def test_folder_label_refuses_long_or_relative_paths():
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server.neutral_room_folder import FOLDER_LABEL, encode_folder, stored_folder

    assert encode_folder("/work/shop") == "/work/shop"
    assert encode_folder("C:\\work\\shop") == "C:\\work\\shop"
    for bad in ("", "work/shop", "/" + "a" * 300):
        with pytest.raises(ZofNeutralError):
            encode_folder(bad)
        assert stored_folder({FOLDER_LABEL: bad}) is None


# ---------------------------------------------------------------------------
# The main agent works in its own copy
# ---------------------------------------------------------------------------


COLLABORATION = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
MAIN_NOTICE = (
    "From now on each agent works in its own copy. "
    "The room folder changes only when someone lands work."
)


class _LaneRoom(_FolderRoom):
    """A collaboration room owned by leila, whose runs are recorded instead of run."""

    def __init__(self, store, answers=(_FOLDER,), features=COLLABORATION):
        super().__init__(store, list(answers))
        self.features = features
        self.runs: list[tuple[list[Turn], RoomAgent | None]] = []

    def owner(self, room):  # type: ignore[override]
        return "leila"

    async def _run(self, app, room, turns, actor, source, default, members, files=None):
        self.runs.append((turns, default))


def _lane_app(store, made, adders):
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], made)
    create = app.state.session_create

    async def recording(request, adder, body):
        adders.append(adder)
        return await create(request, adder, body)

    app.state.session_create = recording
    return app


def _lane_room_with_member(store):
    conv = _folder_room(store)
    # Not started yet, so the room isn't known to be git without asking its runner.
    member = RoomAgent("claude", "claude-native", "leila", None, added_at=1)
    store.set_labels(conv.id, {member_label("claude"): encode_member(member)})
    return store.get_conversation(conv.id)


def _typed(text):
    return SessionEventInput(
        type="message",
        data={"role": "user", "stable_id": uuid4().hex, "content": [_text(text)]},
    )


def _accept(service, store, conv, app, text, *, main_lane=True, actor="theo"):
    from zof_neutral.server.neutral_rooms import default_agent

    turns = plan_turns(
        text, default_agent(conv, None), room_members(conv.labels), main_lane=main_lane
    )
    assert turns is not None
    request = SimpleNamespace(app=app)
    return asyncio.run(service.accept(request, conv, _typed(text), actor, turns))


def test_untagged_message_in_room_routes_to_main_lane():
    assert plan_turns("add payment retries", CODEX, [CLAUDE], main_lane=True) == [
        Turn("agent", "codex", "add payment retries")
    ]
    assert plan_turns("@Codex, add retries", CODEX, [CLAUDE], main_lane=True) == [
        Turn("agent", "codex", "@Codex, add retries")
    ]
    # Zof and absent agents keep their own paths.
    assert plan_turns("@Zof, hi", CODEX, [CLAUDE], main_lane=True) is None
    assert plan_turns("@Cursor, hi", CODEX, [CLAUDE], main_lane=True) is None


def test_flag_off_untagged_and_default_messages_keep_todays_path():
    assert plan_turns("add payment retries", CODEX, [CLAUDE]) is None
    assert plan_turns("@Codex, add retries", CODEX, [CLAUDE]) is None


def test_session_without_members_unchanged():
    assert plan_turns("add payment retries", CODEX, [], main_lane=True) is None
    assert plan_turns("@Codex, add retries", CODEX, [], main_lane=True) is None


def test_main_lane_created_once_as_owner_in_room_folder(store):
    from zof_neutral.server.neutral_rooms import MAIN_LABEL

    conv = _lane_room_with_member(store)
    service = _LaneRoom(store)
    made: list = []
    adders: list[str] = []
    app = _lane_app(store, made, adders)
    _accept(service, store, conv, app, "add payment retries")
    _accept(service, store, store.get_conversation(conv.id), app, "@Codex, now the receipt")

    assert adders == ["leila"]
    (body,) = made
    assert (body.workspace, body.host_id) == ("/work/shop", ROOM_HOST)
    assert body.git.branch_name == f"neutral/{conv.id}/codex"
    main = store.get_conversation(conv.id).labels[MAIN_LABEL]
    labels = store.get_conversation(main).labels
    assert (labels[MEMBER_ROOM_LABEL], labels[MEMBER_KEY_LABEL]) == (conv.id, "codex")
    defaults = [default for _, default in service.runs]
    assert [(d.key, d.session_id, d.main_lane, d.default) for d in defaults] == [
        ("codex", main, True, True)
    ] * 2


def test_main_lane_not_listed_as_member(store):
    conv = _lane_room_with_member(store)
    service = _LaneRoom(store)
    _accept(service, store, conv, _lane_app(store, [], []), "add payment retries")
    fresh = store.get_conversation(conv.id)
    assert [agent.key for agent in room_members(fresh.labels)] == ["claude"]
    agents = service.members(fresh, "leila")["agents"]
    assert [(agent["key"], agent["default"]) for agent in agents] == [
        ("codex", True),
        ("claude", False),
    ]


def test_flag_off_creates_no_main_lane(store):
    from zof_neutral.server.neutral_rooms import MAIN_LABEL

    conv = _lane_room_with_member(store)
    service = _LaneRoom(store, features=FeatureFlags())
    made: list = []
    _accept(
        service,
        store,
        conv,
        _lane_app(store, made, []),
        "@Codex, review it. @Claude Code, fix it.",
        main_lane=False,
    )
    # Only the tagged member gets a copy; the room's own agent stays in the room's folder.
    assert [body.git.branch_name for body in made] == [f"neutral/{conv.id}/claude"]
    assert MAIN_LABEL not in store.get_conversation(conv.id).labels
    ((_, default),) = service.runs
    assert default is not None
    assert (default.session_id, default.main_lane) == (conv.id, False)


def test_flag_off_ignores_a_main_lane_label(store):
    from zof_neutral.server.neutral_rooms import MAIN_LABEL

    conv = _lane_room_with_member(store)
    store.set_labels(conv.id, {MAIN_LABEL: "main-session"})
    fresh = store.get_conversation(conv.id)
    off = _LaneRoom(store, features=FeatureFlags())
    first = off.room_agents(fresh)[0]
    assert (first.key, first.session_id) == ("codex", conv.id)
    on = _LaneRoom(store)
    first = on.room_agents(fresh)[0]
    assert (first.key, first.session_id) == ("codex", "main-session")


def test_main_lane_that_cannot_start_refuses_and_runs_nothing(store):
    from zof_neutral.errors import ErrorCode, ZofNeutralError
    from zof_neutral.server.neutral_room_folder import NOT_CONNECTED

    conv = _lane_room_with_member(store)
    service = _LaneRoom(store, answers=[None])
    made: list = []
    with pytest.raises(ZofNeutralError) as refused:
        _accept(service, store, conv, _lane_app(store, made, []), "add payment retries")
    assert (refused.value.message, refused.value.code) == (NOT_CONNECTED, ErrorCode.CONFLICT)
    assert made == [] and service.runs == []
    # The message wasn't kept, so sending it again isn't refused as a duplicate.
    assert _room_texts(store, conv.id) == []


def _main_lane(store, room):
    """A started main lane for *room*, as ``_create_main_lane`` leaves it."""
    from zof_neutral.server.neutral_rooms import MAIN_LABEL

    session = store.create_conversation(title="Codex in Payment retries").id
    store.set_labels(session, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "codex"})
    store.set_labels(room, {MAIN_LABEL: session})
    return RoomAgent("codex", "codex-native", "leila", session, default=True, main_lane=True)


class _Senders(_Startup):
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def enqueue(self, session, event, **kwargs):
        self.sent.append((session, kwargs["user_id"]))
        return SimpleNamespace(id="sent")


def test_main_lane_reply_mirrored(store, monkeypatch):
    startup = _Senders()
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: startup)
    conv = _lane_room_with_member(store)
    main = _main_lane(store, conv.id)
    _say(store, main.session_id, "assistant", "Retries are in.", agent="codex-native-ui")
    service = _TurnRoom(store, _snapshots("a" * 40))

    async def replied(session, cursor, sent=None):
        return store.list_items(session, order="asc").data

    monkeypatch.setattr(service, "_wait_turn", replied)

    async def scenario():
        result = await service.agent_turn(None, conv.id, main, "add retries", "theo")
        await service.shutdown()
        return result

    assert asyncio.run(scenario()) is None
    # It runs as the room's owner, in its own session, and its reply shows in the room.
    assert startup.sent == [(main.session_id, "leila")]
    assert _room_texts(store, conv.id) == ["Retries are in."]


def _idle_room(store, status="idle", waiting=(), *, running=True, member=True, **row):
    """A room service on a server without managed sandboxes, and what it was asked to stop."""
    service = RoomService(store, None)
    service.agent_status = (  # type: ignore[method-assign]
        status if callable(status) else lambda room, agent: status
    )
    fields = {
        "archived": False,
        "background_work_running": None,
        "pending_elicitation_count": None,
        "labels": {},
    }
    service.store = SimpleNamespace(
        sessions_with_pending_inputs=lambda ids: list(waiting),
        get_conversation=lambda session, label_keys=None: SimpleNamespace(**{**fields, **row}),
    )
    stopped: list[tuple[str, str, str]] = []

    async def dispatch(context, session, event):
        stopped.append((context.user_id, session, event.type))
        return {"queued": False}

    async def post_zof(room, text):
        service.notices.append((room, text))

    async def runner(session):
        return object() if running else None

    async def member_of(room, key, session):
        return member

    service._runner = runner  # type: ignore[method-assign]
    service._member_of = member_of  # type: ignore[method-assign]
    service.notices = []  # type: ignore[attr-defined]
    service.post_zof = post_zof  # type: ignore[method-assign]
    app = SimpleNamespace(state=SimpleNamespace(startup_inputs=None, post_session_event=dispatch))
    return service, app, stopped


_IDLE_AGENT = RoomAgent("claude", "claude-native", "theo", "s1")


def test_idle_agent_stops_without_managed_sandboxes(store):
    service, app, stopped = _idle_room(store)
    asyncio.run(service._stop_if_idle(app, "room", _IDLE_AGENT))
    assert stopped == [("theo", "s1", "stop_session")] and service._idle == {}
    assert service.notices == [
        ("room", "Claude Code was stopped because it was idle. Message it to start it again.")
    ]


def test_a_failed_idle_stop_says_nothing(store):
    service, app, _ = _idle_room(store)

    async def fails(context, session, event):
        raise RuntimeError("runner gone")

    app.state.post_session_event = fails
    asyncio.run(service._stop_if_idle(app, "room", _IDLE_AGENT))
    assert service.notices == []


@pytest.mark.parametrize(
    "case",
    [
        # Already stopped by its person, so the room's timer stopped nothing.
        {"running": False},
        # Removed, its adder lost access or the room closed: a message won't start it.
        {"member": False},
    ],
    ids=["already stopped", "would not start again"],
)
def test_idle_stop_says_nothing_that_is_not_true(store, case):
    service, app, _ = _idle_room(store, **case)
    asyncio.run(service._stop_if_idle(app, "room", _IDLE_AGENT))
    assert service.notices == []


def test_agent_handed_off_during_the_stop_is_not_said_to_start_again(store):
    service, app, _ = _idle_room(store)
    read = service.store.get_conversation
    stop = app.state.post_session_event

    async def handed_off_meanwhile(context, session, event):
        service.store.get_conversation = lambda session, label_keys=None: SimpleNamespace(
            **{**vars(read(session)), "labels": {HANDED_OFF_LABEL: "Codex 2"}}
        )
        return await stop(context, session, event)

    app.state.post_session_event = handed_off_meanwhile
    asyncio.run(service._stop_if_idle(app, "room", _IDLE_AGENT))
    assert service.notices == []


def test_agent_given_a_turn_while_its_runner_is_looked_up_is_not_stopped(store):
    service, app, stopped = _idle_room(store)

    async def turn_starts(session):
        service._working[("room", "claude")] = 1
        return object()

    service._runner = turn_starts  # type: ignore[method-assign]

    async def run():
        await service._stop_if_idle(app, "room", _IDLE_AGENT)
        assert stopped == [] and service.notices == [] and list(service._idle) == ["s1"]
        await service.shutdown()

    asyncio.run(run())


def test_idle_agent_still_stops_when_its_runner_cannot_be_looked_up(store):
    service, app, stopped = _idle_room(store)

    async def unreadable(session):
        raise RuntimeError("database is locked")

    service._runner = unreadable  # type: ignore[method-assign]
    asyncio.run(service._stop_if_idle(app, "room", _IDLE_AGENT))
    assert stopped == [("theo", "s1", "stop_session")] and service.notices == []


def test_handed_off_agent_is_not_said_to_start_again(store):
    service, app, stopped = _idle_room(store, labels={HANDED_OFF_LABEL: "Codex 2"})
    asyncio.run(service._stop_if_idle(app, "room", _IDLE_AGENT))
    assert stopped == [] and service.notices == [] and service._idle == {}


def test_removed_agent_stops_at_once_even_while_working(store):
    service, app, stopped = _idle_room(store, "working")
    asyncio.run(service._stop(app, _IDLE_AGENT))
    assert stopped == [("theo", "s1", "stop_session")] and service.notices == []


def test_archived_agent_is_neither_stopped_nor_checked_again(store):
    # Removed with a message still waiting: rechecking it would never end.
    service, app, stopped = _idle_room(store, waiting=("s1",), archived=True)
    asyncio.run(service._stop_if_idle(app, "room", _IDLE_AGENT))
    assert stopped == [] and service._idle == {}


def test_agent_given_a_turn_during_the_check_is_not_stopped(store):
    service, app, stopped = _idle_room(store)
    read = service.store.sessions_with_pending_inputs

    def turn_starts(ids):
        service._working[("room", "claude")] = 1
        return read(ids)

    service.store.sessions_with_pending_inputs = turn_starts

    async def run():
        await service._stop_if_idle(app, "room", _IDLE_AGENT)
        await service.shutdown()

    asyncio.run(run())
    assert stopped == []


def _unreadable(room, agent):
    raise RuntimeError("status store down")


@pytest.mark.parametrize(
    "case",
    [
        # Its person may be using it in its own session, which never resets the room's timer.
        {"status": "working"},
        {"waiting": ("s1",)},
        {"status": _unreadable},
        # A background test run or build outlives its turn, and the session reads as idle.
        {"background_work_running": True},
        {"pending_elicitation_count": 1},
    ],
    ids=["working", "message waiting", "unreadable status", "background work", "open question"],
)
def test_busy_agent_is_not_stopped_and_is_checked_again(store, case):
    service, app, stopped = _idle_room(store, **case)

    async def run():
        await service._stop_if_idle(app, "room", _IDLE_AGENT)
        assert stopped == [] and list(service._idle) == ["s1"]
        await service.shutdown()

    asyncio.run(run())


def test_main_lane_idle_stop_scheduled(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Startup())
    conv = _lane_room_with_member(store)
    main = _main_lane(store, conv.id)
    service = _TurnRoom(store, _snapshots("a" * 40))
    scheduled: list[str | None] = []

    async def scenario():
        monkeypatch.setattr(
            service,
            "_schedule_idle_stop",
            lambda app, room, agent: scheduled.append(agent.session_id),
        )
        await service.agent_turn(None, conv.id, main, "add retries", "theo")
        await service.shutdown()

    asyncio.run(scenario())
    assert scheduled == [main.session_id]


def test_main_lane_turn_refused_when_the_room_points_elsewhere(store, monkeypatch):
    from zof_neutral.server.neutral_rooms import MAIN_LABEL

    startup = _Senders()
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: startup)
    conv = _lane_room_with_member(store)
    main = _main_lane(store, conv.id)
    store.set_labels(conv.id, {MAIN_LABEL: "another-session"})
    service = _TurnRoom(store, _snapshots("a" * 40))
    stopped = asyncio.run(service.agent_turn(None, conv.id, main, "add retries", "theo"))
    assert stopped == "Codex couldn't take its turn"
    assert startup.sent == []


def _lane_service(store):
    service = RoomService(store, None, features=COLLABORATION)
    service.owner = lambda room: "leila"  # type: ignore[method-assign]
    return service


def test_main_lane_gets_room_context_every_turn(store):
    conv = _lane_room_with_member(store)
    main = _main_lane(store, conv.id)
    service = _lane_service(store)
    lane = store.get_conversation(main.session_id)
    for said in ("First ask.", "Second ask."):
        _say(store, conv.id, "user", said, by="theo")
        body = _typed("go")
        sent = asyncio.run(service.with_room_context(lane, body))
        block = take_room_context(lane.id, sent.data["stable_id"])
        assert block is not None
        assert f"theo: {said}" in block["source_metadata"]["room_context"]
    # With the flag off, the room doesn't count it as its agent.
    off = RoomService(store, None)
    off.owner = lambda room: "leila"  # type: ignore[method-assign]
    body = _typed("go")
    assert asyncio.run(off.with_room_context(lane, body)) is body


def test_main_lane_first_turn_gets_last_20_messages_even_if_room_had_seen_marker(store):
    from zof_neutral.server.neutral_rooms import MAIN_LABEL, SEEN_LABEL_PREFIX

    conv = _lane_room_with_member(store)
    for number in range(25):
        last = _say(store, conv.id, "user", f"Note {number}.", by="theo")
    # The room's own agent, and an earlier main lane, had seen everything.
    store.set_labels(
        conv.id, {SEEN_LABEL_PREFIX + "codex": last.id, SEEN_LABEL_PREFIX + "main": last.id}
    )
    service = _LaneRoom(store)
    _accept(service, store, conv, _lane_app(store, [], []), "add payment retries")
    fresh = store.get_conversation(conv.id)
    assert SEEN_LABEL_PREFIX + "main" not in fresh.labels
    # The room's own marker stays its own, for when the flag is off.
    assert fresh.labels[SEEN_LABEL_PREFIX + "codex"] == last.id
    lane = store.get_conversation(fresh.labels[MAIN_LABEL])
    sent = asyncio.run(_lane_service(store).with_room_context(lane, _typed("go")))
    block = take_room_context(lane.id, sent.data["stable_id"])
    assert block is not None
    context = block["source_metadata"]["room_context"]
    assert "Note 24." in context and "Note 6." in context and "Note 4." not in context


def test_first_member_posts_isolation_notice_once(store):
    conv = _folder_room(store)
    service = _LaneRoom(store)
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    agents = app.state.agent_store

    async def scenario():
        await service.add(conv, "leila", "claude-native", agent_store=agents, app=app)
        await service.add(conv, "leila", "codex-native", agent_store=agents, app=app)

    asyncio.run(scenario())
    assert getattr(service, "posted", []).count(MAIN_NOTICE) == 1


def test_flag_off_posts_no_isolation_notice(store):
    conv = _folder_room(store)
    service = _LaneRoom(store, features=FeatureFlags())
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    asyncio.run(
        service.add(conv, "leila", "claude-native", agent_store=app.state.agent_store, app=app)
    )
    assert MAIN_NOTICE not in getattr(service, "posted", [])


class _RoomRunner:
    """The room's own runner, recording what it is sent; *fail* makes every post raise."""

    def __init__(self, fail=False, status=200):
        self.posts: list[tuple[str, dict]] = []
        self.fail = fail
        self.status = status

    async def post(self, path, json, timeout, headers=None):
        if self.fail:
            raise ConnectionError("tunnel closed")
        self.posts.append((path, json))
        return SimpleNamespace(status_code=self.status)


class _SavedInputs:
    """Saved startup inputs: *waiting* of them are dropped by the first pass."""

    def __init__(self, waiting):
        self.waiting = waiting
        self.notes: list[str] = []

    async def drop_unclaimed(self, session_id, dropped, *, note_id, note):
        count, self.waiting = self.waiting, 0
        if count:
            self.notes.append(note(count))
        return count


def _closing_room(store, features=COLLABORATION, *, waiting=2, runner=None):
    conv = _folder_room(store)
    service = _LaneRoom(store, features=features)
    runner = _RoomRunner() if runner is None else runner

    async def room_runner(session):
        return runner if session == conv.id and runner is not False else None

    service._runner = room_runner  # type: ignore[method-assign]
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    app.state.session_inputs = _SavedInputs(waiting)
    return conv, service, runner, app


def _add(service, conv, app, harness="claude-native"):
    agents = app.state.agent_store
    asyncio.run(service.add(conv, "leila", harness, agent_store=agents, app=app))


def _add_two(service, conv, app):
    _add(service, conv, app)
    _add(service, conv, app, "codex-native")


INTERRUPT = {"type": "interrupt"}


def test_first_member_stops_the_rooms_own_runner_before_and_after_it_joins(store):
    conv, service, runner, app = _closing_room(store)
    _add_two(service, conv, app)
    # Once before the save, and once after it for anything sent in between; never again.
    assert runner.posts == [(f"/v1/sessions/{conv.id}/events", INTERRUPT)] * 2
    # The two saved inputs are dropped with one note that says so.
    assert app.state.session_inputs.notes == [
        "2 messages sent before another agent joined weren't run. Send them again."
    ]


def test_a_message_on_its_way_to_the_rooms_runner_arrives_before_the_join_stops_it(
    store, monkeypatch
):
    from zof_neutral.server.room_direct_writes import room_is_joining
    from zof_neutral.server.routes._sessions.orchestration import _mark_dispatch_in_flight

    monkeypatch.setattr("zof_neutral.server.neutral_rooms._DISPATCH_POLL_S", 0.01)
    conv, service, runner, app = _closing_room(store)
    order: list[str] = []
    seen = runner.post

    async def post(path, json, timeout):
        order.append(f"interrupt joining={room_is_joining(conv.id)}")
        return await seen(path, json, timeout)

    runner.post = post

    async def dispatch():
        with _mark_dispatch_in_flight(conv.id):
            await asyncio.sleep(0.05)
            order.append("dispatched")

    async def race():
        sending = asyncio.create_task(dispatch())
        await asyncio.sleep(0)
        await service.add(
            conv, "leila", "claude-native", agent_store=app.state.agent_store, app=app
        )
        await sending

    asyncio.run(race())
    # New input is refused while the first member joins; what was already sent lands first.
    assert order == ["dispatched", "interrupt joining=True", "interrupt joining=False"]
    assert not room_is_joining(conv.id)


def test_a_saved_input_being_delivered_arrives_before_the_join_stops_it(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._DISPATCH_POLL_S", 0.01)
    conv, service, runner, app = _closing_room(store)
    order: list[str] = []
    seen = runner.post

    async def post(path, json, timeout):
        order.append("interrupt")
        return await seen(path, json, timeout)

    runner.post = post
    inputs = app.state.session_inputs
    inputs.sending = True
    inputs.delivering = lambda session: inputs.sending and session == conv.id

    async def deliver():
        await asyncio.sleep(0.05)
        order.append("delivered")
        inputs.sending = False

    async def race():
        sending = asyncio.create_task(deliver())
        await service.add(
            conv, "leila", "claude-native", agent_store=app.state.agent_store, app=app
        )
        await sending

    asyncio.run(race())
    # A saved input claimed before the join isn't counted in flight, so it is waited for too.
    assert order == ["delivered", "interrupt", "interrupt"]


def test_saved_inputs_say_while_one_is_being_delivered(store):
    from zof_neutral.db.db_models import current_workspace_id
    from zof_neutral.server.host_registry import HostRegistry
    from zof_neutral.server.startup_inputs import ManagedStartupInputs

    inputs = ManagedStartupInputs(store, HostRegistry())
    assert not inputs.delivering("room-1")
    inputs._deliveries[(current_workspace_id(), "room-1")] = object()  # type: ignore[assignment]
    assert inputs.delivering("room-1") and not inputs.delivering("room-2")


def test_a_dispatch_that_never_lands_lets_no_agent_join(store, monkeypatch):
    from zof_neutral.server.neutral_room_folder import RetryLater
    from zof_neutral.server.room_direct_writes import room_is_joining
    from zof_neutral.server.routes._sessions.orchestration import _mark_dispatch_in_flight

    monkeypatch.setattr("zof_neutral.server.neutral_rooms._DISPATCH_DRAIN_S", 0.05)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._DISPATCH_POLL_S", 0.01)
    conv, service, runner, app = _closing_room(store)
    with _mark_dispatch_in_flight(conv.id), pytest.raises(RetryLater):
        _add(service, conv, app)
    assert runner.posts == []
    assert room_members(store.get_conversation(conv.id).labels) == []
    assert app.state.session_inputs.waiting == 2
    assert not room_is_joining(conv.id)


@pytest.mark.parametrize(
    ("answer", "runner", "message", "later"),
    [
        ({"error": "x", "missing_step": True, "status": 404}, None, "OUTDATED", False),
        ({"error": "off", "refused": True}, None, None, False),
        ({"closed": False, "terminals": []}, None, "UNREACHABLE", True),
        ({}, None, "UNREACHABLE", True),
        (None, None, "UNREACHABLE", True),
        (None, False, "NOT_CONNECTED", False),
    ],
    ids=["old runner", "flag off there", "still typing", "garbled", "silent", "offline"],
)
def test_no_agent_joins_until_the_rooms_runner_confirms_nobody_can_type(
    store, answer, runner, message, later
):
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server import neutral_room_folder
    from zof_neutral.server.neutral_room_folder import RetryLater
    from zof_neutral.server.room_direct_writes import room_is_joining

    conv, service, _, app = _closing_room(store, runner=runner)
    service.typing_answer = answer
    with pytest.raises(ZofNeutralError) as refused:
        _add(service, conv, app)
    expected = getattr(neutral_room_folder, message) if message else "off"
    assert refused.value.message == expected
    assert isinstance(refused.value, RetryLater) is later
    assert room_members(store.get_conversation(conv.id).labels) == []
    assert service.typing == ["close_typing", "reopen_typing"]
    assert not room_is_joining(conv.id)


def test_typing_is_closed_only_for_the_first_agent_and_never_with_the_flag_off(store):
    conv, service, _, app = _closing_room(store)
    _add_two(service, conv, app)
    assert service.typing == ["close_typing"]


def test_flag_off_a_join_never_touches_the_rooms_terminals(store):
    conv, service, _, app = _closing_room(store, features=FeatureFlags(frozenset()))
    _add_two(service, conv, app)
    assert not hasattr(service, "typing")


def test_one_dropped_input_gets_a_singular_note():
    from zof_neutral.server.neutral_rooms import unsent_note

    assert unsent_note(1) == (
        "A message sent before another agent joined wasn't run. Send it again."
    )


@pytest.mark.parametrize(
    "runner", [_RoomRunner(fail=True), _RoomRunner(status=503)], ids=["unreachable", "refused"]
)
def test_a_failed_interrupt_lets_no_agent_join(store, runner):
    from zof_neutral.server.neutral_room_folder import RetryLater

    conv, service, _, app = _closing_room(store, runner=runner)
    with pytest.raises(RetryLater) as refused:
        _add(service, conv, app)
    assert refused.value.retry_after > 0
    # Nothing saved, so a retry can't add the agent twice; saved inputs wait for it.
    assert room_members(store.get_conversation(conv.id).labels) == []
    assert app.state.session_inputs.waiting == 2


def test_a_busy_room_without_its_runner_lets_no_agent_join(store, monkeypatch):
    from zof_neutral.server.neutral_room_folder import RetryLater

    monkeypatch.setattr(
        "zof_neutral.server.routes._sessions.helpers._session_status_from_cache",
        lambda session, status=None: "running",
    )
    conv, service, _, app = _closing_room(store, runner=False)
    with pytest.raises(RetryLater):
        _add(service, conv, app)
    assert room_members(store.get_conversation(conv.id).labels) == []


def test_an_idle_room_without_its_runner_lets_the_agent_join(store):
    conv, service, _, app = _closing_room(store, runner=False)
    _add(service, conv, app)
    assert len(room_members(store.get_conversation(conv.id).labels)) == 1
    assert app.state.session_inputs.notes != []


def test_a_damaged_agent_label_still_counts_as_a_member(store):
    from zof_neutral.server.neutral_rooms import AGENT_LABEL_PREFIX, has_room_agents

    labels = {AGENT_LABEL_PREFIX + "codex": "not json"}
    assert room_members(labels) == [] and has_room_agents(labels)


def test_flag_off_first_member_leaves_the_rooms_runner_alone(store):
    conv, service, runner, app = _closing_room(store, FeatureFlags())
    _add_two(service, conv, app)
    assert runner.posts == []
    assert app.state.session_inputs.waiting == 2


def test_combined_check_uses_main_lane_runner(store, monkeypatch):
    _bind(monkeypatch)
    monkeypatch.setattr("zof_neutral.server.neutral_rooms._CHECK_POLL_S", 0)
    room = store.create_conversation(title="Payment retries").id

    def runner(session, step, payload):
        if step == "snapshot":
            return {"commit": ("a" if session == "main" else "b") * 40, "head": "0" * 40}
        return {"commit": "c" * 40, "conflicts": [], "pushed": True}

    service = _CheckRoom(store, runner, ["passed"])
    main = RoomAgent("codex", "codex-native", "leila", "main", default=True, main_lane=True)
    member = RoomAgent("claude", "claude-native", "theo", "member-session")
    asyncio.run(service.combined_check(None, room, [main, member]))
    assert [(session, step) for session, step, _ in service.calls] == [
        ("main", "snapshot"),
        ("member-session", "snapshot"),
        ("main", "combine"),
    ]
    assert all(session != room for session, _, _ in service.calls)


def test_a_broken_runner_answer_on_the_commit_check_names_both_causes(store):
    from zof_neutral.errors import ZofNeutralError
    from zof_neutral.server.neutral_rooms import SETTINGS_LABEL

    class _BrokenSecondAnswer(_FolderRoom):
        async def _runner_call(self, session, step, payload):
            self.calls.append((session, step, payload))
            if len(self.calls) > 1:
                raise ValueError("runner sent a body that isn't JSON")
            return _FOLDER

    conv = _folder_room(store)
    store.set_labels(conv.id, {SETTINGS_LABEL: '{"base": "main"}'})
    conv = store.get_conversation(conv.id)
    service = _BrokenSecondAnswer(store, [_FOLDER])
    error = "worktree creation failed: base branch does not exist: main"
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], create_error=error)
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(_start_member(service, store, conv, app))
    assert refused.value.message == (
        "The room's base branch main isn't in this repository, or it has no commit yet. "
        "Pick another base branch, or commit once in it."
    )


def test_main_lane_turn_of_files_alone_sends_no_empty_text(store, monkeypatch):
    sent = []

    class _Recording(_Startup):
        async def enqueue(self, session, event, **kwargs):
            sent.append(event.data["content"])
            return SimpleNamespace(id="sent")

    monkeypatch.setattr(
        "zof_neutral.server.startup_inputs.session_inputs", lambda app: _Recording()
    )
    conv = _lane_room_with_member(store)
    main = _main_lane(store, conv.id)
    service = _TurnRoom(store, _snapshots("a" * 40))
    files = _Files(conv.id)
    service.file_store = cast("FileStore", files)
    shot = {"type": "input_image", "file_id": "shot", "filename": "failure.png"}

    async def scenario():
        await service.agent_turn(None, conv.id, main, "", "theo", [shot])
        await service.shutdown()

    asyncio.run(scenario())
    ((block,),) = sent
    assert block["type"] == "input_image" and block["file_id"] != "shot"


def test_plan_turns_routes_files_alone_to_main_lane():
    assert plan_turns("", CODEX, [CLAUDE], main_lane=True) == [Turn("agent", "codex", "")]
    assert plan_turns("", CODEX, [CLAUDE]) is None


def test_main_lane_on_a_waking_host_answers_retry_later(store, monkeypatch):
    from zof_neutral.server.neutral_room_folder import WAKING, RetryLater

    conv = _lane_room_with_member(store)
    service = _LaneRoom(store, answers=[None])

    async def waking(app, room):
        return True

    monkeypatch.setattr(service, "_start_wake", waking)
    made: list = []
    with pytest.raises(RetryLater) as later:
        _accept(service, store, conv, _lane_app(store, made, []), "add payment retries")
    assert later.value.message == WAKING and later.value.retry_after > 0
    assert made == [] and service.runs == []
    assert _room_texts(store, conv.id) == []


def test_main_lane_keeps_its_own_seen_marker(store):
    from zof_neutral.server.neutral_rooms import SEEN_LABEL_PREFIX

    conv = _lane_room_with_member(store)
    main = _main_lane(store, conv.id)
    lane = store.get_conversation(main.session_id)
    seen = _say(store, conv.id, "user", "Before the flag went off.", by="theo")
    store.set_labels(conv.id, {SEEN_LABEL_PREFIX + "main": seen.id})
    # While the flag was off, the room's own agent read the newer messages.
    newer = _say(store, conv.id, "user", "While the flag was off.", by="theo")
    store.set_labels(conv.id, {SEEN_LABEL_PREFIX + "codex": newer.id})
    sent = asyncio.run(_lane_service(store).with_room_context(lane, _typed("go")))
    block = take_room_context(lane.id, sent.data["stable_id"])
    assert block is not None
    context = block["source_metadata"]["room_context"]
    assert "While the flag was off." in context
    assert "Before the flag went off." not in context
    labels = store.get_conversation(conv.id).labels
    assert labels[SEEN_LABEL_PREFIX + "main"] == newer.id
    assert labels[SEEN_LABEL_PREFIX + "codex"] == newer.id


def _accept_again(store, conv, service, made, adders, app=None):
    app = app or _lane_app(store, made, adders)
    _accept(service, store, store.get_conversation(conv.id), app, "add payment retries")


def test_archived_main_lane_is_replaced_on_the_next_turn(store):
    from zof_neutral.server.neutral_rooms import MAIN_LABEL

    conv = _lane_room_with_member(store)
    old = _main_lane(store, conv.id)
    store.update_conversation(old.session_id, archived=True)
    service = _LaneRoom(store)
    made: list = []
    _accept_again(store, conv, service, made, [])
    new = store.get_conversation(conv.id).labels[MAIN_LABEL]
    assert len(made) == 1 and new != old.session_id
    ((_, default),) = service.runs
    assert default.session_id == new


def test_main_lane_pointing_elsewhere_is_replaced_on_the_next_turn(store):
    from zof_neutral.server.neutral_rooms import MAIN_LABEL

    conv = _lane_room_with_member(store)
    old = _main_lane(store, conv.id)
    # Its session no longer says it is this room's main lane.
    store.set_labels(old.session_id, {MEMBER_ROOM_LABEL: "another-room"})
    service = _LaneRoom(store)
    made: list = []
    _accept_again(store, conv, service, made, [])
    assert len(made) == 1
    assert store.get_conversation(conv.id).labels[MAIN_LABEL] != old.session_id
    # It says it belongs elsewhere, so it isn't this room's to archive.
    assert not store.get_conversation(old.session_id).archived


def test_main_lane_of_a_former_owner_is_replaced_as_the_new_owner(store, monkeypatch):
    from zof_neutral.server.neutral_rooms import MAIN_LABEL

    conv = _lane_room_with_member(store)
    old = _main_lane(store, conv.id)
    service = _LaneRoom(store)
    # The room changed hands; its old lane is still the former owner's.
    service.permissions = cast("PermissionStore", SimpleNamespace())
    monkeypatch.setattr(
        service, "owner", lambda session: "leila" if session == old.session_id else "kai"
    )
    monkeypatch.setattr(service, "_still_allowed", lambda actor, room: True)
    made: list = []
    adders: list[str] = []
    app = _folder_app(store, [_host(ROOM_HOST, "kai")], made)
    create = app.state.session_create

    async def recording(request, adder, body):
        adders.append(adder)
        return await create(request, adder, body)

    app.state.session_create = recording
    _accept(service, store, conv, app, "add payment retries", actor="kai")
    assert adders == ["kai"]
    assert store.get_conversation(conv.id).labels[MAIN_LABEL] != old.session_id
    # The former owner's lane is archived, not left in their list.
    assert store.get_conversation(old.session_id).archived


def test_a_new_session_whose_labels_fail_is_archived(store, monkeypatch):
    conv = _folder_room(store)
    service = _FolderRoom(store, [_FOLDER])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    write = store.set_labels

    def failing(target, labels):
        # The room's entry for the started member can't be written.
        if target == conv.id and '"s":"' in labels.get(member_label("claude"), ""):
            raise RuntimeError("database went away")
        return write(target, labels)

    started: list[str] = []
    create = app.state.session_create

    async def recording(request, adder, body):
        session = await create(request, adder, body)
        started.append(session.id)
        return session

    app.state.session_create = recording
    monkeypatch.setattr(store, "set_labels", failing)
    with pytest.raises(RuntimeError):
        asyncio.run(_start_member(service, store, conv, app))
    (member,) = started
    assert store.get_conversation(member).archived


def test_create_session_without_an_owner_is_refused(store):
    from zof_neutral.errors import ZofNeutralError

    conv = _folder_room(store)
    service = _FolderRoom(store, [_FOLDER])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    agent = RoomAgent("claude", "claude-native", None, None)
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(service._create_session(SimpleNamespace(app=app), conv, agent))
    assert refused.value.message == "This agent has no owner."


def test_a_new_session_cancelled_while_labelled_is_archived(store, monkeypatch):
    conv = _folder_room(store)
    service = _FolderRoom(store, [_FOLDER])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    started: list[str] = []
    create = app.state.session_create

    async def recording(request, adder, body):
        session = await create(request, adder, body)
        started.append(session.id)
        return session

    app.state.session_create = recording

    write = service._label_new_session

    async def label(session, target, labels):
        if target == conv.id:
            monkeypatch.setattr(store, "set_labels", _raise_cancelled)
        return await write(session, target, labels)

    monkeypatch.setattr(service, "_label_new_session", label)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_start_member(service, store, conv, app))
    monkeypatch.undo()
    (member,) = started
    assert store.get_conversation(member).archived


def _raise_cancelled(target, labels):
    raise asyncio.CancelledError


def _room_with_sub_agents(store, monkeypatch, statuses, features=COLLABORATION):
    """A one-agent room with nested sub-agents; every one is on the room's runner."""
    from zof_neutral.server.routes._sessions import helpers

    conv, service, runner, app = _closing_room(store, features=features, waiting=0)
    children, parent = [], conv.id
    for _ in statuses:
        parent = store.create_conversation(kind="sub_agent", parent_conversation_id=parent).id
        children.append(parent)
    monkeypatch.setattr(
        helpers,
        "_session_status_from_cache",
        lambda session, _live=None: dict(zip(children, statuses, strict=True)).get(session),
    )
    steps: list[tuple[str, str, str | None]] = []

    async def connected(_session):
        return runner

    async def call(session, step, payload):
        if step not in ("close_typing", "reopen_typing"):
            return {"ready": True} if step == "rooms_ready" else _FOLDER
        steps.append((session, step, payload.get("room")))
        return {"closed": True, "terminals": []}

    service._runner, service._runner_call = connected, call
    return conv, service, runner, app, children, steps


def _closed_by(store, session):
    return store.get_conversation(session).labels.get("neutral.room.sub_agent")


def test_the_rooms_sub_agents_stop_with_its_agent(store, monkeypatch):
    conv, service, runner, app, children, steps = _room_with_sub_agents(
        store, monkeypatch, ["running", "idle", "waiting"]
    )
    _add(service, conv, app)
    stopped = [path.split("/")[3] for path, body in runner.posts if body == INTERRUPT]
    # The room's agent before and after the save, and each sub-agent, at any depth, between.
    assert stopped == [conv.id, *children, conv.id]
    assert [_closed_by(store, each) for each in children] == [conv.id] * 3
    assert steps == [
        *[(each, "close_typing", conv.id) for each in children],
        (conv.id, "close_typing", None),
    ]
    assert (
        "2 sub-agents stopped because another agent joined. Their changes are kept."
        in service.posted
    )


def test_sub_agents_that_had_finished_close_without_a_word(store, monkeypatch):
    conv, service, _, app, children, _ = _room_with_sub_agents(store, monkeypatch, ["idle"])
    _add(service, conv, app)
    assert _closed_by(store, children[0]) == conv.id
    assert not any("sub-agent" in text for text in service.posted)


def test_flag_off_a_join_leaves_sub_agents_alone(store, monkeypatch):
    conv, service, runner, app, children, steps = _room_with_sub_agents(
        store, monkeypatch, ["running"], features=FeatureFlags(frozenset())
    )
    _add(service, conv, app)
    assert (runner.posts, steps, _closed_by(store, children[0])) == ([], [], None)


def test_the_rooms_sub_agents_work_again_once_it_has_one_agent(store, monkeypatch):
    conv, service, _, app, children, steps = _room_with_sub_agents(
        store, monkeypatch, ["idle", "idle"]
    )
    _add(service, conv, app)
    steps.clear()
    (member,) = room_members(store.get_conversation(conv.id).labels)
    asyncio.run(service.remove(app, conv, "leila", member.key))
    assert [_closed_by(store, each) for each in children] == [None, None]
    assert steps == [(each, "reopen_typing", None) for each in (conv.id, *children)]


@pytest.mark.parametrize("fails", ["stop", "typing", "save"])
def test_no_agent_joins_beside_a_sub_agent_that_would_not_stop(store, monkeypatch, fails):
    from zof_neutral.server.neutral_room_folder import RetryLater

    conv, service, runner, app, children, steps = _room_with_sub_agents(
        store, monkeypatch, ["idle", "running"]
    )
    last = children[-1]
    post, call = runner.post, service._runner_call

    async def failing_post(path, json, timeout, headers=None):
        answer = await post(path, json, timeout, headers)
        return SimpleNamespace(status_code=503) if last in path else answer

    async def failing_call(session, step, payload):
        answer = await call(session, step, payload)
        return {"closed": False} if (session, step) == (last, "close_typing") else answer

    def failing_save(_room, _agent):
        raise RetryLater("no save")

    if fails == "stop":
        runner.post = failing_post
    elif fails == "typing":
        service._runner_call = failing_call
    else:
        service._save_agent = failing_save
    with pytest.raises(RetryLater):
        _add(service, conv, app)
    assert room_members(store.get_conversation(conv.id).labels) == []
    # Back as it was: each sub-agent takes messages and typing again.
    assert [_closed_by(store, each) for each in children] == [None, None]
    assert {each for each, step, _ in steps if step == "reopen_typing"} >= set(children)


def test_a_message_on_its_way_to_a_sub_agent_lands_before_it_is_stopped(store, monkeypatch):
    from zof_neutral.server.room_direct_writes import room_is_joining
    from zof_neutral.server.routes._sessions.orchestration import _mark_dispatch_in_flight

    monkeypatch.setattr("zof_neutral.server.neutral_rooms._DISPATCH_POLL_S", 0.01)
    conv, service, runner, app, (child,), _ = _room_with_sub_agents(store, monkeypatch, ["idle"])
    order, post = [], runner.post

    async def seen(path, json, timeout, headers=None):
        if child in path:
            order.append(f"stopped joining={room_is_joining(child)}")
        return await post(path, json, timeout, headers)

    runner.post = seen

    async def race():
        async def dispatch():
            with _mark_dispatch_in_flight(child):
                await asyncio.sleep(0.05)
                order.append("dispatched")

        sending = asyncio.create_task(dispatch())
        await asyncio.sleep(0)
        await service.add(
            conv, "leila", "claude-native", agent_store=app.state.agent_store, app=app
        )
        await sending

    asyncio.run(race())
    assert order == ["dispatched", "stopped joining=True"]


class _SavedTurn(_Startup):
    """Saved inputs that run *during* at one step, as when the agent is removed right then."""

    def __init__(self, at, during):
        self.at, self.during = at, during
        self.steps: list[str] = []
        self.waiting: list[str] = []
        self.delivered: list[str] = []

    async def _step(self, step):
        self.steps.append(step)
        if step == self.at:
            self.at = None
            await self.during()

    async def enqueue(self, session, event, **kwargs):
        self.waiting.append(event.data["content"][0]["text"])
        await self._step("saved")
        return SimpleNamespace(id="sent")

    async def deliver_pending(self, app, session):
        await self._step("delivering")
        self.delivered += self.waiting
        self.waiting.clear()
        return True

    async def drop_unclaimed(self, session, dropped, *, note_id, note):
        self.waiting.clear()
        self.steps.append("dropped")
        return 1


@pytest.mark.parametrize("at", ["planned", "saved", "delivering"])
@pytest.mark.parametrize("by", ["this server", "another server"])
def test_a_removed_agent_never_takes_the_turn_it_was_about_to_get(store, monkeypatch, at, by):
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Claude").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    claude = RoomAgent("claude", "claude-native", "theo", member)
    store.set_labels(room, {member_label("claude"): encode_member(claude)})
    service = _TurnRoom(store, _snapshots("a" * 40))
    service.features = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
    monkeypatch.setattr(service, "owner", lambda session: "theo")
    removals: list[asyncio.Task] = []
    stopped: list[str | None] = []

    async def stop(app, agent):
        stopped.append(agent.session_id)
        return True

    monkeypatch.setattr(service, "_stop", stop)

    async def remove():
        if by == "another server":
            # Its lock and its saved inputs aren't ours; only the room's record is.
            store.delete_label(room, member_label("claude"))
            return
        conv = store.get_conversation(room)
        removals.append(asyncio.create_task(service.remove(None, conv, "theo", "claude")))
        await asyncio.sleep(0.05)

    async def turn_ends(session, cursor, sent=None):
        # A stopped agent's turn ends once its removal went through.
        await asyncio.gather(*removals)
        return []

    monkeypatch.setattr(service, "_wait_turn", turn_ends)
    startup = _SavedTurn(at, remove)
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: startup)

    async def run():
        if at == "planned":
            await remove()
        said = await service.agent_turn(None, room, claude, "@Claude Code, push it.", "leila")
        await asyncio.gather(*removals)
        return said

    assert asyncio.run(run()) == "Claude Code isn't in this room anymore"
    late = at == "delivering"
    if late:
        # Asked for once the turn was already on its way: the agent is stopped instead.
        assert member in stopped
    else:
        assert startup.delivered == []
    assert startup.waiting == []
    what = "its turn was stopped" if late else "this didn't run"
    assert f"Claude Code isn't in this room anymore, so {what}." in _room_texts(store, room)
    assert service.agent_status(room, claude) != "working"


@pytest.mark.parametrize("at", ["planned", "saved", "delivering"])
def test_an_agent_that_handed_off_never_takes_the_turn_it_was_about_to_get(store, monkeypatch, at):
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Claude").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    claude = RoomAgent("claude", "claude-native", "theo", member)
    store.set_labels(room, {member_label("claude"): encode_member(claude)})
    service = _TurnRoom(store, _snapshots("a" * 40))
    service.features = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
    monkeypatch.setattr(service, "owner", lambda session: "theo")
    stopped: list[str | None] = []

    async def stop(app, agent):
        stopped.append(agent.session_id)
        return True

    monkeypatch.setattr(service, "_stop", stop)

    async def hand_off():
        handed = replace(claude, idle=True, handed_to="codex")
        store.set_labels(room, {member_label("claude"): encode_member(handed)})

    startup = _SavedTurn(at, hand_off)
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: startup)

    async def run():
        if at == "planned":
            await hand_off()
        return await service.agent_turn(None, room, claude, "@Claude Code, push it.", "leila")

    assert asyncio.run(run()) == "Claude Code handed its work on"
    late = at == "delivering"
    # Once its turn was saved, a delivery already under way may need stopping.
    assert stopped == ([] if at == "planned" else [member])
    assert late or startup.delivered == []
    assert startup.waiting == []
    what = "its turn was stopped" if late else "this didn't run"
    assert _room_texts(store, room) == [f"Claude Code handed its work on, so {what}."]


def test_a_hand_off_after_the_turn_keeps_its_reply(store, monkeypatch):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Startup())
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Claude").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    claude = RoomAgent("claude", "claude-native", "theo", member)
    store.set_labels(room, {member_label("claude"): encode_member(claude)})
    handed = replace(claude, idle=True, handed_to="codex")
    service = _TurnRoom(
        store,
        _snapshots("a" * 40),
        during=lambda session: store.set_labels(
            room, {member_label("claude"): encode_member(handed)}
        ),
    )
    service.features = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
    monkeypatch.setattr(service, "owner", lambda session: "theo")
    assert (
        asyncio.run(service.agent_turn(None, room, claude, "@Claude Code, go.", "leila")) is None
    )
    assert not any("handed its work on" in text for text in _room_texts(store, room))


@pytest.mark.parametrize(
    ("stops", "what"),
    [
        (True, "so its turn was stopped"),
        (False, "but its turn couldn't be stopped. Stop it on its computer"),
    ],
)
def test_an_agent_removed_during_its_turn_is_stopped_and_posts_no_reply(
    store, monkeypatch, stops, what
):
    monkeypatch.setattr("zof_neutral.server.startup_inputs.session_inputs", lambda app: _Startup())
    room = store.create_conversation(title="Payment retries").id
    member = store.create_conversation(title="Claude").id
    store.set_labels(member, {MEMBER_ROOM_LABEL: room, MEMBER_KEY_LABEL: "claude"})
    claude = RoomAgent("claude", "claude-native", "theo", member)
    store.set_labels(room, {member_label("claude"): encode_member(claude)})
    # Removed on another server, which couldn't reach the agent's computer to stop it.
    service = _TurnRoom(
        store,
        _snapshots("a" * 40),
        during=lambda session: store.delete_label(room, member_label("claude")),
    )
    service.features = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
    monkeypatch.setattr(service, "owner", lambda session: "theo")
    stopped = []

    async def stop(app, agent):
        stopped.append(agent.session_id)
        return stops

    monkeypatch.setattr(service, "_stop", stop)
    said = asyncio.run(service.agent_turn(None, room, claude, "@Claude Code, go.", "leila"))
    assert said == "Claude Code isn't in this room anymore"
    assert stopped == [member]
    assert _room_texts(store, room) == [f"Claude Code isn't in this room anymore, {what}."]


def test_an_agent_the_owner_adds_gets_the_rooms_connected_apps(store):
    from zof_neutral.stores.mcp_selection import MCP_SELECTION_PREFIX

    conv = _folder_room(store, workspace="/work/notes")
    store.set_labels(conv.id, {MCP_SELECTION_PREFIX + "linear": "1"})
    service = _FolderRoom(store, [{"folder": "/work/notes", "toplevel": "x", "created": False}])
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    created = asyncio.run(_start_member(service, store, conv, app))
    assert created.session_id is not None
    labels = store.get_conversation(created.session_id).labels
    assert labels[MCP_SELECTION_PREFIX + "linear"] == "1"


def test_an_agent_someone_else_adds_keeps_its_own_apps(store, tmp_path):
    from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_OWNER
    from zof_neutral.stores.mcp_selection import MCP_SELECTION_PREFIX

    conv = _folder_room(store, workspace="/work/notes")
    store.set_labels(conv.id, {MCP_SELECTION_PREFIX + "linear": "1"})
    from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

    permissions = SqlAlchemyPermissionStore(f"sqlite:///{tmp_path / 'perms.db'}")
    permissions.grant("owner@example.com", conv.id, LEVEL_OWNER)
    permissions.grant("leila", conv.id, LEVEL_EDIT)
    service = _FolderRoom(store, [{"folder": "/work/notes", "toplevel": "x", "created": False}])
    service.permissions = permissions
    app = _folder_app(store, [_host(ROOM_HOST, "leila")])
    created = asyncio.run(_start_member(service, store, conv, app))
    assert created.session_id is not None
    labels = store.get_conversation(created.session_id).labels
    assert MCP_SELECTION_PREFIX + "linear" not in labels


def test_a_catch_up_conflict_names_its_files_only_for_people_who_may_open_them():
    from zof_neutral.server.neutral_rooms import _catch_up_refusal

    answer = {"conflicts": ["app/menu.py", "app/order.py"]}
    text, without_files = _catch_up_refusal("Codex", "main", answer)
    assert "app/menu.py, app/order.py" in text
    assert without_files is not None and "menu.py" not in without_files
    assert "its work conflicts with the landed work in 2 files." in without_files
    assert _catch_up_refusal("Codex", "main", None)[1] is None


def test_zof_advice_hears_the_file_free_sentence(store):
    from zof_neutral.server.zof_speaker import _room_transcript

    room = store.create_conversation(title="Payment retries").id
    asyncio.run(
        RoomService(store, None).post_zof(
            room, "Codex undid changes to app/menu.py.", without_files="Codex undid 1 file."
        )
    )
    heard = [message["text"] for message in _room_transcript(store, room, "question")]
    assert heard == ["Codex undid 1 file."]
