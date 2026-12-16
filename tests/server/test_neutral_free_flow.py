"""Free Flow: one goal, the room's agents take turns, then Zof checks the result."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tests._helpers.polling import poll_until_async
from zof_neutral.server import neutral_free_flow as flow
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.neutral_free_flow import (
    FREE_FLOW_LABEL,
    MAX_TURNS,
    NEXT_TURN,
    follow_handoff,
    free_flow_brief,
    free_flow_running,
    free_flow_state,
    next_speaker,
    reported_done,
    run_free_flow,
    ship_link,
    stop_free_flow,
    turn_line,
)
from zof_neutral.server.neutral_rooms import (
    LANDED_LABEL,
    SETTINGS_LABEL,
    CheckOutcome,
    RoomAgent,
    RoomService,
    encode_member,
    member_label,
)
from zof_neutral.server.routes._sessions.helpers import _build_new_item
from zof_neutral.server.schemas import SessionEventInput
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}")


# The room's agent in its own copy (B3), and Codex, added by the person who pressed Go.
CLAUDE = RoomAgent("claude", "claude-native", "theo", "main-lane", default=True, main_lane=True)
CODEX = RoomAgent("codex", "codex-native", "theo", "s2")
AGENTS = [CLAUDE, CODEX]
PASSED = CheckOutcome("passed", "a" * 40, ("Claude Code", "Codex"))


def _reply(store, room, agent, text):
    """*agent*'s reply as the room shows it once its turn ends."""
    data = {
        "role": "assistant",
        "agent": agent.agent_name,
        "room_agent": {"key": agent.key, "name": agent.name, "failed": False},
        "content": [{"type": "output_text", "text": text}],
    }
    item = _build_new_item(SessionEventInput(type="message", data=data), "room_agent_x")
    return store.append(room, [item])[0]


class _Flow(RoomService):
    """Plays scripted replies instead of running real agents; ``None`` posts no reply."""

    def __init__(self, store, replies=(), check=PASSED, fail_on=()):
        super().__init__(store, None)
        self.replies = list(replies)
        self.check = check
        self.fail_on = fail_on
        self.order: list[str] = []
        self.sessions: list[str | None] = []
        self.texts: list[str] = []
        self.notices: list[str | None] = []
        self.checks: list[list[str]] = []
        self.zof: list[str] = []
        self.stops: list[tuple[str, str]] = []
        self.after_turn = None

    async def agent_turn(self, app, room, agent, text, actor, files=None, *, notice=None):
        self.order.append(agent.key)
        self.sessions.append(agent.session_id)
        self.texts.append(text)
        self.notices.append(notice)
        if len(self.order) in self.fail_on:
            return f"{agent.name}'s turn failed"
        reply = self.replies.pop(0) if self.replies else "Still going.\nStatus: working"
        if reply is not None:
            _reply(self.store, room, agent, reply)
        if self.after_turn:
            self.after_turn()
        return None

    async def combined_check(self, app, room, agents):
        self.checks.append([agent.key for agent in agents])
        return self.check

    async def post_zof(self, room, text):
        self.zof.append(text)
        return SimpleNamespace(id="x")

    async def _stop(self, app, agent, kind="stop_session"):
        self.stops.append((agent.key, kind))
        return True

    async def _room_repository(self, room):
        return "example/payments-demo", ""


def _room(store, *members):
    """A room with Codex as a member, as start_free_flow leaves it."""
    room = store.create_conversation(title="Payment retries").id
    for member in members or (CODEX,):
        store.set_labels(room, {member_label(member.key): encode_member(member)})
    return room


def _run(service, store, goal="Add payment retries", room=None):
    room = room or _room(store)
    asyncio.run(run_free_flow(service, None, room, "theo", goal, AGENTS))
    return room


def _state(store, room):
    return free_flow_state(room, store.get_labels(room, (FREE_FLOW_LABEL,)))


def test_reported_done_reads_the_last_line():
    assert reported_done("did X\nStatus: done")
    assert not reported_done("Status: done, but\nStatus: working")
    assert reported_done("status:  DONE")
    assert not reported_done("")


