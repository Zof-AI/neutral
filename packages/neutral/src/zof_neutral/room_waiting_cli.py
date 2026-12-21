"""``zof-neutral waiting``: what in your rooms and chats waits for you, with where to answer.

It reads the routes the web uses and decides nothing: prompts and requests are answered on
their page, since only a signed-in browser may decide a teammate's request.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any, Literal

import click

from zof_neutral.repl._room import waiting_requests
from zof_neutral.room_bring_cli import _Stop
from zof_neutral.room_cli import (
    _MEMBER_ROOM_LABEL,
    _SUB_AGENT_LABEL,
    _get,
    _me,
    rooms_from_sessions,
)

# Requests expire in a day, so only recently active rooms can hold one; this caps the reads.
_MAX_ROOMS_ASKED = 25
_LIST_LIMIT = 200


@dataclass(frozen=True)
class Waiting:
    kind: Literal["approval", "request"]
    # The page to answer on: the agent's own session for a prompt, the room for a request.
    session_id: str
    room: str
    agent: str
    asker: str | None
    count: int


def _labels(item: dict[str, Any]) -> dict[str, Any]:
    labels = item.get("labels")
    return labels if isinstance(labels, dict) else {}


def waiting_from(
    items: list[Any], requests_by_room: dict[str, Any], me: str | None
) -> list[Waiting]:
    """Prompts in *items* (a ``GET /v1/sessions`` page) and each room's ``GET /requests`` body."""
    titles = {
        item["id"]: str(item.get("title") or "").strip()
        for item in items
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    rows: list[Waiting] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        count = item.get("pending_elicitations_count")
        # bool is an int; a damaged count reads as nothing waiting.
        if not isinstance(count, int) or isinstance(count, bool) or count <= 0:
            continue
        # Shared sessions are listed too; their prompts wait for their owner, as in the room view.
        owner = item.get("owner")
        if owner is not None and owner != me:
            continue
        labels = _labels(item)
        room_id = labels.get(_MEMBER_ROOM_LABEL) or labels.get(_SUB_AGENT_LABEL)
        own = titles[item["id"]] or "Untitled"
        room = titles.get(room_id, "") if isinstance(room_id, str) else ""
        rows.append(Waiting("approval", item["id"], room or own, own, None, count))
    for room in rooms_from_sessions(items, me):
        for asked in waiting_requests(requests_by_room.get(room.id)):
            title = room.title or "Untitled"
            rows.append(Waiting("request", room.id, title, asked.agent_name, asked.from_name, 1))
    return rows


def waiting_lines(rows: list[Waiting], link: dict[str, str]) -> list[str]:
    """One line per wait, saying who, where and the page to answer on."""
    if not rows:
        return ["Nothing is waiting for you."]
    from zof_neutral_ui_sdk.terminal import _look

    lines = []
    for row in rows:
        room, agent = _look.clean(row.room), _look.clean(row.agent)
        if row.kind == "approval":
            said = f"{room}: {agent} waits for your OK ({row.count})"
        else:
            asker = _look.clean(row.asker or "A teammate")
            said = f"{room}: {asker} asked {agent} something; decide in your browser"
        lines.append(f"{said}  {link[row.session_id]}")
    return lines


@click.command("waiting")
@click.option(
    "--server",
    default=None,
    help="Neutral server to ask. Defaults to the configured or running local server.",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the list as JSON.")
def waiting(server: str | None, as_json: bool) -> None:
    """What waits for you: agents asking for your OK, and teammates' requests to your agents.

    \b
    Examples:
      zof-neutral waiting
      zof-neutral waiting --json
    """
    from zof_neutral import cli as _cli
    from zof_neutral.conversation_browser import conversation_url

    base_url = _cli._resolve_attach_server(server, _cli._load_effective_config().get("server"))
    if base_url is None:
        raise _Stop(
            "No Neutral server to ask. Start one with `zof-neutral start`, or pass --server <url>."
        )
    me = _me(base_url)
    page = _get(
        base_url,
        "/v1/sessions",
        params={"limit": _LIST_LIMIT, "sort_by": "updated_at", "visibility": "all"},
    )
    if not isinstance(page, dict):
        raise _Stop("The server didn't list your chats. Try again in a moment.")
    items = page.get("data") or []
    rooms = rooms_from_sessions(items, me)[:_MAX_ROOMS_ASKED]
    asked = {room.id: _get(base_url, f"/v1/sessions/{room.id}/requests") for room in rooms}
    rows = waiting_from(items, asked, me)
    link = {row.session_id: conversation_url(base_url, row.session_id) for row in rows}
    if as_json:
        body = {
            "schema": 1,
            "total": sum(row.count for row in rows),
            "waiting": [{**asdict(row), "link": link[row.session_id]} for row in rows],
        }
        click.echo(json.dumps(body))
        return
    for line in waiting_lines(rows, link):
        click.echo(line)
