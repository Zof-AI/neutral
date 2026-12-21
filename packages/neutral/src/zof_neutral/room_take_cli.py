"""``zof-neutral room ROOM --take``: put a room's work in this checkout as a new local branch.

The room's computer sends one commit on a commit this checkout already has. Only a new branch
is made: the current branch, the index, the working tree and uncommitted work never change.
"""

from __future__ import annotations

import base64
import binascii
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import click

from zof_neutral import room_bring_cli
from zof_neutral.room_bring_cli import (
    NEEDS_PERSON,
    REFUSED,
    SIGN_IN,
    _message,
    _Stop,
    _stop,
    _Unreachable,
)
from zof_neutral.runner.neutral_room_secrets import looks_secret

MAX_HAVE = 64
_SHA = re.compile(r"[0-9a-f]{40}")
_NOT_CHECKOUT = "Run --take inside a Git checkout of the room's repository."
_STATUS_WIDTH = 9
_SHOWN = 40
_STATUS = {"A": "added", "D": "deleted"}


@dataclass(frozen=True)
class _Git:
    code: int
    out: str
    err: str


def _git(top: Path, *args: str) -> _Git:
    try:
        # No hook, pager or fsmonitor of this folder runs for these reads.
        done = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=top,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _Stop("Git couldn't run in this folder.") from exc
    return _Git(done.returncode, done.stdout.strip(), done.stderr.strip())


def checkout_top(here: Path) -> Path:
    found = _git(here, "rev-parse", "--show-toplevel")
    if found.code != 0 or not found.out:
        raise _stop(_NOT_CHECKOUT, REFUSED)
    return Path(found.out)


def have_commits(top: Path) -> list[str]:
    """HEAD, then the newest local and remote-tracking branches: what the room may build on."""
    head = _git(top, "rev-parse", "--verify", "--quiet", "HEAD^{commit}").out
    listed = _git(
        top,
        "for-each-ref",
        "--sort=-committerdate",
        f"--count={MAX_HAVE * 2}",
        "--format=%(objectname)",
        "refs/heads",
        "refs/remotes",
    ).out
    found = [sha for sha in [head, *listed.split()] if _SHA.fullmatch(sha)]
    have = list(dict.fromkeys(found))[:MAX_HAVE]
    if not have:
        raise _stop("This checkout has no commits yet, so nothing can build on it.", REFUSED)
    return have


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")[:40].strip("-") or "room"


def branch_name(top: Path, title: str, agent: str | None, commit: str) -> tuple[str, bool]:
    """The branch for *commit*, numbered if taken, and whether it already holds those files."""
    stem = f"neutral/{_slug(title)}" + (f"-{_slug(agent)}" if agent else "")
    tree = _git(top, "rev-parse", f"{commit}^{{tree}}").out
    for number in range(1, 100):
        name = stem if number == 1 else f"{stem}-{number}"
        held = _git(top, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}^{{tree}}")
        if held.code != 0:
            return name, False
        if held.out == tree:
            # Taken before and unchanged since: no second branch with the same files.
            return name, True
    raise _stop("Too many branches from this room already. Delete some first.", REFUSED)


def unpack(top: Path, bundle: bytes, commit: str, base: str) -> list[tuple[str, str]]:
    """Put the bundle's objects in this repository (no ref, no checkout); what it changes."""
    with tempfile.TemporaryDirectory(prefix="neutral-take-") as scratch:
        path = Path(scratch) / "work.bundle"
        path.write_bytes(bundle)
        if _git(top, "bundle", "verify", "-q", str(path)).code != 0:
            raise _stop(
                "This checkout is missing the commit the room's work starts from. "
                "Run git fetch, then try again.",
                REFUSED,
            )
        if _git(top, "bundle", "unbundle", str(path)).code != 0:
            raise _Stop("Git couldn't read the room's work.")
    parent = _git(top, "rev-parse", "--verify", "--quiet", f"{commit}^1")
    if parent.code != 0 or parent.out != base:
        raise _Stop("The room's work didn't arrive as expected. Nothing was changed.")
    names = _git(top, "diff", "--name-status", "--no-renames", "-z", base, commit)
    if names.code != 0:
        raise _Stop("Git couldn't read the room's work.")
    parts = [part for part in names.out.split("\0") if part]
    changed = [
        (_STATUS.get(status[:1], "modified"), path)
        for status, path in zip(parts[::2], parts[1::2], strict=False)
    ]
    secret = [path for _, path in changed if looks_secret(path)]
    if secret:
        # The room's computer leaves these out; a copy that still has one is never used.
        raise _Stop(f"The room's work held files that look like secrets: {', '.join(secret)}.")
    return changed


