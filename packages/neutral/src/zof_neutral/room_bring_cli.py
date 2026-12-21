"""``zof-neutral room ROOM --bring``: bring this folder's Claude Code or Codex work into a room.

The server reads the session from this computer and builds the brief; the person reads it and
says yes before anything starts. This folder and the session are never changed.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

_HARNESS = {"claude": "claude-native", "codex": "codex-native"}
_NAMES = {"claude": "Claude Code", "codex": "Codex"}
_RECENT = 20
# The room command's exit codes (docs: needs a person, sign in, refused, unreachable).
NEEDS_PERSON, SIGN_IN, REFUSED, UNREACHABLE = 3, 4, 5, 6


@dataclass(frozen=True)
class LocalPick:
    source: str
    session_id: str
    workspace: str | None


class _NeedsPerson(click.ClickException):
    exit_code = NEEDS_PERSON


class _SignIn(click.ClickException):
    exit_code = SIGN_IN


class _Refused(click.ClickException):
    exit_code = REFUSED


class _Unreachable(click.ClickException):
    exit_code = UNREACHABLE


_STOPS: dict[int, type[click.ClickException]] = {
    NEEDS_PERSON: _NeedsPerson,
    SIGN_IN: _SignIn,
    REFUSED: _Refused,
    UNREACHABLE: _Unreachable,
}


def _stop(message: str, code: int) -> click.ClickException:
    return _STOPS.get(code, click.ClickException)(message)


def newest_here(picks: list[LocalPick], here: Path) -> LocalPick | None:
    """The newest session whose folder is *here* or holds it; *picks* are newest first."""
    for pick in picks:
        if pick.workspace is None:
            continue
        folder = Path(pick.workspace)
        if here == folder or folder in here.parents:
            return pick
    return None


def _recent_picks(sources: tuple[str, ...]) -> list[LocalPick]:
    """This computer's recent sessions of *sources*, newest first, with their folders."""
    from zof_neutral.session_import.local import (
        SessionImportNotFoundError,
        list_recent_sessions_across_harnesses,
        load_local_session,
    )

    picks: list[LocalPick] = []
    for source, session_id in list_recent_sessions_across_harnesses(limit=_RECENT):
        if source not in sources:
            continue
        try:
            loaded = load_local_session(source, session_id)
        except (SessionImportNotFoundError, OSError, ValueError, TypeError):
            # One unreadable transcript never hides the others.
            continue
        workspace = str(Path(loaded.workspace).resolve()) if loaded.workspace else None
        picks.append(LocalPick(source, session_id, workspace))
    return picks


def _at_terminal() -> bool:
    return sys.stdin.isatty()


def _message(body: Any) -> str | None:
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    detail = body.get("detail") if isinstance(body, dict) else None
    return detail if isinstance(detail, str) else None


def _post(base_url: str, path: str, body: dict[str, Any]) -> Any:
    from zof_neutral import cli as _cli
    from zof_neutral.util.server_url import display_server_url

    result = _cli._host_http_json(
        base_url=base_url, method="POST", path=path, json_body=body, timeout_s=180.0
    )
    if result.status_code == 0:
        raise _stop(f"Couldn't reach {display_server_url(base_url)}.", UNREACHABLE)
    if result.status_code == 401:
        raise _stop("Sign in first: zof-neutral login", SIGN_IN)
    if result.status_code >= 400:
        said = _message(result.body) or "The server refused to bring this work in."
        code = REFUSED if result.status_code in (400, 403, 404, 409, 422) else 1
        raise _stop(said, code)
    return result.body


def bring(
    base_url: str,
    room_id: str,
    title: str,
    *,
    source: str | None,
    session_id: str | None,
    brief_only: bool,
) -> None:
    """Preview the brief, ask the person, then start the room agent on this folder's work."""
    from zof_neutral import cli as _cli

    host_id = _cli._load_existing_host_id()
    if host_id is None:
        raise _stop(
            "This computer isn't set up for Neutral yet. Start it with `zof-neutral start`.",
            UNREACHABLE,
        )
    if session_id is not None and source is not None:
        pick = LocalPick(source, session_id, None)
    else:
        sources = (source,) if source else tuple(_HARNESS)
        found = newest_here(_recent_picks(sources), Path.cwd().resolve())
        if found is None:
            raise click.ClickException(
                "No Claude Code or Codex session worked in this folder on this computer. "
                "Pass --session ID to pick one."
            )
        pick = found
    chosen = {"host_id": host_id, "source": pick.source, "session_id": pick.session_id}
    draft = _post(base_url, f"/v1/sessions/{room_id}/bring-in/preview", chosen)
    brief = draft.get("brief") if isinstance(draft, dict) else None
    if not isinstance(brief, str):
        raise click.ClickException("The server sent no brief. Nothing was started.")
    click.echo(brief)
    click.echo(
        f"\n{draft.get('chars', len(brief)):,} characters · about {draft.get('tokens', 0):,} "
        "tokens",
        err=True,
    )
    held = draft.get("withheld")
    withheld = [path for path in held if isinstance(path, str)] if isinstance(held, list) else []
    if withheld and not brief_only:
        click.echo(f"Not brought in (looks like secrets): {', '.join(withheld)}", err=True)
    reason = draft.get("brief_only_reason")
    if draft.get("same_repo") is not True and not brief_only:
        raise _stop(f"{reason or 'Only the brief can come in.'} Add --brief-only.", REFUSED)
    if not _at_terminal():
        raise _stop(
            "Bringing work in needs a person at a terminal: run this again in a terminal.",
            NEEDS_PERSON,
        )
    kind = _NAMES.get(pick.source, pick.source)
    what = "this brief" if brief_only else f"this {kind} work and its brief"
    if not click.confirm(f"Start a room agent in {title} with {what}?", err=True):
        raise click.ClickException("Nothing was started.")
    agent = _post(
        base_url,
        f"/v1/sessions/{room_id}/bring-in",
        {
            **chosen,
            "harness": _HARNESS.get(pick.source, "claude-native"),
            "brief": brief,
            # The copy must match what was shown; the server refuses if the folder changed.
            "tree": draft.get("tree") if not brief_only else None,
            "brief_only": brief_only,
        },
    )
    name = agent.get("name") if isinstance(agent, dict) else None
    click.echo(f"✓ {name or 'The agent'} joined {title} with your work.")
    click.echo("  Your folder and your session are unchanged.")
