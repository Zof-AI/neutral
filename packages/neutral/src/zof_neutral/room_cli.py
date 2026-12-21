"""``zof-neutral room``: the rooms you can open, and opening one in the chat screen.

Listing and choosing are pure; the command only reads the same routes the web uses, and the
room view sends through the room's own message route, where the server applies its rules.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Any

import click

from zof_neutral.room_bring_cli import SIGN_IN, UNREACHABLE, _Stop, _stop

# The server's labels (server/neutral_rooms.py): an added agent; an agent's own session.
_AGENT_LABEL_PREFIX = "neutral.agent."
_MEMBER_ROOM_LABEL = "neutral.room"
_SUB_AGENT_LABEL = "neutral.room.sub_agent"
_LIST_LIMIT = 200
# An ID prefix shorter than this could name a room by accident.
_MIN_ID_PREFIX = 6


@dataclass(frozen=True)
class RoomRow:
    id: str
    title: str
    agents: int
    yours: bool
    updated_at: float


def is_room(item: dict[str, Any], me: str | None) -> bool:
    """A chat with added agents, or one shared between people; never an agent's own session."""
    labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
    if _MEMBER_ROOM_LABEL in labels or _SUB_AGENT_LABEL in labels:
        return False
    if any(str(key).startswith(_AGENT_LABEL_PREFIX) for key in labels):
        return True
    owner = item.get("owner")
    return item.get("shared_with_others") is True or (
        isinstance(owner, str) and me is not None and owner != me
    )


def rooms_from_sessions(items: list[Any], me: str | None) -> list[RoomRow]:
    """The rooms in a page of ``GET /v1/sessions``, newest first."""
    rows = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        if not is_room(item, me):
            continue
        labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
        added = sum(str(key).startswith(_AGENT_LABEL_PREFIX) for key in labels)
        owner = item.get("owner")
        updated = item.get("updated_at")
        rows.append(
            RoomRow(
                id=item["id"],
                title=str(item.get("title") or "").strip(),
                # The room's own agent, then each one added.
                agents=1 + added,
                yours=owner is None or owner == me,
                updated_at=float(updated) if isinstance(updated, int | float) else 0.0,
            )
        )
    return sorted(rows, key=lambda row: row.updated_at, reverse=True)


def choose_room(rows: list[RoomRow], wanted: str) -> RoomRow | str:
    """The room *wanted* names, by ID, ID prefix or exact name; else what to say instead."""
    wanted = wanted.strip()
    for row in rows:
        if row.id == wanted:
            return row
    named = [row for row in rows if row.title.casefold() == wanted.casefold()]
    if not named and len(wanted) >= _MIN_ID_PREFIX:
        named = [row for row in rows if row.id.startswith(wanted)]
    if len(named) == 1:
        return named[0]
    if named:
        ids = ", ".join(row.id for row in named)
        return f"More than one room is called {wanted!r}. Open one by its ID: {ids}"
    return f"No room called {wanted!r} that you can open. Run `zof-neutral room` to list them."


def room_lines(rows: list[RoomRow], now: float) -> list[str]:
    """One line per room: name, agents, whose, how long ago, and the ID to open it with."""
    if not rows:
        return ["No rooms yet. Add an agent to a chat, or share one, to make a room."]
    from zof_neutral_ui_sdk.terminal import _look

    width = min(32, max(len(_look.clean(row.title) or "Untitled") for row in rows))
    lines = []
    for row in rows:
        name = _look.fit(_look.clean(row.title) or "Untitled", width).ljust(width)
        agents = f"{row.agents} agent{'s' * (row.agents != 1)}"
        whose = "yours" if row.yours else "shared with you"
        lines.append(
            f"{name}  {agents:<9}  {whose:<15}  {_ago(now - row.updated_at):>4}  {row.id}"
        )
    return lines


def _ago(seconds: float) -> str:
    seconds = max(0.0, seconds)
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m")):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return "now"


def own_session_refusal(labels: dict[str, Any]) -> str | None:
    """An agent's own session in a room takes input only from its room, as on the web."""
    room = labels.get(_MEMBER_ROOM_LABEL) or labels.get(_SUB_AGENT_LABEL)
    if not room:
        return None
    return (
        "That is an agent's own session inside a room; type in the room instead: "
        f"zof-neutral room {room}"
    )


@click.command("room")
@click.argument("room", required=False, metavar="[ROOM]")
@click.option(
    "--server",
    default=None,
    help="Neutral server with the room. Defaults to the configured or running local server.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the list as JSON.")
