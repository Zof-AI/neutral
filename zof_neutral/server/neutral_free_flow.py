"""Free Flow: a person gives a room one goal, its agents take turns and organize themselves,
then Zof runs the combined check and, on a pass, offers Land and a link to open a pull request.

The run never merges or lands anything itself. Agents hand the turn to each other with a tag
that starts a sentence, read through the room's own tag rules (:func:`sentence_tags`), and get
their instructions as the hidden turn notice of :meth:`RoomService.agent_turn`. A hand-off a
person starts during a run (:meth:`RoomService.start_handoff`) puts the new agent in the old
one's place, and the end of a run goes through :meth:`RoomLand.after_check` like Land's.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, TypeVar
from urllib.parse import quote

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.neutral_room_requests import needs_ok
from zof_neutral.server.neutral_rooms import (
    MEMBER_ROOM_LABEL,
    RoomAgent,
    Turn,
    _item_text,
    addable_agents,
    default_agent,
    publish_members_changed,
    room_members,
    room_settings,
    sentence_tags,
)

if TYPE_CHECKING:
    from zof_neutral.entities import Conversation, ConversationItem
    from zof_neutral.server.neutral_rooms import RoomService

_logger = logging.getLogger(__name__)

FREE_FLOW_LABEL = "neutral.free_flow"
MAX_TURNS = 12
TIME_LIMIT_S = 45 * 60
# How often a run checks, during a turn, that the person who started it may still edit the room.
ACCESS_POLL_S = 15.0
PERSON_ONLY = "Only a person can start or stop Free Flow."
FREE_FLOW_HOLDS = "Free Flow is running. The agents will see your message on their next turn."
_STATES = frozenset({"running", "done", "stopped"})

_DONE = re.compile(r"^status:\s*done\b", re.I)
# custom-lint: disable-next=workspace-scoped-cache -- room ids are globally unique
_stops: dict[str, asyncio.Event] = {}
# A hand-off started during a run: the new agent's key -> (the old agent's key, its brief).
# custom-lint: disable-next=workspace-scoped-cache -- room ids are globally unique
_handoffs: dict[str, dict[str, tuple[str, str]]] = {}
_Result = TypeVar("_Result")


NEEDS_OWNER = (
    "Free Flow runs the room's agent on the room owner's account, so only the owner can start it."
)


def needs_their_ok(service: Any, agent: RoomAgent, actor: str) -> bool:
    """Whether *agent*'s turn needs its adder's OK, which a run can't stop to ask for."""
    if not service.collaboration or service.permissions is None:
        return False
    return needs_ok(agent, actor)


def free_flow_running(room: str) -> bool:
    """Whether a run is live in this server; the label alone can outlive a restart."""
    return room in _stops


def free_flow_state(room: str, labels: dict[str, str]) -> dict[str, Any] | None:
    """The room's Free Flow for clients: ``state``, ``turn``, ``max`` and the ``agent`` whose
    turn it is. A ``running`` label with no live run, as after a restart, reads as stopped."""
    try:
        stored = json.loads(labels.get(FREE_FLOW_LABEL) or "")
    except ValueError:
        return None
    if not isinstance(stored, dict) or stored.get("state") not in _STATES:
        return None
    state = stored["state"]
    if state == "running" and not free_flow_running(room):
        state = "stopped"
    turn, limit, agent = stored.get("turn"), stored.get("max"), stored.get("agent")
    return {
        "state": state,
        "turn": turn if isinstance(turn, int) else 0,
        "max": limit if isinstance(limit, int) else MAX_TURNS,
        "agent": agent if isinstance(agent, str) and state == "running" else None,
    }


def free_flow_label(state: str, actor: str, turn: int, started: int, agent: str | None) -> str:
    """The compact JSON kept in the room's Free Flow label."""
    label = {
        "state": state,
        "by": actor,
        "turn": turn,
        "max": MAX_TURNS,
        "at": started,
        "agent": agent,
    }
    return json.dumps(label, separators=(",", ":"))