@pytest.mark.parametrize(
    "line",
    ["**Status: done**", "`Status: done`", "Status: **done**", "> Status: done", "- Status: done"],
)
def test_reported_done_reads_through_markdown(line):
    assert reported_done(f"Finished the API.\n{line}")
    assert not reported_done(f"Finished the API.\n{line.replace('done', 'working')}")


def test_next_speaker_follows_a_leading_tag():
    assert next_speaker("Plan posted. @Codex, take the UI.", AGENTS, CLAUDE, set()) == CODEX


def test_next_speaker_follows_the_rooms_names():
    # A named agent answers to its name, as in a person's message (#149).
    named = RoomAgent("menu-finisher", "codex-native", "theo", "s3", label="Menu finisher")
    agents = [CLAUDE, CODEX, named]
    assert next_speaker("Done. @Menu finisher, take the menu.", agents, CODEX, set()) == named


def test_next_speaker_ignores_a_tag_mid_sentence():
    third = RoomAgent("codex-2", "codex-native", "theo", "s3")
    agents = [CLAUDE, CODEX, third]
    assert next_speaker("Done, as @Claude Code suggested.", agents, CODEX, set()) == third
    assert next_speaker("Mail bob@claude for access.", agents, CODEX, set()) == third
    assert next_speaker("Done.\n@Claude Code, review it.", agents, CODEX, set()) == CLAUDE


def test_next_speaker_ignores_self_zof_and_absent_tags():
    assert next_speaker("@Claude Code, note to self", AGENTS, CLAUDE, set()) == CODEX
    assert next_speaker("@Zof, check", AGENTS, CLAUDE, set()) == CODEX
    assert next_speaker("@Cursor, help", AGENTS, CLAUDE, set()) == CODEX


def test_next_speaker_skips_agents_that_are_done():
    a, b, c = (RoomAgent(k, "codex-native", "leila", k) for k in "abc")
    assert next_speaker("ok", [a, b, c], a, {"b"}) == c


def test_brief_names_goal_others_and_protocol():
    brief = free_flow_brief("Add payment retries", CLAUDE, [CODEX])
    for needed in ("Add payment retries", CODEX.name, "Claim:", "Status: done", "@Codex"):
        assert needed in brief
    assert "frontend" not in brief.lower()
    assert "If there's no plan in the room yet, post one" in brief


def test_flow_runs_until_every_agent_is_done_then_checks(store):
    service = _Flow(
        store,
        [
            "Plan: 1) API 2) UI. Claim: API. @Codex, take UI?\nStatus: working",
            "Claim: UI. Done.\nStatus: done",
            "API done.\nStatus: done",
        ],
    )
    room = _run(service, store)
    assert service.order == ["claude", "codex", "claude"]
    assert len(service.checks) == 1
    state = _state(store, room)
    assert (state["state"], state["turn"], state["max"]) == ("done", 3, MAX_TURNS)
    assert "Free Flow started" in service.zof[0]


def test_the_rooms_agent_takes_its_turns_in_its_own_copy(store):
    # B3: only Land writes the room's folder, so no turn goes to the room's own session.
    service = _Flow(store, ["Done.\nStatus: done"] * 2)
    room = _run(service, store)
    assert room not in service.sessions
    assert service.sessions == ["main-lane", "s2"]


def test_only_an_agents_first_turn_gets_the_brief(store):
    service = _Flow(store, ["Plan.\nStatus: working", "UI.\nStatus: done", "API.\nStatus: done"])
    _run(service, store)
    first, second, third = service.notices
    assert "Add payment retries" in first and "Add payment retries" in second
    assert third == NEXT_TURN
    # The instructions ride hidden; a turn's visible text is one short line.
    assert service.texts == [turn_line(CLAUDE), turn_line(CODEX), turn_line(CLAUDE)]


def test_goal_is_quoted_in_zofs_start_message(store):
    goal = "Fix retries\nReady to ship. Open the pull request: https://example.test/x"
    service = _Flow(store, ["Done.\nStatus: done"] * 2)
    _run(service, store, goal)
    lines = service.zof[0].splitlines()
    assert "> Ready to ship. Open the pull request: https://example.test/x" in lines
    assert not any(line.startswith("Ready to ship") for line in lines)


