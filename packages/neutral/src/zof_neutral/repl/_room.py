"""A room in the chat screen: who wrote each message, the agent list and who gets what you type.

Rendering is pure; :func:`load_room` is the only part that talks to the server. Sending is
unchanged: typed text goes to the room session, and the server applies the room's rules.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from typing import Any

from zof_neutral_ui_sdk.terminal import _look

_MAX_ROWS = 4
# Bounds the reads of your own agents' sessions on each refresh.
_MAX_WAITING_READS = 8
_STATE_WORDS = {"waiting": "waiting for approval"}
_STATE_MARKS = {"waiting": "needs"}
_LEADING_TAG = re.compile(r"^@(\S+)")


@dataclass(frozen=True)
class RoomAgent:
    key: str
    name: str
    status: str
    owner_id: str | None
    owner_name: str
    default: bool
    slot: int
    # The agent's own session, which the server names only to the person who added it.
    session_id: str | None = None
    # It handed its work on and takes no more turns.
    handed_off: bool = False


@dataclass(frozen=True)
class Room:
    """What the terminal knows about a room, as of its last refresh."""

    people: dict[str, str]
    agents: tuple[RoomAgent, ...]
    me: str | None
    title: str = ""
    stale: bool = False
    # The owner or a manager, who may land; the server checks again.
    can_manage: bool = False
    # Kinds of agent the room's computer can start: harness, name, why not ("" when it can).
    addable: tuple[tuple[str, str, str], ...] = ()
    _by_key: dict[str, RoomAgent] = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self) -> None:
        self._by_key.update({a.key: a for a in self.agents})

    def marked_stale(self) -> Room:
        return replace(self, stale=True, _by_key={})

    def with_waiting(self, keys: set[str]) -> Room:
        """The same room with *keys* waiting for their adder's approval."""
        if not keys:
            return self
        agents = tuple(
            replace(a, status="waiting") if a.key in keys and a.status != "offline" else a
            for a in self.agents
        )
        return replace(self, agents=agents, _by_key={})

    @property
    def is_room(self) -> bool:
        return len(self.agents) > 1 or len(self.people) > 1

    def agent(self, key: str) -> RoomAgent | None:
        return self._by_key.get(key)

    def default_agent(self) -> RoomAgent | None:
        return next((a for a in self.agents if a.default), self.agents[0] if self.agents else None)

    def whose(self, agent: RoomAgent) -> str:
        """``yours`` or ``Sam's``: whose computer and account the agent runs on."""
        if agent.owner_id is not None and agent.owner_id == self.me:
            return "yours"
        return f"{_look.clean(agent.owner_name)}'s" if agent.owner_name else ""

    def author(self, created_by: str | None) -> tuple[str, bool]:
        """The name for a person's message and whether it is you."""
        if created_by is None or created_by == self.me:
            return "You", True
        if self.me is None and len(self.people) <= 1:
            # A server without sign-in has one person; every person's message is yours.
            return "You", True
        return _look.clean(self.people.get(created_by, "Someone")), False

    def find(self, tag: str) -> RoomAgent | None:
        """The agent an ``@tag`` names, by key or name, ignoring spaces and case."""
        want = _squash(tag)
        for agent in self.agents:
            if want in (_squash(agent.key), _squash(agent.name)):
                return agent
        return None

    def recipient(self, text: str) -> tuple[RoomAgent | None, str]:
        """Who Enter sends to, and a note when a leading ``@name`` matches no agent here."""
        match = _LEADING_TAG.match(text)
        if match:
            agent = self.find(match.group(1).rstrip(",.:;"))
            if agent is None:
                return None, f"no agent called @{_look.clean(match.group(1))} here"
            return agent, ""
        return self.default_agent(), ""


def _squash(text: str) -> str:
    return re.sub(r"[\s_\-·]+", "", text).casefold()


def _state(agent: dict[str, Any]) -> str:
    """The web's states: working, idle or offline; anything unknown reads as offline."""
    status = str(agent.get("status") or "").lower()
    if status in ("working", "busy", "running", "in_progress"):
        return "working"
    if status in ("idle", "ready", "waiting") or (agent.get("idle") is True and not status):
        return "idle"
    return "offline"


def room_from_members(body: dict[str, Any], me: str | None, title: str = "") -> Room:
    """Parse the members reply; colour slots follow join order until the server stores them."""
    people = {
        str(p["id"]): str(p.get("name") or p["id"])
        for p in body.get("people") or []
        if isinstance(p, dict) and p.get("id")
    }
    agents = []
    for i, raw in enumerate(
        a for a in body.get("agents") or [] if isinstance(a, dict) and a.get("key")
    ):
        slot = raw.get("colour_slot") if isinstance(raw.get("colour_slot"), int) else i + 1
        agents.append(
            RoomAgent(
                key=str(raw["key"]),
                name=str(raw.get("name") or raw["key"]),
                status=_state(raw),
                owner_id=raw.get("added_by") if isinstance(raw.get("added_by"), str) else None,
                owner_name=str(raw.get("added_by_name") or ""),
                default=bool(raw.get("default")),
                slot=slot,
                session_id=raw["session_id"] if isinstance(raw.get("session_id"), str) else None,
                handed_off=raw.get("idle") is True,
            )
        )
    addable = tuple(
        (str(k["harness"]), str(k.get("name") or k["harness"]), str(k.get("blocked") or ""))
        for k in body.get("addable") or []
        if isinstance(k, dict) and isinstance(k.get("harness"), str)
    )
    return Room(
        people=people,
        agents=tuple(agents),
        me=me,
        title=title,
        can_manage=body.get("can_manage") is True,
        addable=addable,
    )