def free_flow_brief(goal: str, me: RoomAgent, others: list[RoomAgent]) -> str:
    """What an agent is told on its first turn: the goal and how to coordinate, no roles."""
    names = ", ".join(agent.name for agent in others) or "nobody else"
    return (
        f"Free Flow. Goal: {goal}\n\n"
        f"You are {me.name}. Also in this room: {names}. Nobody has a fixed role, so agree "
        "who does what among yourselves.\n"
        "- If there's no plan in the room yet, post one; otherwise amend it and claim.\n"
        "- Start your part with a line Claim: <what you take> so no one repeats it.\n"
        "- Keep your changes small.\n"
        "- To hand over, start a sentence with one agent's tag, for example: "
        f"@{(others[0] if others else me).name}, take the UI.\n"
        "- If a person posts in the room, their message comes first.\n"
        "- End every reply with a last line: Status: working or Status: done. "
        "Say Status: done only when your part is finished and nothing is left for you.\n"
        "Zof checks the combined change when everyone is done."
    )


# Later turns: the brief is already in the agent's session.
NEXT_TURN = (
    "Your turn in Free Flow. Read what's new in the room, continue your part, "
    "end with Status: working or Status: done."
)


def turn_line(agent: RoomAgent) -> str:
    """The visible text of *agent*'s turn; the brief or NEXT_TURN rides hidden with it."""
    return (
        f"Free Flow: {agent.name}'s turn. Read the room and continue; "
        "end with Status: working or Status: done."
    )


def reported_done(text: str) -> bool:
    """Whether the reply's last non-empty line is ``Status: done``, markdown aside."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return False
    # Agents dress the line up: **Status: done**, `Status: done`, > or - in front.
    line = re.sub(r"[*`_]", "", lines[-1]).lstrip("> -\t")
    return _DONE.match(line) is not None


def next_speaker(
    reply: str, agents: list[RoomAgent], last: RoomAgent, done: set[str]
) -> RoomAgent:
    """The agent a reply hands over to, else the next one in order who isn't done.

    Only a tag that starts the reply or a sentence hands over, as in a person's message.
    """
    by_key = {agent.key: agent for agent in agents}
    for _, tagged in sentence_tags(reply, agents):
        if tagged.kind == "agent" and tagged.target != last.key and tagged.target in by_key:
            return by_key[tagged.target]
    start = agents.index(last) if last in agents else -1
    order = agents[start + 1 :] + agents[: start + 1]
    return next((agent for agent in order if agent.key not in done), order[0])


def stop_free_flow(room: str) -> bool:
    """Ask the room's run to end now, mid-turn included; whether one was running."""
    stop = _stops.get(room)
    if stop is None:
        return False
    stop.set()
    return True


def follow_handoff(room: str, source: str, successor: str, brief: str) -> bool:
    """Put *successor* in *source*'s place in the room's run; whether a run takes it.

    The run sends *brief* with the successor's first turn, so a hand-off never queues a
    turn of its own behind the whole run.
    """
    if not free_flow_running(room):
        return False
    _handoffs.setdefault(room, {})[successor] = (source, brief)
    return True


def _base_branch(service: RoomService, room: str, labels: dict[str, str]) -> str | None:
    """The branch a pull request should target: the room's base, else the one it landed on."""
    base = room_settings(labels).base
    if base:
        return base
    landed = service._last_landed(room)
    return landed[0] if landed and landed[0] else None


def ship_link(repo: str, room: str, base: str | None) -> str:
    """GitHub's page to open a pull request from the room's combined branch into *base*.

    Without a known base GitHub offers the repository's default branch.
    """
    head = quote(f"neutral/{room}/combined", safe="/")
    spec = f"{quote(base, safe='/')}...{head}" if base else head
    return f"https://github.com/{repo}/compare/{spec}?expand=1"