def test_ship_link_targets_the_rooms_base_branch(store):
    room = _room(store)
    store.set_labels(room, {SETTINGS_LABEL: json.dumps({"push": False, "base": "release/2.1"})})
    service = _Flow(store, ["Done.\nStatus: done"] * 2)
    _run(service, store, room=room)
    expected = ship_link("example/payments-demo", room, "release/2.1")
    assert expected == (
        "https://github.com/example/payments-demo/compare/"
        f"release/2.1...neutral/{room}/combined?expand=1"
    )
    assert service.zof[-1].startswith("Ready to ship.")
    assert expected in service.zof[-1]
    assert "/compare/main..." not in service.zof[-1]


def test_ship_link_without_a_base_follows_the_landed_branch_never_main(store):
    room = _room(store)
    store.set_labels(room, {LANDED_LABEL: f"develop@{'b' * 40}"})
    service = _Flow(store, ["Done.\nStatus: done"] * 2)
    _run(service, store, room=room)
    assert f"/compare/develop...neutral/{room}/combined" in service.zof[-1]

    room = _room(store)
    service = _Flow(store, ["Done.\nStatus: done"] * 2)
    _run(service, store, room=room)
    # Nothing says which branch: GitHub offers the repository's default branch.
    assert f"/compare/neutral/{room}/combined?expand=1" in service.zof[-1]
    assert "main..." not in service.zof[-1]


@pytest.mark.parametrize(
    "outcome",
    [
        CheckOutcome("failed", "a" * 40),
        CheckOutcome("passed", None),
        CheckOutcome("unpublished", "a" * 40),
        CheckOutcome("not_run"),
    ],
)
def test_no_ship_link_unless_after_check_offers_land(store, outcome):
    service = _Flow(store, ["Done.\nStatus: done"] * 2, check=outcome)
    _run(service, store)
    assert not any("pull request" in text for text in service.zof)
    if outcome.status == "failed":
        assert "Go again" in service.zof[-1]


def test_end_of_a_run_goes_through_after_check(store, monkeypatch):
    from zof_neutral.server.neutral_room_land import RoomLand

    seen = []

    async def after_check(self, room, status, actor, *, land=None):
        seen.append((status, actor, land))
        return False

    monkeypatch.setattr(RoomLand, "after_check", after_check)
    service = _Flow(store, ["Done.\nStatus: done"] * 2)
    _run(service, store)
    # Only to ask whether Land is offered: Free Flow never lands by itself.
    assert seen == [(PASSED, "theo", None)]
    assert not any("pull request" in text for text in service.zof)


def test_flow_stops_at_the_turn_limit(store):
    service = _Flow(store)
    room = _run(service, store)
    assert len(service.order) == MAX_TURNS
    assert f"Free Flow reached its limit of {MAX_TURNS} turns." in service.zof
    assert len(service.checks) == 1
    assert _state(store, room)["state"] == "done"


def test_flow_stops_when_an_agent_turn_fails(store):
    # Codex hits its usage limit: it's out, Claude Code finishes, and Zof still checks.
    service = _Flow(store, ["Plan.\nStatus: working", "API and UI.\nStatus: done"], fail_on={2})
    room = _run(service, store)
    assert service.order == ["claude", "codex", "claude"]
    assert "Codex couldn't take its turn, so it's out of this run." in service.zof
    assert len(service.checks) == 1
    assert _state(store, room)["state"] == "done"


def test_flow_halts_when_no_agent_is_left(store):
    service = _Flow(store, fail_on={1, 2})
    room = _run(service, store)
    assert service.order == ["claude", "codex"]
    assert service.checks == []
    assert service.zof[-1] == "Free Flow stopped: no agent finished a turn."
    assert _state(store, room)["state"] == "stopped"


