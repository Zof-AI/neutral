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
_LEVEL_EDIT = 2
# Commands that work in a room; the rest change one agent's own session, or are its skills.
ROOM_COMMANDS = frozenset(
    {
        "/people",
        "/waiting",
        "/handoff",
        "/land",
        "/approve",
        "/decline",
        "/changes",
        "/help",
        "/?",
        "/quit",
        "/exit",
        "/theme",
        "/history",
        "/logs",
        "/report",
        "/switch",
    }
)
SHELL_OFF = (
    "! is off in a room: your shell could change the room's folder, which only Land may. "
    "Use another terminal."
)
COMMAND_OFF = "Open your agent's own session to change this. /help lists what works in a room."
VIEW_ONLY = "You can only view this room, so nothing was sent. Ask its owner for edit access."
ACCESS_UNKNOWN = "Couldn't check your access to this room, so nothing was sent. Try again."
LOADING = "This chat's room hasn't loaded yet, so nothing was sent. Try again in a moment."
_ZOF = "zof"

_STATE_MARKS = {"waiting": "needs"}
_LEADING_TAG = re.compile(r"^@(\S+)")
_TAG_END = " \t\n,:;!?."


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
class WaitingRequest:
    """A teammate's request to your agent; the server shows its text only in a browser."""

    id: str
    agent_name: str
    from_name: str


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
    # Your access level (1 view, 2 edit, 3 manage, 4 owner); ``None`` on a server without sharing.
    level: int | None = None
    # Whether *level* was read; an unread level sends nothing.
    access_known: bool = True
    # Teammates' requests waiting for your OK, as of the last refresh.
    requests: tuple[WaitingRequest, ...] = ()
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

    def with_requests(self, requests: tuple[WaitingRequest, ...]) -> Room:
        return replace(self, requests=requests, _by_key={})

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

    def tagged(self, text: str) -> tuple[RoomAgent | None, str] | None:
        """The agent a leading ``@name`` names, with the word typed; ``None`` without a tag.

        Mirrors the web's tags (``roomTags.ts``): a name, its key, its label after ``·``, or the
        kind's first word for an unnamed agent, longest first, ending at a space or punctuation.
        """
        match = _LEADING_TAG.match(text)
        if match is None:
            return None
        after = text[1:]
        best: tuple[int, RoomAgent] | None = None
        for agent in self.agents:
            for alias in _aliases(agent):
                end = len(alias)
                if after[:end].casefold() != alias.casefold():
                    continue
                if end < len(after) and after[end] not in _TAG_END:
                    continue
                if best is None or end > best[0]:
                    best = (end, agent)
        if best is not None:
            return best[1], after[: best[0]]
        return None, match.group(1).rstrip(",.:;!?")

    def recipient(self, text: str) -> tuple[RoomAgent | None, str]:
        """Who Enter sends to, and a note when a leading ``@name`` matches no agent here."""
        found = self.tagged(text)
        if found is None or leads_with_zof(text):
            return self.default_agent(), ""
        if found[0] is None:
            return None, f"no agent called @{_look.clean(found[1])} here"
        return found[0], ""


def _aliases(agent: RoomAgent) -> set[str]:
    names = {agent.name, agent.key}
    first = agent.name.split(" ")[0]
    label = agent.name.split(" · ")[1] if " · " in agent.name else ""
    if label:
        names.add(label)
        if " " not in label:
            names.add(f"{first}-{label}")
    elif not agent.key.split("-")[-1].isdigit():
        names |= {first, f"{first}-code", f"{first}code"}
    return {name for name in names if name}


def closed(room: Room | None, loaded: bool) -> bool:
    """Whether room rules apply: a room, or a chat whose room isn't known yet (fails closed)."""
    return room is not None or not loaded


def gate_refusal(room: Room | None, loaded: bool, text: str) -> str | None:
    """:func:`input_refusal` for a loaded room; until the room loads, only room commands go."""
    if room is not None:
        return input_refusal(room, text)
    if loaded:
        return None
    first = text.split()[0] if text.split() else ""
    if first.startswith("/") and "/" not in first[1:] and first.lower() in ROOM_COMMANDS:
        return None
    return LOADING