async def _unless_stopped(
    work: Awaitable[_Result], stop: asyncio.Event, timeout: float | None = None
) -> tuple[bool, _Result | None]:
    """Run *work* until it ends, *stop* is set or *timeout* passes; whether it ended."""
    task = asyncio.ensure_future(work)
    waiter = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({task, waiter}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finished = task.done()
    finally:
        waiter.cancel()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    return finished, task.result() if finished else None


def _reply_after(
    service: RoomService, room: str, agent: RoomAgent, after: str | None
) -> ConversationItem | None:
    """*agent*'s reply mirrored into the room since the item *after*, if any."""
    from zof_neutral.entities.conversation import MessageData

    rows = service.store.list_items(room, order="desc", type="message", limit=20).data
    for item in rows:
        if item.id == after:
            return None
        data = item.data
        if (
            isinstance(data, MessageData)
            and data.room_agent is not None
            and data.room_agent.key == agent.key
        ):
            return item
    return None


def _newest_item(service: RoomService, room: str) -> str | None:
    rows = service.store.list_items(room, order="desc", type="message", limit=1).data
    return rows[0].id if rows else None


async def _watch_access(
    service: RoomService, room: str, actor: str, stop: asyncio.Event, lost: asyncio.Event
) -> None:
    """End the run, mid-turn too, once its starter can't edit the room or it is closed."""
    while not stop.is_set():
        await asyncio.sleep(ACCESS_POLL_S)
        if not await asyncio.to_thread(service._still_allowed, actor, room):
            lost.set()
            stop.set()
            return


async def run_free_flow(
    service: RoomService,
    app: Any,
    room: str,
    actor: str,
    goal: str,
    agents: list[RoomAgent],
) -> None:
    """Run the agents' turns on *goal*, then check the combined change.

    An agent that can't take a turn or leaves the room is out of the run; the others go on,
    and the run halts only when none is left.
    """
    from zof_neutral.server.neutral_room_land import RoomLand

    stop = _stops.setdefault(room, asyncio.Event())
    lost = asyncio.Event()
    started = int(time.time())
    turn = 0
    # The caller has already marked the room running.
    current = "running"
    agents = list(agents)
    took: dict[str, RoomAgent] = {}
    done: set[str] = set()
    briefed: set[str] = set()
    speaker = agents[0]
    watcher = asyncio.create_task(
        _watch_access(service, room, actor, stop, lost), name=f"neutral-free-flow-access-{room}"
    )

    async def mark(state: str, agent: RoomAgent | None = None) -> None:
        nonlocal current
        current = state
        value = free_flow_label(state, actor, turn, started, agent.name if agent else None)
        await asyncio.to_thread(service.store.set_labels, room, {FREE_FLOW_LABEL: value})
        publish_members_changed(room)

    async def halt(why: str | None = None) -> None:
        if why is None and lost.is_set():
            why = "the person who started it no longer has access"
        # A person's Stop needs no reason after it.
        await service.post_zof(room, f"Free Flow stopped: {why}." if why else "Free Flow stopped.")
        await mark("stopped")

    def drop(agent: RoomAgent) -> None:
        nonlocal speaker
        if speaker is agent and len(agents) > 1:
            speaker = next_speaker("", agents, agent, done)
        agents.remove(agent)
        done.discard(agent.key)

    async def follow_room() -> bool:
        """Apply removals and hand-offs since the last turn; whether anything changed."""
        nonlocal speaker
        fresh = await asyncio.to_thread(service.store.get_conversation, room)
        present = {a.key: a for a in room_members(fresh.labels if fresh else {})}
        handed = _handoffs.get(room, {})
        changed = False
        for agent in list(agents):
            if agent.default:
                continue
            now = present.get(agent.key)
            successor = present.get(now.handed_to or "") if now and now.idle else None
            if successor is not None and needs_their_ok(service, successor, actor):
                await service.post_zof(
                    room,
                    f"{successor.name} runs on another person's account, so it's out of this run.",
                )
                drop(agent)
                changed = True
            elif successor is not None and successor.key in handed:
                await service.post_zof(
                    room, f"{successor.name} takes {agent.name}'s place in Free Flow."
                )
                agents[agents.index(agent)] = successor
                if speaker is agent:
                    speaker = successor
                done.discard(agent.key)
                changed = True
            elif now is None or now.idle:
                await service.post_zof(
                    room, f"{agent.name} was removed from the room, so it's out of this run."
                )
                drop(agent)
                changed = True
        return changed

    try:
        async with service._turn_locks.setdefault(room, asyncio.Lock()):
            names = ", ".join(agent.name for agent in agents)
            # Quoted, so a goal can't read as Zof's own words.
            quoted = "\n".join(f"> {line}" for line in goal.splitlines())
            await service.post_zof(
                room,
                f"Free Flow started with this goal:\n\n{quoted}\n\n{names} will plan and "
                "split the work themselves. Zof checks the combined change when they're done.",
            )
            await mark("running", speaker)
            deadline = time.monotonic() + TIME_LIMIT_S
            limit = ""
            time_limit = f"Free Flow reached its {TIME_LIMIT_S // 60} minute time limit."
            while any(agent.key not in done for agent in agents):
                if stop.is_set():
                    return await halt()
                if not await asyncio.to_thread(service._still_allowed, actor, room):
                    lost.set()
                    return await halt()
                if await follow_room():
                    continue
                if turn >= MAX_TURNS:
                    limit = f"Free Flow reached its limit of {MAX_TURNS} turns."
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    limit = time_limit
                    break
                others = [agent for agent in agents if agent is not speaker]
                notice = NEXT_TURN
                if speaker.key not in briefed:
                    notice = free_flow_brief(goal, speaker, others)
                    handed = _handoffs.get(room, {}).pop(speaker.key, None)
                    if handed is not None:
                        notice = f"{handed[1]}\n\n{notice}"
                briefed.add(speaker.key)
                await mark("running", speaker)
                before = await asyncio.to_thread(_newest_item, service, room)
                finished, failed = await _unless_stopped(
                    service.agent_turn(
                        app, room, speaker, turn_line(speaker), actor, notice=notice
                    ),
                    stop,
                    left,
                )
                if not finished:
                    # End the agent's turn too, not only the wait for it.
                    await service._stop(app, speaker, "interrupt")
                    if stop.is_set():
                        return await halt()
                    limit = time_limit
                    break
                turn += 1
                if failed is not None:
                    await service.post_zof(
                        room, f"{speaker.name} couldn't take its turn, so it's out of this run."
                    )
                    drop(speaker)
                    continue
                took[speaker.key] = speaker
                item = await asyncio.to_thread(_reply_after, service, room, speaker, before)
                # A turn that posted nothing mustn't reuse an older reply's status.
                reply = _item_text(item) if item is not None else ""
                (done.add if reported_done(reply) else done.discard)(speaker.key)
                speaker = next_speaker(reply, agents, speaker, done)
            if limit:
                await service.post_zof(room, limit)
            if not took:
                return await halt("no agent finished a turn")
            if stop.is_set():
                return await halt()
            await mark("running")
            fresh = await asyncio.to_thread(service.store.get_conversation, room)
            checked = [
                agent
                for agent in (service.room_agents(fresh) if fresh else [])
                if agent.default or (agent.key in took and not agent.idle)
            ]
            finished, outcome = await _unless_stopped(
                service.combined_check(app, room, checked), stop
            )
            if not finished:
                return await halt()
            # The one path from a finished check to Land, as for a retest and the button.
            if await RoomLand(service).after_check(room, outcome, actor):
                repo, _ = await service._room_repository(room)
                labels = fresh.labels if fresh else {}
                base = await asyncio.to_thread(_base_branch, service, room, labels)
                link = ship_link(repo, room, base) if repo else None
                await service.post_zof(
                    room,
                    "Ready to ship. An owner or manager can Land it in the room's folder"
                    + (f", or open the pull request: {link}" if link else "."),
                )
            elif outcome is not None and outcome.status == "failed":
                await service.post_zof(
                    room,
                    "The combined change isn't ready to ship. Ask the agents to fix it, "
                    "then press Go again.",
                )
            elif outcome is not None and outcome.status in ("running", "inconclusive"):
                await service.post_zof(room, "The check didn't finish. Ask @Zof to retest.")
            await mark("done")
    except asyncio.CancelledError:
        # The server is shutting down; tell the room if it still can, without holding it up.
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                service.post_zof(room, "Free Flow stopped because the server restarted."), 5
            )
        raise
    except Exception:
        _logger.exception("free flow failed room=%s", room)
        await service.post_zof(room, "Free Flow stopped because something went wrong.")
        await mark("stopped")
    finally:
        watcher.cancel()
        if current == "running":
            # Cancelled, or the error handler failed: don't leave the room marked running.
            try:
                await mark("stopped")
            except Exception:
                _logger.exception("could not mark free flow stopped room=%s", room)
        _stops.pop(room, None)
        _handoffs.pop(room, None)