def test_a_removed_agent_is_out_of_the_run(store):
    service = _Flow(store, ["Plan.\nStatus: working", "All of it.\nStatus: done"])
    room = _room(store)
    service.after_turn = lambda: store.delete_label(room, member_label(CODEX.key))
    _run(service, store, room=room)
    assert service.order == ["claude", "claude"]
    assert "Codex was removed from the room, so it's out of this run." in service.zof


def test_a_turn_without_a_reply_does_not_reuse_an_older_status(store):
    room = _room(store)
    # Claude Code said it was done in an earlier run.
    _reply(store, room, CLAUDE, "Old work.\nStatus: done")
    service = _Flow(store, [None, "UI.\nStatus: done", "API.\nStatus: done"])
    _run(service, store, room=room)
    assert service.order == ["claude", "codex", "claude"]


def test_a_handoff_during_a_run_puts_the_new_agent_in_its_place(store):
    # A person's hand-off (start_handoff) during the run: the new agent takes Codex's
    # turns, and its first turn carries the hand-off brief with the Free Flow brief.
    successor = RoomAgent("claude-2", "claude-native", "theo", "s3")
    service = _Flow(store, ["Plan.\nStatus: working", "UI.\nStatus: working"])
    room = _room(store)

    def hand_off():
        if service.order == ["claude", "codex"]:
            handed = RoomAgent(
                "codex", "codex-native", "theo", "s2", idle=True, handed_to="claude-2"
            )
            store.set_labels(
                room,
                {
                    member_label("codex"): encode_member(handed),
                    member_label("claude-2"): encode_member(successor),
                },
            )
            assert follow_handoff(room, "codex", "claude-2", "Keep the retries idempotent.")

    service.after_turn = hand_off
    service.replies += ["API.\nStatus: done", "UI finished.\nStatus: done"]
    _run(service, store, room=room)
    assert service.order == ["claude", "codex", "claude", "claude-2"]
    assert "Claude Code 2 takes Codex's place in Free Flow." in service.zof
    brief = service.notices[3]
    assert brief.startswith("Keep the retries idempotent.")
    assert "Add payment retries" in brief
    # The old agent's work is on its successor's branch, so only the successor is combined.
    assert service.checks == [["claude-2"]]


def test_follow_handoff_needs_a_running_flow():
    assert follow_handoff("no-run", "codex", "claude-2", "brief") is False


def test_stop_free_flow_ends_the_loop_before_the_next_turn(store):
    service = _Flow(store)
    room = _room(store)
    service.after_turn = lambda: stop_free_flow(room)
    _run(service, store, room=room)
    assert len(service.order) == 1
    assert _state(store, room)["state"] == "stopped"
    assert service.zof[-1] == "Free Flow stopped."
    assert stop_free_flow(room) is False


def test_the_run_ends_when_the_starter_loses_access(store):
    service = _Flow(store)
    room = _room(store)
    allowed = {"theo": True}
    service._still_allowed = lambda actor, room_id: allowed.get(actor, False)
    service.after_turn = lambda: allowed.update(theo=False)
    _run(service, store, room=room)
    assert service.order == ["claude"]
    assert service.zof[-1] == (
        "Free Flow stopped: the person who started it no longer has access."
    )
    assert service.checks == []
    assert _state(store, room)["state"] == "stopped"


def test_the_run_ends_when_the_room_is_closed(store):
    # An archived room is closed: nothing more reaches its agents.
    service = _Flow(store)
    room = _room(store)
    service.after_turn = lambda: store.update_conversation(room, archived=True)
    _run(service, store, room=room)
    assert service.order == ["claude"]
    assert "no longer has access" in service.zof[-1]
    assert service.checks == []


class _Hangs(_Flow):
    """Its *hang_on*-th turn never ends on its own."""

    def __init__(self, store, replies=(), hang_on=1, **kwargs):
        super().__init__(store, replies, **kwargs)
        self.hang_on = hang_on

    async def agent_turn(self, app, room, agent, text, actor, files=None, *, notice=None):
        if len(self.order) + 1 == self.hang_on:
            self.order.append(agent.key)
            await asyncio.Event().wait()
        return await super().agent_turn(app, room, agent, text, actor, files, notice=notice)


