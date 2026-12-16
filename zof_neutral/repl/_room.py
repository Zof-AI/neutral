"""A room in the chat screen: who wrote each message, the agent list and who gets what you type.

Rendering is pure; :func:`load_room` is the only part that talks to the server. Sending is
unchanged: typed text goes to the room session, and the server applies the room's rules.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from zof_neutral_ui_sdk.terminal import _look

_MAX_ROWS = 4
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


@dataclass(frozen=True)
class Room:
    """What the terminal knows about a room, as of its last refresh."""

    people: dict[str, str]
    agents: tuple[RoomAgent, ...]
    me: str | None
    title: str = ""
    stale: bool = False
    _by_key: dict[str, RoomAgent] = field(default_factory=dict, compare=False, repr=False)

    def __post_init__(self) -> None:
        self._by_key.update({a.key: a for a in self.agents})

    def marked_stale(self) -> Room:
        return Room(
            people=self.people, agents=self.agents, me=self.me, title=self.title, stale=True
        )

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
            )
        )
    return Room(people=people, agents=tuple(agents), me=me, title=title)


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
    return (room if room.is_room else None), True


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
        line = _look.fit(f"Agents: {working} working, {count - working} not", room_for - 4)
        return [title, [("class:muted", "    " + line)]]
    rank = {"working": 0, "idle": 1, "offline": 2}
    ordered = sorted(room.agents, key=lambda a: (rank[a.status], room.whose(a) != "yours"))
    rows = [title]
    name_width = min(24, max(8, room_for - 4 - 11 - 2 - 2 - 8))
    for agent in ordered[:_MAX_ROWS]:
        state = f"{_look.mark(agent.status)} {agent.status}"
        style = "class:state-working" if agent.status == "working" else "class:muted"
        used = 4 + 11 + 2 + name_width + 2
        rows.append(
            [
                ("", "    "),
                (style, state.ljust(11)),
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
