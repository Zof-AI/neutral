"""What changed in a chat: the changed files, and one file's change with line numbers.

Rendering is pure; the two fetches are the only I/O, reading what the web's Changes tab reads.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from rich.console import Group, RenderableType
from rich.text import Text
from zof_neutral_ui_sdk.terminal._linkify import visible_controls

ENVIRONMENT = "default"
# Longer changes stop here and say how much is left, so the view stays quick.
MAX_DIFF_LINES = 2000
# Bigger files aren't diffed here: comparing them could stall the chat.
MAX_DIFF_CHARS = 1_000_000
MAX_DIFF_INPUT_LINES = 20_000


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str
    added: int | None
    removed: int | None


def parse_changes(body: Any) -> list[ChangedFile]:
    """The ``/changes`` reply as files; entries without a path are skipped."""
    rows = body.get("data") if isinstance(body, dict) else None
    files = []
    for raw in rows if isinstance(rows, list) else []:
        if not isinstance(raw, dict) or not isinstance(raw.get("path"), str):
            continue
        status = (
            raw.get("status")
            if raw.get("status") in ("created", "modified", "deleted")
            else "modified"
        )
        added = raw.get("lines_added") if isinstance(raw.get("lines_added"), int) else None
        removed = raw.get("lines_removed") if isinstance(raw.get("lines_removed"), int) else None
        files.append(ChangedFile(raw["path"], status, added, removed))
    return files


def file_label(f: ChangedFile) -> str:
    """A sidebar row: ``api/payments.ts  +4 -2``, or ``new``/``deleted`` without counts."""
    name = visible_controls(f.path, one_line=True)
    if f.added is not None and f.removed is not None:
        return f"{name}  +{f.added} -{f.removed}"
    return f"{name}  {'new' if f.status == 'created' else f.status}"


def _is_binary(text: str | None) -> bool:
    return text is not None and "\x00" in text[:8000]


def render_diff(
    path: str, before: str | None, after: str | None, *, good: str, bad: str, muted: str
) -> RenderableType:
    """One file's change: a summary line, then numbered ``+``/``-`` lines in coloured text only."""
    name = visible_controls(path, one_line=True)
    if _is_binary(before) or _is_binary(after):
        return Text(f"{name}  binary\n\nA binary file. Open it on the web to see it.", style=muted)
    if len(before or "") + len(after or "") > MAX_DIFF_CHARS:
        return Text(
            f"{name}  too large\n\nToo large to show here. Open it on the web.", style=muted
        )
    old = (before or "").splitlines()
    new = (after or "").splitlines()
    if len(old) + len(new) > MAX_DIFF_INPUT_LINES:
        return Text(
            f"{name}  too large\n\nToo large to show here. Open it on the web.", style=muted
        )
    rows: list[Text] = []
    added = removed = 0
    for group in difflib.SequenceMatcher(None, old, new, autojunk=False).get_grouped_opcodes(3):
        if rows:
            rows.append(Text("    ⋮", style=muted))
        for tag, i1, i2, j1, j2 in group:
            if tag == "equal":
                for k in range(i2 - i1):
                    rows.append(_row(j1 + k + 1, " ", new[j1 + k], "", muted))
                continue
            for k in range(i1, i2):
                removed += 1
                rows.append(_row(k + 1, "-", old[k], bad, muted))
            for k in range(j1, j2):
                added += 1
                rows.append(_row(k + 1, "+", new[k], good, muted))
    word = "new" if before is None else "deleted" if after is None else "changed"
    head = Text(name, style="bold")
    head.append(
        f"  {word} · Added {added} line{'s' * (added != 1)}, removed {removed}", style=muted
    )
    if not rows:
        return Group(head, Text(""), Text("No line changes.", style=muted))
    more = len(rows) - MAX_DIFF_LINES
    shown = rows[:MAX_DIFF_LINES]
    if more > 0:
        shown.append(
            Text(f"{more} more lines. Open the file on the web to see all of it.", style=muted)
        )
    return Group(head, Text(""), *shown)


def _row(number: int, mark: str, line: str, style: str, muted: str) -> Text:
    row = Text(f"{number:>5} ", style=muted)
    row.append(f"{mark} ", style=style or muted)
    row.append(visible_controls(line), style=style)
    return row


def no_changes() -> Text:
    return Text("Nothing has changed in this chat yet.")


def cannot_load(reason: str) -> Text:
    return Text(
        "Couldn't load the changes: "
        + visible_controls(reason, one_line=True)
        + "\nTry /changes again."
    )


async def fetch_changes(client: Any, session_id: str) -> list[ChangedFile] | str:
    """The changed files, or a sentence saying why they can't be shown."""
    import httpx

    url = (
        f"{client._base_url}/v1/sessions/{quote(session_id, safe='')}"
        f"/resources/environments/{ENVIRONMENT}/changes"
    )
    try:
        resp = await client._http.get(url, timeout=httpx.Timeout(15.0))
    except Exception:  # noqa: BLE001 — the view says what happened instead of crashing the chat
        return "the server didn't answer"
    if resp.status_code == 404:
        return []
    if resp.status_code != 200:
        return _reason(resp)
    try:
        return parse_changes(resp.json())
    except ValueError:
        return "the server sent something unreadable"


async def fetch_diff(
    client: Any, session_id: str, path: str
) -> tuple[str | None, str | None] | str:
    """One file's before and after, or a sentence saying why not."""
    import httpx

    encoded = "/".join(quote(part, safe="") for part in path.split("/"))
    url = (
        f"{client._base_url}/v1/sessions/{quote(session_id, safe='')}"
        f"/resources/environments/{ENVIRONMENT}/diff/{encoded}"
    )
    try:
        resp = await client._http.get(url, timeout=httpx.Timeout(15.0))
    except Exception:  # noqa: BLE001 — shown as a sentence in the view
        return "the server didn't answer"
    if resp.status_code != 200:
        return _reason(resp)
    try:
        body = resp.json()
    except ValueError:
        return "the server sent something unreadable"
    if not isinstance(body, dict):
        return "the server sent something unreadable"
    before, after = body.get("before"), body.get("after")
    return (
        before if isinstance(before, str) else None,
        after if isinstance(after, str) else None,
    )


def _reason(resp: Any) -> str:
    try:
        message = resp.json().get("error", {}).get("message")
    except Exception:  # noqa: BLE001 — any unreadable body falls back to the status
        message = None
    return (
        message
        if isinstance(message, str) and message
        else f"the server answered {resp.status_code}"
    )