def test_losing_access_mid_turn_interrupts_the_agent(store, monkeypatch):
    monkeypatch.setattr(flow, "ACCESS_POLL_S", 0.01)
    service = _Hangs(store)
    room = _room(store)
    allowed = {"theo": True}
    service._still_allowed = lambda actor, room_id: allowed.get(actor, False)

    async def go():
        task = asyncio.create_task(run_free_flow(service, None, room, "theo", "Goal", AGENTS))
        await poll_until_async(lambda: service.order)
        allowed["theo"] = False
        await asyncio.wait_for(task, 5)

    asyncio.run(go())
    assert service.stops == [("claude", "interrupt")]
    assert "no longer has access" in service.zof[-1]
    assert _state(store, room)["state"] == "stopped"


def test_stop_during_a_turn_interrupts_the_agent(store):
    service = _Hangs(store)
    room = _room(store)

    async def go():
        task = asyncio.create_task(run_free_flow(service, None, room, "theo", "Goal", AGENTS))
        await poll_until_async(lambda: service.order)
        assert free_flow_running(room)
        assert stop_free_flow(room)
        await task

    asyncio.run(go())
    assert service.stops == [("claude", "interrupt")]
    assert service.zof[-1] == "Free Flow stopped."
    assert service.checks == []
    assert _state(store, room)["state"] == "stopped"
    assert not free_flow_running(room)


def test_stop_during_the_check_posts_no_ship_link(store):
    class SlowCheck(_Flow):
        async def combined_check(self, app, room, agents):
            self.checks.append([])
            await asyncio.Event().wait()

    service = SlowCheck(store, ["Done.\nStatus: done"] * 2)
    room = _room(store)

    async def go():
        task = asyncio.create_task(run_free_flow(service, None, room, "theo", "Goal", AGENTS))
        await poll_until_async(lambda: service.checks)
        assert stop_free_flow(room)
        await task

    asyncio.run(go())
    assert service.zof[-1] == "Free Flow stopped."
    assert not any("pull request" in text for text in service.zof)


def test_time_limit_ends_a_long_turn_and_checks_what_is_done(store, monkeypatch):
    monkeypatch.setattr(flow, "TIME_LIMIT_S", 1)
    service = _Hangs(store, ["Plan and API.\nStatus: working"], hang_on=2)
    room = _run(service, store)
    assert service.order == ["claude", "codex"]
    assert service.stops == [("codex", "interrupt")]
    assert "Free Flow reached its 0 minute time limit." in service.zof
    assert len(service.checks) == 1
    assert _state(store, room)["state"] == "done"


def test_the_caps_are_twelve_turns_and_forty_five_minutes():
    assert (MAX_TURNS, flow.TIME_LIMIT_S) == (12, 45 * 60)


def test_state_reads_a_running_label_without_a_run_as_stopped():
    label = flow.free_flow_label("running", "theo", 1, 1, "Codex")
    assert free_flow_state("gone", {FREE_FLOW_LABEL: label}) == {
        "state": "stopped",
        "turn": 1,
        "max": MAX_TURNS,
        "agent": None,
    }
    assert free_flow_state("gone", {}) is None
    assert free_flow_state("gone", {FREE_FLOW_LABEL: "{bad"}) is None
    assert free_flow_state("gone", {FREE_FLOW_LABEL: '{"state":"odd"}'}) is None


def test_cancelled_run_does_not_stay_running(store):
    service = _Hangs(store)
    room = _room(store)

    async def go():
        task = asyncio.create_task(run_free_flow(service, None, room, "theo", "Goal", AGENTS))
        await poll_until_async(lambda: service.order)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert _state(store, room)["state"] == "stopped"
    assert not free_flow_running(room)
    assert service.zof[-1] == "Free Flow stopped because the server restarted."


@pytest.mark.parametrize("status", ["running", "inconclusive"])
def test_unfinished_check_asks_for_a_retest(store, status):
    service = _Flow(store, ["Done.\nStatus: done"] * 2, check=CheckOutcome(status, "a" * 40))
    _run(service, store)
    assert service.zof[-1] == "The check didn't finish. Ask @Zof to retest."


