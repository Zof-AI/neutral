"""Land, hand off and requests from the terminal room view, through the web's own routes.

The server decides who may do each one; on a server with sign-in it takes these only from a
signed-in browser, and the terminal then shows its refusal and the page, never another path.
Each function returns the lines to print; none of them sends anything to an agent.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from zof_neutral_ui_sdk.terminal import _look

from zof_neutral.repl._changes import _reason
from zof_neutral.repl._room import Room, RoomAgent, WaitingRequest

# A preview older than this must be looked at again before it can be confirmed.
PREVIEW_FRESH_S = 300.0
REQUEST_EVENT = "neutral.room.request"
DECISION_EVENT = "neutral.room.request_decided"
LAND_ENDED_EVENT = "neutral.room.land_ended"
BACKGROUND_WORK_RUNNING = "background_work_running"


@dataclass
class Shown:
    """What this terminal showed the person, so a confirmation names exactly that."""

    land: tuple[float, str | None] | None = None
    briefs: dict[str, str] = field(default_factory=dict)
    requests: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Requests already printed, so a refresh announces each one once.
    announced: set[str] = field(default_factory=set)


def _path(room_id: str, *parts: str) -> str:
    return "/v1/sessions/" + "/".join(quote(p, safe="") for p in (room_id, *parts))


def page(client: Any, session_id: str) -> str:
    """The web page for a session, printed in full so it works over SSH."""
    return f"{client._base_url.rstrip('/')}/c/{quote(session_id, safe='')}"


async def _call(client: Any, method: str, url: str, body: Any = None) -> tuple[int, Any]:
    """One request; status 0 with a sentence when the server can't be reached."""
    import httpx

    try:
        resp = await client._http.request(
            method, f"{client._base_url}{url}", json=body, timeout=httpx.Timeout(20.0)
        )
    except Exception:  # noqa: BLE001 — said as a sentence; nothing was done
        return 0, "The server can't be reached. Nothing was done."
    if resp.status_code >= 400:
        return resp.status_code, resp
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, {}


def _refused(status: int, answer: Any, action: str) -> list[str]:
    if status == 0:
        return [f"! {answer}"]
    return [f"! {_look.clean(_reason(answer))}", f"  Nothing was {action}."]


async def land(client: Any, room_id: str, room: Room, shown: Shown, arg: str) -> list[str]:
    """``/land`` shows what would land; ``/land yes`` or ``/land unchecked`` confirms it."""
    if not room.can_manage:
        return ["Only the room's owner and managers can land. The result shows here when they do."]
    if arg not in ("", "yes", "unchecked"):
        return ["Type /land to see what would land."]
    if arg:
        return await _land_start(client, room_id, shown, arg)
    status, answer = await _call(client, "POST", _path(room_id, "land", "preview"))
    if status != 200 or not isinstance(answer, dict):
        return _refused(status, answer, "landed")
    if answer.get("running") is True:
        return ["A Land is already running. Its result shows in the room."]
    confirm = answer.get("confirm") if isinstance(answer.get("confirm"), str) else None
    shown.land = (time.monotonic(), confirm)
    agents = [a for a in answer.get("agents") or [] if isinstance(a, dict)]
    lines = [
        "Land without a check?" if confirm else f"Land {len(agents)} agents' work into the folder",
        "",
    ]
    width = max((len(_look.clean(str(a.get("name") or ""))) for a in agents), default=0)
    for agent in agents:
        files = int(agent.get("files") or 0)
        lines.append(
            f"  {_look.clean(str(agent.get('name') or '')).ljust(width)}  "
            f"{files} file{'s' * (files != 1)}  +{int(agent.get('added') or 0)} "
            f"-{int(agent.get('removed') or 0)}"
            + ("  still working" if agent.get("working") is True else "")
        )
    lines.append("")
    if confirm:
        lines += [
            "  Zof won't check this work, so only overlaps were checked.",
            "  This will be marked Not checked by Zof for everyone.",
            "",
            "Type /land unchecked to go ahead.",
        ]
    else:
        lines += [
            "  Zof checks the combined change first.",
            "",
            "Type /land yes to check, then land.",
        ]
    return lines


