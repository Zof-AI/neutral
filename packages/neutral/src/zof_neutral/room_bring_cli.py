"""``zof-neutral room ROOM --bring``: bring this folder's Claude Code or Codex work into a room.

The server reads the session from this computer and builds the brief; the person reads it and
says yes before anything starts. On a server with sign-in only a signed-in browser may say yes,
so the room opens there with the bring-in to review. This folder and the session never change.
"""

from __future__ import annotations

import contextlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from zof_neutral.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

_HARNESS = {"claude": "claude-native", "codex": "codex-native"}
_NAMES = {"claude": "Claude Code", "codex": "Codex"}
_RECENT = 20
_CHOICES = 5
_TITLE_CHARS = 60
_SESSION_PAGE = 1000
_FOLDER_CHANGED = "folder_changed"
# The room command's exit codes (docs: needs a person, sign in, refused, unreachable).
NEEDS_PERSON, SIGN_IN, REFUSED, UNREACHABLE = 3, 4, 5, 6


@dataclass(frozen=True)
class LocalPick:
    source: str
    session_id: str
    workspace: str | None
    title: str | None = None


class _Stop(click.ClickException):
    """A refusal that already says why; stopping hosts can't fix it, so no hint is added."""


setattr(_Stop, SUPPRESS_RECOVERY_HINT_ATTR, True)


class _NeedsPerson(_Stop):
    exit_code = NEEDS_PERSON


class _SignIn(_Stop):
    exit_code = SIGN_IN


class _Refused(_Stop):
    exit_code = REFUSED


class _Unreachable(_Stop):
    exit_code = UNREACHABLE


class _Changed(_Refused):
    """The folder changed since its preview; the person reviews the new listing."""


class _Invalid(_Refused):
    """The server couldn't read the request, as an older one can't read a newer field."""


_STOPS: dict[int, type[click.ClickException]] = {
    NEEDS_PERSON: _NeedsPerson,
    SIGN_IN: _SignIn,
    REFUSED: _Refused,
    UNREACHABLE: _Unreachable,
}


def _stop(message: str, code: int) -> click.ClickException:
    return _STOPS.get(code, _Stop)(message)


def sessions_here(picks: list[LocalPick], here: Path) -> list[LocalPick]:
    """The sessions whose folder is *here* or holds it, newest first as *picks* are."""
    found = []
    for pick in picks:
        if pick.workspace is None:
            continue
        folder = Path(pick.workspace)
        if here == folder or folder in here.parents:
            found.append(pick)
    return found


def neutral_run_ids(items: list[Any]) -> set[str]:
    """Claude Code and Codex sessions Neutral itself ran, such as a room's agents.

    An imported session is the person's own, so it isn't one of them.
    """
    from zof_neutral.session_import.models import IMPORT_SOURCE_LABEL_KEY

    ids = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        external = item.get("external_session_id")
        labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
        if isinstance(external, str) and external and IMPORT_SOURCE_LABEL_KEY not in labels:
            ids.add(external)
    return ids


def choose_pick(here: list[LocalPick], neutral: set[str] | None) -> LocalPick | str:
    """The person's newest session in this folder; else what to say, with the choices.

    *neutral* is the sessions Neutral ran, or ``None`` when the server couldn't say, in
    which case a single session is still clear but several are listed, never guessed.
    """
    if not here:
        return (
            "No Claude Code or Codex session worked in this folder on this computer. "
            "Pass --from claude|codex --session ID to pick one."
        )
    own = here if neutral is None else [pick for pick in here if pick.session_id not in neutral]
    if own and (neutral is not None or len(own) == 1):
        return own[0]
    if not own:
        lead = "Every session in this folder was started by Neutral for a room's agent."
    else:
        lead = "Neutral couldn't check which sessions here are its own room agents."
    return f"{lead} Pick yours:\n" + "\n".join(choice_lines(own or here))


def choice_lines(picks: list[LocalPick]) -> list[str]:
    """One ready-to-run option per session, newest first."""
    lines = []
    for pick in picks[:_CHOICES]:
        title = f"  {_short(pick.title)}" if pick.title else ""
        lines.append(f"  --from {pick.source} --session {pick.session_id}{title}")
    return lines


def _short(text: str) -> str:
    line = " ".join(text.split())
    return line if len(line) <= _TITLE_CHARS else line[: _TITLE_CHARS - 1] + "…"


def _recent_picks(sources: tuple[str, ...]) -> list[LocalPick]:
    """This computer's recent sessions of *sources*, newest first, with their folders."""
    from zof_neutral.session_import.local import (
        SessionImportNotFoundError,
        list_recent_sessions_across_harnesses,
        load_local_session,
    )

    picks: list[LocalPick] = []
    # A person's own `codex exec` run counts too; only Codex's sub-agent threads stay out.
    recent = list_recent_sessions_across_harnesses(limit=_RECENT, include_exec=True)
    for source, session_id in recent:
        if source not in sources:
            continue
        try:
            loaded = load_local_session(source, session_id)
        except (SessionImportNotFoundError, OSError, ValueError, TypeError):
            # One unreadable transcript never hides the others.
            continue
        workspace = str(Path(loaded.workspace).resolve()) if loaded.workspace else None
        picks.append(LocalPick(source, session_id, workspace, loaded.native_title))
    return picks