@click.option(
    "--bring",
    is_flag=True,
    default=False,
    help="Bring this folder's Claude Code or Codex work into the room as a new agent.",
)
@click.option(
    "--from",
    "source",
    type=click.Choice(["claude", "codex"]),
    default=None,
    help="With --bring: which agent's session to bring.",
)
@click.option("--session", "session_id", default=None, help="With --bring: the session's ID.")
@click.option(
    "--brief-only",
    is_flag=True,
    default=False,
    help="With --bring: send only the brief, without the folder's files.",
)
@click.option(
    "--browser",
    is_flag=True,
    default=False,
    help="With --bring: review the brief and press Start in your browser, not here.",
)
@click.option(
    "--take",
    is_flag=True,
    default=False,
    help="Put the room's landed work in this checkout as a new local branch.",
)
@click.option("--agent", default=None, help="With --take: take this agent's current work instead.")
def room(
    room: str | None,
    server: str | None,
    as_json: bool,
    bring: bool,
    source: str | None,
    session_id: str | None,
    brief_only: bool,
    browser: bool,
    take: bool,
    agent: str | None,
) -> None:
    """List the rooms you can open, or open one by name or ID.

    \b
    Examples:
      zof-neutral room
      zof-neutral room "Checkout retry"
      zof-neutral room conv_abc123
      zof-neutral room "Checkout retry" --bring
      zof-neutral room "Checkout retry" --take --agent Codex
    """
    import time

    if not bring and (source or session_id or brief_only or browser):
        raise click.UsageError("--from, --session, --brief-only and --browser go with --bring.")
    if bring and room is None:
        raise click.UsageError("Name the room to bring work into.")
    if agent and not take:
        raise click.UsageError("--agent goes with --take.")
    if take and bring:
        raise click.UsageError("Use --bring or --take, not both.")
    if take and room is None:
        raise click.UsageError("Name the room to take work from.")
    if session_id and not source:
        raise click.UsageError("--session needs --from claude or --from codex.")

    from zof_neutral import cli as _cli

    base_url = _cli._resolve_attach_server(server, _cli._load_effective_config().get("server"))
    if base_url is None:
        raise _Stop(
            "No Neutral server to ask. Start one with `zof-neutral start`, or pass --server <url>."
        )
    rows = _list_rooms(base_url)
    if room is None:
        if as_json:
            click.echo(json.dumps({"schema": 1, "rooms": [row.__dict__ for row in rows]}))
            return
        for line in room_lines(rows, time.time()):
            click.echo(line)
        if rows and sys.stdout.isatty():
            click.echo("\nOpen one with: zof-neutral room <name or ID>", err=True)
        return
    chosen = choose_room(rows, room)
    room_id = chosen.id if isinstance(chosen, RoomRow) else room.strip()
    session = _get(base_url, f"/v1/sessions/{room_id}")
    if session is None:
        raise _Stop(chosen if isinstance(chosen, str) else "Room not found.")
    labels = session.get("labels") if isinstance(session.get("labels"), dict) else {}
    refusal = own_session_refusal(labels)
    if refusal is not None:
        raise _Stop(refusal)
    if isinstance(chosen, RoomRow):
        in_room = True
    else:
        in_room = is_room(session, _me(base_url))
    if take:
        from zof_neutral.room_take_cli import take as take_home

        if not in_room:
            raise _Stop("That chat isn't a room.")
        title = session.get("title") if isinstance(session.get("title"), str) else ""
        take_home(base_url, room_id, title or "the room", agent=agent)
        return
    if bring:
        from zof_neutral.room_bring_cli import bring as bring_in

        if not in_room:
            raise _Stop("That chat isn't a room. Add an agent to it first.")
        title = session.get("title") if isinstance(session.get("title"), str) else "the room"
        bring_in(
            base_url,
            room_id,
            title or "the room",
            source=source,
            session_id=session_id,
            brief_only=brief_only,
            browser=browser,
        )
        return
    from zof_neutral.chat import run_attach

    # Only a room skips a native harness's own terminal; a plain chat opens as attach does.
    run_attach(
        base_url=base_url,
        conversation_id=room_id,
        auto_open_conversation=False,
        resume_parts=["zof-neutral", "room", room_id, "--server", base_url],
        room_view=in_room,
    )


def _get(base_url: str, path: str, params: dict[str, str | int] | None = None) -> Any:
    """One read through the CLI's signed-in client; ``None`` when it isn't there for you."""
    from zof_neutral import cli as _cli
    from zof_neutral.util.server_url import display_server_url

    # custom-lint: disable-next=session-list-visibility -- callers listing sessions pass it
    result = _cli._host_http_json(base_url=base_url, method="GET", path=path, params=params)
    if result.status_code == 0:
        raise _stop(
            f"Couldn't reach {display_server_url(base_url)}. Check that the server is running.",
            UNREACHABLE,
        )
    if result.status_code == 401:
        raise _stop("Sign in first: zof-neutral login", SIGN_IN)
    if result.status_code != 200:
        return None
    return result.body


def _list_rooms(base_url: str) -> list[RoomRow]:
    me = _me(base_url)
    page = _get(
        base_url,
        "/v1/sessions",
        params={"limit": _LIST_LIMIT, "sort_by": "updated_at", "visibility": "all"},
    )
    if not isinstance(page, dict):
        raise _Stop("The server didn't list your chats. Try again in a moment.")
    return rooms_from_sessions(page.get("data") or [], me)


def _me(base_url: str) -> str | None:
    from zof_neutral.repl._room import me_id

    return me_id(_get(base_url, "/v1/me"))