async def _land_start(client: Any, room_id: str, shown: Shown, arg: str) -> list[str]:
    seen = shown.land
    if seen is None or time.monotonic() - seen[0] > PREVIEW_FRESH_S:
        return ["Type /land first to see what would land."]
    confirm = seen[1]
    # The unchecked path only with the word for it, and only when the server offered it.
    if (arg == "unchecked") != (confirm is not None):
        return ["That isn't what the preview offered. Type /land to look again."]
    shown.land = None
    status, answer = await _call(
        client, "POST", _path(room_id, "land"), {"confirm": confirm} if confirm else None
    )
    if status != 202:
        return _refused(status, answer, "landed")
    return ["Landing. The result shows in the room when it ends; closing this doesn't stop it."]


def _agent(room: Room, name: str) -> RoomAgent | None:
    found = room.tagged("@" + name.lstrip("@"))
    return (found[0] if found else None) or room.find(name.lstrip("@"))


async def hand_off(client: Any, room_id: str, room: Room, shown: Shown, arg: str) -> list[str]:
    """``/handoff NAME`` shows the brief; ``/handoff NAME to KIND`` starts the next agent."""
    words = arg.split()
    if not words:
        return ["Type /handoff and an agent's name, like /handoff codex."]
    agent = _agent(room, words[0])
    if agent is None:
        return [f"No agent called {_look.clean(words[0])} here."]
    name = _look.clean(agent.name)
    if agent.handed_off:
        return [f"{name} already handed its work on."]
    if agent.session_id is None:
        # The server names an agent's session only to the person who added it.
        return [f"Only the person who added {name} can hand it off."]
    if len(words) == 3 and words[1] == "to":
        return await _hand_off_start(client, room_id, room, shown, agent, words[2])
    if len(words) != 1:
        return [f"Type /handoff {words[0]} to see the brief first."]
    status, answer = await _call(client, "GET", _path(room_id, "agents", agent.key, "handoff"))
    if status != 200 or not isinstance(answer, dict) or not isinstance(answer.get("brief"), str):
        return _refused(status, answer, "handed off")
    brief = answer["brief"]
    shown.briefs[agent.key] = brief
    lines = [
        f"Hand off {name}'s work",
        f"Brief · {int(answer.get('chars') or len(brief)):,} characters · "
        f"about {int(answer.get('tokens') or 0):,} tokens",
        "",
        *("  " + _look.clean(line) for line in brief.splitlines()),
        "",
        f"{name} stops taking work here once the next agent starts.",
    ]
    kinds = [k for k in room.addable if not k[2]]
    if kinds:
        lines.append(f"Start with: /handoff {words[0]} to {kinds[0][0]}")
        lines.append("Kinds: " + ", ".join(f"{k[0]} ({_look.clean(k[1])})" for k in kinds))
    else:
        lines.append("No agent kind can start on the room's computer right now.")
    lines += [f"  {_look.clean(k[1])}: {_look.clean(k[2])}" for k in room.addable if k[2]]
    return lines


async def _hand_off_start(
    client: Any, room_id: str, room: Room, shown: Shown, agent: RoomAgent, kind: str
) -> list[str]:
    brief = shown.briefs.get(agent.key)
    if brief is None:
        return [f"Type /handoff {agent.key} to see the brief first. Nothing starts until you do."]
    choice = next((k for k in room.addable if k[0] == kind.casefold()), None)
    if choice is None:
        return [f"No agent kind called {_look.clean(kind)} here."]
    if choice[2]:
        return [f"! {_look.clean(choice[2])}"]
    status, answer = await _call(
        client,
        "POST",
        _path(room_id, "agents", agent.key, "handoff"),
        {"harness": choice[0], "brief": brief},
    )
    if status == 201:
        shown.briefs.pop(agent.key, None)
        started = _look.clean(str(answer.get("name") or choice[1]))
        return [f"{started} continues {_look.clean(agent.name)}'s work."]
    if status == 409 and _code(answer) == BACKGROUND_WORK_RUNNING:
        return [
            f"! {_look.clean(agent.name)} may still be running a command.",
            f"  Hand off on the web to choose whether to stop it: {page(client, room_id)}",
        ]
    return _refused(status, answer, "handed off")


def _code(resp: Any) -> str | None:
    try:
        code = resp.json().get("error", {}).get("code")
    except Exception:  # noqa: BLE001 — an unreadable body has no code
        return None
    return code if isinstance(code, str) else None


def _in_browser(client: Any, room_id: str) -> str:
    return f"  Only a browser signed in to Neutral can approve or decline: {page(client, room_id)}"


def _asks(request: WaitingRequest) -> str:
    return (
        f"! {_look.clean(request.from_name)} asks your {_look.clean(request.agent_name)} "
        f"to act · {request.id[:8]}"
    )