def _neutral_runs(base_url: str) -> set[str] | None:
    """The sessions the server ran itself, or ``None`` when it couldn't say."""
    from zof_neutral import cli as _cli

    # custom-lint: disable-next=session-list-visibility -- every session the person can see
    result = _cli._host_http_json(
        base_url=base_url,
        method="GET",
        path="/v1/sessions",
        params={"limit": _SESSION_PAGE, "visibility": "all", "kind": "any"},
    )
    page = result.body if result.status_code == 200 and isinstance(result.body, dict) else None
    items = page.get("data") if page is not None else None
    return neutral_run_ids(items) if isinstance(items, list) else None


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
        error = result.body.get("error") if isinstance(result.body, dict) else None
        if isinstance(error, dict) and error.get("code") == _FOLDER_CHANGED:
            raise _Changed(said)
        if result.status_code == 422:
            raise _Invalid(said)
        code = REFUSED if result.status_code in (400, 403, 404, 409) else 1
        raise _stop(said, code)
    return result.body


def _needs_browser(base_url: str) -> bool:
    """Whether people sign in on this server, so only their signed-in browser may say yes."""
    from zof_neutral import cli as _cli

    result = _cli._host_http_json(base_url=base_url, method="GET", path="/v1/info")
    info = result.body if result.status_code == 200 and isinstance(result.body, dict) else {}
    return info.get("accounts_enabled") is True or bool(info.get("login_url"))


def bring_in_page(
    base_url: str, room_id: str, pick: LocalPick, host_id: str, brief_only: bool
) -> str:
    """The room's web page, opening the review of this bring-in; it names no secret."""
    from urllib.parse import urlencode, urlsplit, urlunsplit

    from zof_neutral.conversation_browser import conversation_url

    parts = urlsplit(conversation_url(base_url, room_id))
    asked = urlencode(
        {
            "bring": pick.source,
            "session": pick.session_id,
            "host": host_id,
            **({"brief_only": "1"} if brief_only else {}),
        }
    )
    query = f"{parts.query}&{asked}" if parts.query else asked
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _open_in_browser(url: str) -> None:
    from zof_neutral.conversation_browser import open_conversation_url

    # The link is printed too, so the person can open it themselves.
    with contextlib.suppress(OSError):
        open_conversation_url(url)


def bring(
    base_url: str,
    room_id: str,
    title: str,
    *,
    source: str | None,
    session_id: str | None,
    brief_only: bool,
    browser: bool = False,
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
        here = sessions_here(_recent_picks(sources), Path.cwd().resolve())
        neutral = _neutral_runs(base_url) if here else set()
        chosen_pick = choose_pick(here, neutral)
        if isinstance(chosen_pick, str):
            raise _Stop(chosen_pick)
        pick = chosen_pick
        others = [
            other
            for other in here
            if other != pick and (neutral is None or other.session_id not in neutral)
        ]
        kind = _NAMES.get(pick.source, pick.source)
        click.echo(f"Bringing your {kind} session {pick.session_id}.", err=True)
        if others:
            click.echo("Not that one? Run again with one of:", err=True)
            for line in choice_lines(others):
                click.echo(line, err=True)
    signed_in_only = _needs_browser(base_url)
    if browser or signed_in_only or not _at_terminal():
        link = bring_in_page(base_url, room_id, pick, host_id, brief_only)
        _open_in_browser(link)
        click.echo(f"Review the brief and press Start in your browser: {link}")
        if signed_in_only and not browser:
            click.echo("Only your signed-in browser can bring work in on this server.", err=True)
        elif not browser:
            # A coding agent's shell can't answer yes; the person does, in the room.
            click.echo(
                "No terminal here to say yes in, so the review opened in your browser.", err=True
            )
        return
    chosen = {"host_id": host_id, "source": pick.source, "session_id": pick.session_id}
    while True:
        try:
            agent = _review_and_start(base_url, room_id, title, pick, chosen, brief_only)
            break
        except _Changed as changed:
            # Nothing was copied: show what the folder holds now and ask again.
            click.echo(f"{changed.message}\n", err=True)
    name = agent.get("name") if isinstance(agent, dict) else None
    click.echo(f"✓ {name or 'The agent'} joined {title} with your work.")
    click.echo("  Your folder and your session are unchanged.")


def _preview(base_url: str, room_id: str, chosen: dict[str, str], brief_only: bool) -> Any:
    path = f"/v1/sessions/{room_id}/bring-in/preview"
    if brief_only:
        try:
            # The brief then neither lists the files nor points to them.
            return _post(base_url, path, {**chosen, "brief_only": True})
        except _Invalid:
            pass  # An older server builds the brief as it always has.
    return _post(base_url, path, chosen)


def _review_and_start(
    base_url: str,
    room_id: str,
    title: str,
    pick: LocalPick,
    chosen: dict[str, str],
    brief_only: bool,
) -> Any:
    draft = _preview(base_url, room_id, chosen, brief_only)
    brief = draft.get("brief") if isinstance(draft, dict) else None
    if not isinstance(brief, str):
        raise _Stop("The server sent no brief. Nothing was started.")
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
            "Bringing work in needs a person at a terminal: run this again in a terminal, "
            "or add --browser to review it in your browser.",
            NEEDS_PERSON,
        )
    kind = _NAMES.get(pick.source, pick.source)
    what = "this brief" if brief_only else f"this {kind} work and its brief"
    if not click.confirm(f"Start a room agent in {title} with {what}?", err=True):
        raise _Stop("Nothing was started.")
    return _post(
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