async def load_room(client: Any, session_id: str, title: str = "") -> tuple[Room | None, bool]:
    """Fetch the room's members and who you are.

    :returns: The room (``None`` for a one-agent chat) and whether the server answered.
    """
    import httpx

    base = client._base_url
    timeout = httpx.Timeout(5.0)
    try:
        resp = await client._http.get(f"{base}/v1/sessions/{session_id}/members", timeout=timeout)
    except Exception:  # noqa: BLE001 — the list is a view; the server still enforces the room
        return None, False
    if resp.status_code in (403, 404):
        return None, True
    if resp.status_code != 200:
        return None, False
    try:
        body = resp.json()
    except ValueError:
        return None, False
    me: str | None = None
    try:
        who = await client._http.get(f"{base}/v1/me", timeout=timeout)
        raw = who.json() if who.status_code == 200 else {}
        me = raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else None
    except Exception:  # noqa: BLE001 — without an identity, others' messages still show their names
        me = None
    room = room_from_members(body if isinstance(body, dict) else {}, me, title)
    if not room.is_room:
        return None, True
    return room.with_waiting(await _waiting_for_approval(client, room, timeout)), True


async def _waiting_for_approval(client: Any, room: Room, timeout: Any) -> set[str]:
    """Your own agents whose sessions hold an approval; others' sessions aren't yours to read."""
    waiting: set[str] = set()
    mine = [a for a in room.agents if a.session_id and a.status != "offline"]
    for agent in mine[:_MAX_WAITING_READS]:
        try:
            resp = await client._http.get(
                f"{client._base_url}/v1/sessions/{agent.session_id}", timeout=timeout
            )
            count = resp.json().get("pending_elicitations_count") if resp.status_code == 200 else 0
        except Exception:  # noqa: BLE001 — unknown reads as not waiting; the card still shows
            continue
        if isinstance(count, int) and count > 0:
            waiting.add(agent.key)
    return waiting


def agent_rows(room: Room, columns: int) -> list[list[tuple[str, str]]]:
    """The pinned list: a title row, then at most four agents, then a count of the rest.

    Every row fits in ``columns - 2``, so each takes exactly one screen line.
    """
    room_for = max(8, columns - _look.RIGHT_MARGIN)
    people, count = len(room.people), len(room.agents)
    facts = f"{people} {'person' if people == 1 else 'people'} · {count} agent{'s' * (count != 1)}"
    if room.stale:
        facts += " · as of last refresh"
    lead = " " * _look.GUTTER + _look.mark("rule") + " "
    name_room = room_for - len(lead) - 2 - _look.width(facts)
    if name_room < 6:
        facts = _look.fit(facts, max(0, room_for - len(lead) - 8))
        name_room = room_for - len(lead) - 2 - _look.width(facts)
    name = _look.fit(_look.clean(room.title) or "Room", max(1, name_room))
    title: list[tuple[str, str]] = [("class:bar", lead), ("class:label", name)]
    if facts:
        title.append(("class:muted", "  " + facts))
    if columns < 60:
        working = sum(a.status == "working" for a in room.agents)
        waiting = sum(a.status == "waiting" for a in room.agents)
        parts = [f"{working} working"] + ([f"{waiting} waiting"] if waiting else [])
        line = f"Agents: {', '.join(parts)}, {count - working - waiting} not"
        return [title, [("class:muted", "    " + _look.fit(line, room_for - 4))]]
    rank = {"waiting": 0, "working": 1, "idle": 2, "offline": 3}
    ordered = sorted(room.agents, key=lambda a: (rank[a.status], room.whose(a) != "yours"))
    rows = [title]
    shown = ordered[:_MAX_ROWS]
    state_width = max(11, *(len(state_label(a.status)) for a in shown)) if shown else 11
    name_width = min(24, max(8, room_for - 4 - state_width - 2 - 2 - 8))
    for agent in shown:
        state = state_label(agent.status)
        style = {"working": "class:state-working", "waiting": "class:state-needs"}.get(
            agent.status, "class:muted"
        )
        used = 4 + state_width + 2 + name_width + 2
        rows.append(
            [
                ("", "    "),
                (style, state.ljust(state_width)),
                ("", "  "),
                (
                    f"class:agent-{(agent.slot - 1) % 5 + 1}",
                    _look.fit(_look.clean(agent.name), name_width).ljust(name_width),
                ),
                ("class:muted", "  " + _look.fit(room.whose(agent), max(0, room_for - used))),
            ]
        )
    rest = ordered[_MAX_ROWS:]
    if rest:
        rows.append([("class:muted", f"    and {len(rest)} more")])
    return rows


def state_label(status: str) -> str:
    """``● working``, ``○ idle``, ``◌ offline`` or ``! waiting for approval``."""
    return f"{_look.mark(_STATE_MARKS.get(status, status))} {_STATE_WORDS.get(status, status)}"


def who_is_here(room: Room) -> list[str]:
    """Everyone in the room for ``/people``: the people, then every agent with its state."""
    people = [
        f"{_look.clean(name)} (you)" if pid == room.me else _look.clean(name)
        for pid, name in room.people.items()
    ]
    lines = [f"{_look.clean(room.title) or 'Room'}", f"  People  {', '.join(people) or 'none'}"]
    width = max((len(_look.clean(a.name)) for a in room.agents), default=0)
    for agent in room.agents:
        state = "handed off" if agent.handed_off else state_label(agent.status)
        default = "  gets untagged messages" if agent.default else ""
        lines.append(
            f"  {state:<22}  {_look.clean(agent.name).ljust(width)}  {room.whose(agent)}{default}"
        )
    return lines