async def decide(client: Any, room_id: str, room: Room, shown: Shown, arg: str) -> list[str]:
    """``/approve ID`` or ``/decline ID``: where to answer, since only a browser may decide.

    The server refuses a decision from any token, so sending one from here would only fail.
    """
    wanted = arg.strip()
    if not wanted:
        return ["Type /waiting to see what waits for you."]
    known = {r.id: r for r in room.requests}
    for ident, asked in shown.requests.items():
        known.setdefault(
            ident,
            WaitingRequest(
                ident, str(asked.get("agent_name") or ""), str(asked.get("from_name") or "")
            ),
        )
    matches = [r for i, r in known.items() if i.startswith(wanted)]
    if len(matches) != 1:
        return [f"No request {_look.clean(wanted)} waits for you. Type /waiting to see what does."]
    request = matches[0]
    return [
        f"! {_look.clean(request.from_name)}'s request to your "
        f"{_look.clean(request.agent_name)} · {request.id[:8]}",
        _in_browser(client, room_id),
    ]


def waiting(client: Any, room: Room, room_id: str) -> list[str]:
    """Your agents with an approval waiting, teammates' requests to them, and where to answer."""
    mine = [a for a in room.agents if a.status == "waiting" and a.session_id]
    lines = [
        f"! {_look.clean(a.name)} is waiting for approval: {page(client, a.session_id or '')}"
        for a in mine
    ]
    if room.requests:
        lines += [_asks(request) for request in room.requests]
        lines.append(_in_browser(client, room_id))
    return lines or ["Nothing is waiting for you."]


def arrived(room: Room, client: Any, room_id: str, shown: Shown) -> list[str]:
    """The lines for requests to your agents not printed yet; each is announced once."""
    fresh = [r for r in room.requests if r.id not in shown.announced]
    if not fresh:
        return []
    shown.announced.update(r.id for r in fresh)
    return [
        *(_asks(request) for request in fresh),
        "  It runs on your computer and account. Type /waiting to see what waits for you.",
        _in_browser(client, room_id),
    ]


def notice(
    item: dict[str, Any], room: Room, client: Any, room_id: str, shown: Shown
) -> list[str] | None:
    """The lines for a room's request, decision or Land result; ``None`` for anything else."""
    if item.get("type") != "resource_event" or not isinstance(item.get("resource"), dict):
        return None
    resource: dict[str, Any] = item["resource"]
    kind = item.get("event_type")
    if kind == REQUEST_EVENT and isinstance(resource.get("id"), str):
        return _request_lines(resource, room, client, room_id, shown)
    if kind == DECISION_EVENT:
        by = _look.clean(str(resource.get("by_name") or "the agent's owner"))
        status = resource.get("status")
        if status in ("approved", "declined"):
            return [f"{str(status).capitalize()} by {by}"]
        reason = resource.get("reason")
        said = reason if isinstance(reason, str) and reason else "This request ended."
        return [f"! {_look.clean(said)}"]
    if kind == LAND_ENDED_EVENT and isinstance(resource.get("sentence"), str):
        mark = _look.mark("done" if resource.get("outcome") == "landed" else "stopped")
        lines = [f"{mark} {_look.clean(resource['sentence'])}"]
        if resource.get("checked") is False:
            lines.append("  Not checked by Zof.")
        return lines
    return None


def _request_lines(
    resource: dict[str, Any], room: Room, client: Any, room_id: str, shown: Shown
) -> list[str]:
    asker = _look.clean(str(resource.get("from_name") or "Someone"))
    adder = _look.clean(str(resource.get("adder_name") or "its owner"))
    agent = _look.clean(str(resource.get("agent_name") or "an agent"))
    text = [f"  {_look.clean(line)}" for line in str(resource.get("text") or "").splitlines()]
    short = str(resource["id"])[:8]
    if room.me is not None and resource.get("adder") == room.me:
        shown.requests[str(resource["id"])] = resource
        shown.announced.add(str(resource["id"]))
        return [
            f"! {asker} asks your {agent} to act · {short}",
            *text,
            "  It runs on your computer and account.",
            f"  Approve or decline in your browser: {page(client, room_id)}",
        ]
    if room.me is not None and resource.get("from") == room.me:
        return [f"Waiting for {adder} to approve. Nothing runs until then.", *text]
    return [f"{asker} asked {adder}'s {agent}; it waits for {adder}'s OK."]