def input_refusal(room: Room, text: str) -> str | None:
    """Why typed *text* must not leave this terminal, as on the web; ``None`` lets it go.

    The server checks again; this keeps a message from reaching an agent you couldn't message
    from the web, and keeps the terminal from doing what only Land or an agent's own session may.
    """
    if text.startswith("!") and not text.startswith("!!"):
        return SHELL_OFF
    first = text.split()[0] if text.split() else ""
    if first.startswith("/") and "/" not in first[1:]:
        return None if first.lower() in ROOM_COMMANDS else COMMAND_OFF
    if not room.access_known:
        return ACCESS_UNKNOWN
    if room.level is not None and room.level < _LEVEL_EDIT:
        return VIEW_ONLY
    found = room.tagged(text)
    if found is None or leads_with_zof(text):
        return None
    agent, tag = found
    if agent is None:
        return (
            f"No agent called @{_look.clean(tag)} here, so nothing was sent. /people lists who is."
        )
    if agent.handed_off:
        name = _look.clean(agent.name)
        return f"{name} handed its work on, so nothing was sent. /people shows who has it."
    return None


def leads_with_zof(text: str) -> bool:
    """Whether a message starts by tagging Zof, which isn't one of the room's agents."""
    match = _LEADING_TAG.match(text)
    return match is not None and _squash(match.group(1).rstrip(",.:;!?")) == _ZOF


def waits_for_ok(room: Room, agent: RoomAgent) -> str:
    """``waits for Sam's OK``: your message to a teammate's agent needs its adder's approval."""
    if room.me is None or len(room.agents) < 2 or agent.owner_id in (None, room.me):
        return ""
    return f"waits for {room.whose(agent)} OK" if room.whose(agent) else "waits for its owner's OK"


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
        me = me_id(who.json() if who.status_code == 200 else None)
    except Exception:  # noqa: BLE001 — without an identity, others' messages still show their names
        me = None
    room = room_from_members(body if isinstance(body, dict) else {}, me, title)
    if not room.is_room:
        return None, True
    level, known = await _access_level(client, session_id, timeout)
    room = replace(room, level=level, access_known=known, _by_key={})
    room = room.with_requests(await _waiting_requests(client, session_id, room, timeout))
    return room.with_waiting(await _waiting_for_approval(client, room, timeout)), True


def me_id(body: Any) -> str | None:
    """Your user ID from ``GET /v1/me``, which names it ``user_id``; ``None`` when unsaid."""
    found = body.get("user_id") if isinstance(body, dict) else None
    return found if isinstance(found, str) and found else None


def waiting_requests(body: Any) -> tuple[WaitingRequest, ...]:
    """Parse ``GET /requests``; an entry missing a field is left out."""
    raw = body.get("requests") if isinstance(body, dict) else None
    return tuple(
        WaitingRequest(r["id"], r["agent_name"], r["from_name"])
        for r in raw or []
        if isinstance(r, dict)
        and all(isinstance(r.get(k), str) for k in ("id", "agent_name", "from_name"))
    )


async def _waiting_requests(
    client: Any, session_id: str, room: Room, timeout: Any
) -> tuple[WaitingRequest, ...]:
    """Requests waiting for you; asked only when an agent here is yours (its session is named)."""
    if not any(a.session_id for a in room.agents):
        return ()
    try:
        resp = await client._http.get(
            f"{client._base_url}/v1/sessions/{session_id}/requests", timeout=timeout
        )
        return waiting_requests(resp.json()) if resp.status_code == 200 else ()
    except Exception:  # noqa: BLE001 — unread reads as none; the web still shows the card
        return ()


async def _access_level(client: Any, session_id: str, timeout: Any) -> tuple[int | None, bool]:
    """Your level in the room, and whether it could be read; ``None`` where nothing is shared."""
    try:
        resp = await client._http.get(
            f"{client._base_url}/v1/sessions/{session_id}", timeout=timeout
        )
        body = resp.json() if resp.status_code == 200 else None
    except Exception:  # noqa: BLE001 — unread access sends nothing
        return None, False
    if not isinstance(body, dict):
        return None, False
    level = body.get("permission_level")
    if level is None:
        return None, True
    return (level, True) if isinstance(level, int) else (None, False)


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