def ready_harnesses(app: Any, conv: Conversation, actor: str) -> list[str]:
    """The agent kinds ready on the room's computer, when *actor* owns it and it is live."""
    from zof_neutral.harness_availability import reported_harness_availability
    from zof_neutral.stores.host_store import host_is_live

    hosts = getattr(app.state, "host_store", None)
    host = hosts.get_host(conv.host_id) if hosts is not None and conv.host_id else None
    if host is None or host.user_id != actor or not host_is_live(host):
        return []
    return [
        native.harness
        for native in addable_agents(getattr(app.state, "agent_store", None))
        if reported_harness_availability(native.harness, host.configured_harnesses)[0] is True
    ]


async def start_free_flow(
    service: RoomService, request: Any, conv: Conversation, actor: str, goal: str
) -> list[str]:
    """Add the agents ready on the room's computer, start them, and begin the run.

    Only the room's own agent and *actor*'s agents take part: another person's agent runs
    on their computer and login. Returns the names of the agents taking part.
    """
    app = request.app
    room = conv.id
    if room in _stops:
        raise ZofNeutralError(
            "Free Flow is already running in this room.", code=ErrorCode.CONFLICT
        )
    # Claimed before any await, so a second Go sees the run.
    stop = _stops[room] = asyncio.Event()
    added: list[RoomAgent] = []
    try:
        fresh = await asyncio.to_thread(service.store.get_conversation, room) or conv
        if fresh.archived or fresh.labels.get(MEMBER_ROOM_LABEL):
            raise ZofNeutralError("Session not found", code=ErrorCode.NOT_FOUND)
        owner = await asyncio.to_thread(service.owner, room)
        default = default_agent(fresh, owner)
        if default is None:
            raise ZofNeutralError(
                "Free Flow needs a room with a coding agent.", code=ErrorCode.INVALID_INPUT
            )
        if needs_their_ok(service, default, actor):
            raise ZofNeutralError(NEEDS_OWNER, code=ErrorCode.FORBIDDEN)
        # Zof combines every change on the room's computer, so the agents must run there.
        refusal = await asyncio.to_thread(service._other_host, app, fresh, actor)
        if refusal is not None:
            raise ZofNeutralError(refusal, code=ErrorCode.CONFLICT)
        own = [a for a in room_members(fresh.labels) if a.added_by == actor and not a.idle]
        ready = await asyncio.to_thread(ready_harnesses, app, fresh, actor)
        have = {agent.harness for agent in [default, *own]}
        wanted = [harness for harness in ready if harness not in have]
        if 1 + len(own) + len(wanted) < 2:
            raise ZofNeutralError(
                "Free Flow needs at least two coding agents that are ready on the room's "
                "computer.",
                code=ErrorCode.INVALID_INPUT,
            )
        for harness in wanted:
            added.append(
                await service.add(
                    fresh,
                    actor,
                    harness,
                    agent_store=getattr(app.state, "agent_store", None),
                    app=app,
                )
            )
        async with service._member_locks.setdefault(room, asyncio.Lock()):
            fresh = await asyncio.to_thread(service.store.get_conversation, room) or fresh
            agents: list[RoomAgent] = []
            for member in room_members(fresh.labels):
                if member.added_by == actor and not member.idle:
                    agents.append(await service.ensure_member_session(request, fresh, member))
        # The room's agent works in its own copy, never in the room's folder (only Land is).
        lane = await service._main_lane_for(
            request, fresh, owner, [Turn("agent", default.key, "")]
        )
        if lane is None or not lane.main_lane:
            raise ZofNeutralError(
                "Free Flow needs the room's agent in its own copy.", code=ErrorCode.CONFLICT
            )
        agents.insert(0, lane)
        value = free_flow_label("running", actor, 0, int(time.time()), lane.name)
        await asyncio.to_thread(service.store.set_labels, room, {FREE_FLOW_LABEL: value})
        publish_members_changed(room)
        task = asyncio.create_task(
            run_free_flow(service, app, room, actor, goal, agents),
            name=f"neutral-free-flow-{room}",
        )
    except BaseException:
        if _stops.get(room) is stop:
            del _stops[room]
        # A start that fails leaves the room as it was.
        for agent in added:
            with contextlib.suppress(Exception):
                latest = await asyncio.to_thread(service.store.get_conversation, room)
                await service.remove(app, latest or conv, actor, agent.key)
        raise
    service._tasks.add(task)
    task.add_done_callback(service._tasks.discard)
    return [agent.name for agent in agents]