def _ask(base_url: str, room_id: str, agent: str | None, have: list[str]) -> dict[str, Any]:
    from zof_neutral import cli as _cli
    from zof_neutral.util.server_url import display_server_url

    result = _cli._host_http_json(
        base_url=base_url,
        method="POST",
        path=f"/v1/sessions/{room_id}/take",
        json_body={"have": have, **({"agent": agent} if agent else {})},
        timeout_s=180.0,
    )
    if result.status_code == 0:
        raise _Unreachable(f"Couldn't reach {display_server_url(base_url)}.")
    if result.status_code == 401:
        raise _stop("Sign in first: zof-neutral login", SIGN_IN)
    if result.status_code != 200 or not isinstance(result.body, dict):
        said = _message(result.body) or "The server couldn't send the room's work."
        code = REFUSED if result.status_code in (400, 403, 404, 409, 422) else 1
        raise _stop(said, code)
    return result.body


def take(base_url: str, room_id: str, title: str, *, agent: str | None) -> None:
    """Fetch the room's work, show it, and on yes make a new branch with it."""
    top = checkout_top(Path.cwd())
    taken = _ask(base_url, room_id, agent, have_commits(top))
    withheld = [path for path in taken.get("withheld") or [] if isinstance(path, str)]
    commit, base = taken.get("commit"), taken.get("base")
    whose = f"{taken.get('name') or agent}'s work" if agent else "The landed work"
    if commit is None:
        if withheld:
            click.echo(f"{whose} only changes files that look like secrets: nothing to take.")
        else:
            click.echo(f"{whose} in {title} is already in this checkout.")
        return
    raw = taken.get("bundle")
    if not (isinstance(commit, str) and _SHA.fullmatch(commit)) or not isinstance(raw, str):
        raise _Stop("The server sent no work. Nothing was changed.")
    if not (isinstance(base, str) and _SHA.fullmatch(base)):
        raise _Stop("The server sent no work. Nothing was changed.")
    try:
        bundle = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise _Stop("The room's work didn't arrive as expected. Nothing was changed.") from exc
    changed = unpack(top, bundle, commit, base)
    key = taken.get("agent")
    branch, held = branch_name(top, title, key if agent and isinstance(key, str) else None, commit)
    if held:
        click.echo(f"{whose} from {title} is already on {branch}. Keep going: git switch {branch}")
        return
    on = _git(top, "log", "-1", "--format=%h %s", base).out
    count = len(changed)
    click.echo(f"{whose} from {title}: {count} file{'s' * (count != 1)}, on {on}")
    for status, path in changed[:_SHOWN]:
        click.echo(f"  {status:<{_STATUS_WIDTH}} {path}")
    if count > _SHOWN:
        click.echo(f"  and {count - _SHOWN} more")
    if withheld:
        click.echo(f"Left out (looks like secrets): {', '.join(withheld)}", err=True)
    click.echo(
        f"It goes on a new branch, {branch}. Your current branch and uncommitted work stay "
        "as they are.",
        err=True,
    )
    if not room_bring_cli._at_terminal():
        raise _stop(
            "Taking work home needs a person at a terminal: run this again in a terminal.",
            NEEDS_PERSON,
        )
    if not click.confirm(f"Create {branch}?", err=True):
        raise _Stop("Nothing was changed.")
    made = _git(top, "branch", "--no-track", branch, commit)
    if made.code != 0:
        raise _Stop(f"Git couldn't make {branch}. Nothing else was changed.")
    click.echo(f"✓ {branch} has the room's work.")
    click.echo(f"  Keep going: git switch {branch}")