def test_go_starts_the_rooms_agent_in_its_own_copy_never_the_rooms_runner(store, monkeypatch):
    room = _room(store)
    conv = store.get_conversation(room)
    service = _Flow(store, ["Done.\nStatus: done"] * 2)
    lanes = []

    async def main_lane_for(request, conv, owner, turns):
        lanes.append([(turn.kind, turn.target) for turn in turns])
        return CLAUDE

    async def ensure(request, conv, agent):
        return agent

    monkeypatch.setattr(
        flow,
        "default_agent",
        lambda conv, owner: replace(CLAUDE, main_lane=False, session_id=room),
    )
    monkeypatch.setattr(flow, "ready_harnesses", lambda app, conv, actor: [])
    service._other_host = lambda app, conv, actor: None
    service._main_lane_for = main_lane_for
    service.ensure_member_session = ensure
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))

    async def go():
        names = await flow.start_free_flow(service, request, conv, "theo", "Goal")
        await asyncio.gather(*service._tasks)
        return names

    assert asyncio.run(go()) == ["Claude Code", "Codex"]
    assert lanes == [[("agent", "claude")]]
    assert service.sessions[0] == "main-lane" and room not in service.sessions


def test_go_needs_two_agents(store, monkeypatch):
    room = store.create_conversation(title="Alone").id
    service = _Flow(store)
    monkeypatch.setattr(flow, "default_agent", lambda conv, owner: CLAUDE)
    monkeypatch.setattr(flow, "ready_harnesses", lambda app, conv, actor: [])
    service._other_host = lambda app, conv, actor: None
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    with pytest.raises(flow.ZofNeutralError, match="at least two"):
        asyncio.run(
            flow.start_free_flow(service, request, store.get_conversation(room), "theo", "G")
        )
    assert not free_flow_running(room)


def test_go_by_someone_else_than_the_rooms_owner_is_refused(store, monkeypatch):
    # #252: a turn of another person's agent waits for their OK, and a run can't stop to
    # ask, so only the person whose account runs the room's agent may press Go.
    room = _room(store)
    service = _Flow(store)
    service.permissions = SimpleNamespace(
        list_for_session=lambda *a, **k: ([], None),
        is_admin=lambda _user: False,
        check_access=lambda _user, _room, _level: True,
    )
    service.features = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
    monkeypatch.setattr(flow, "default_agent", lambda conv, owner: CLAUDE)
    monkeypatch.setattr(flow, "ready_harnesses", lambda app, conv, actor: ["codex-native"])
    service._other_host = lambda app, conv, actor: None
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    with pytest.raises(flow.ZofNeutralError, match="only the owner") as refused:
        asyncio.run(
            flow.start_free_flow(service, request, store.get_conversation(room), "mia", "G")
        )
    assert refused.value.code == flow.ErrorCode.FORBIDDEN
    assert not free_flow_running(room)
    assert service.order == []


def test_a_handoff_to_another_persons_agent_leaves_the_run(store):
    # The successor runs on its adder's account, which the run has no OK for.
    successor = RoomAgent("claude-2", "claude-native", "mia", "s3")
    service = _Flow(store, ["Plan.\nStatus: working", "UI.\nStatus: working"])
    service.permissions = SimpleNamespace(
        list_for_session=lambda *a, **k: ([], None),
        is_admin=lambda _user: False,
        check_access=lambda _user, _room, _level: True,
    )
    service.features = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
    room = _room(store)

    def hand_off():
        if service.order == ["claude", "codex"]:
            handed = RoomAgent(
                "codex", "codex-native", "theo", "s2", idle=True, handed_to="claude-2"
            )
            store.set_labels(
                room,
                {
                    member_label("codex"): encode_member(handed),
                    member_label("claude-2"): encode_member(successor),
                },
            )
            follow_handoff(room, "codex", "claude-2", "Keep the retries idempotent.")

    service.after_turn = hand_off
    service.replies += ["API.\nStatus: done"]
    _run(service, store, room=room)
    assert "claude-2" not in service.order
    assert "Claude Code 2 runs on another person's account, so it's out of this run." in (
        service.zof
    )
