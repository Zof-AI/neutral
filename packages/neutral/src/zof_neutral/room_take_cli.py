"""``zof-neutral room ROOM --take``: put a room's work in this checkout as a new local branch.

The room's computer sends one commit on a commit this checkout already has. Only a new branch
is made: the current branch, the index, the working tree and uncommitted work never change.
"""

from __future__ import annotations

import base64
import binascii
import os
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
# HEAD's own history is what the room builds on; older commits are found through upstream.
_ANCESTRY = 32
_SHA = re.compile(r"[0-9a-f]{40}")
_BUNDLE_REF = re.compile(r"refs/[A-Za-z0-9._/-]+")
_NOT_CHECKOUT = "Run --take inside a Git checkout of the room's repository."
_STATUS_WIDTH = 9
_SHOWN = 40
_STATUS = {"A": "added", "D": "deleted"}


@dataclass(frozen=True)
class _Git:
    code: int
    out: str
    err: str


_SAFE = (
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "gc.auto=0",
    "-c",
    "maintenance.auto=false",
    "-c",
    "transfer.fsckObjects=true",
)


def _git(top: Path, *args: str, env: dict[str, str] | None = None) -> _Git:
    try:
        # No hook, pager, fsmonitor or gc of this folder runs, and fetched objects are checked.
        done = subprocess.run(
            ["git", *_SAFE, *args],
            cwd=top,
            env={**os.environ, **env} if env else None,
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
    """HEAD's recent history, then its upstream and the remote's default branch."""
    ancestry = _git(top, "rev-list", "--first-parent", f"--max-count={_ANCESTRY}", "HEAD").out
    tips = [
        _git(top, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}").out
        for name in ("@{upstream}", "refs/remotes/origin/HEAD")
    ]
    found = [sha for sha in [*ancestry.split(), *tips] if _SHA.fullmatch(sha)]
    have = list(dict.fromkeys(found))[:MAX_HAVE]
    if not have:
        raise _stop("This checkout has no commits yet, so nothing can build on it.", REFUSED)
    return have


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")[:40].strip("-") or "room"


def branch_name(top: Path, title: str, agent: str | None, tree: str) -> tuple[str, bool]:
    """The branch for the work, numbered if taken, and whether one already holds *tree*."""
    stem = f"neutral/{_slug(title)}" + (f"-{_slug(agent)}" if agent else "")
    for number in range(1, 100):
        name = stem if number == 1 else f"{stem}-{number}"
        held = _git(top, "rev-parse", "--verify", "--quiet", f"refs/heads/{name}^{{tree}}")
        if held.code != 0:
            return name, False
        if held.out == tree:
            # Taken before and unchanged since: no second branch with the same files.
            return name, True
    raise _stop("Too many branches from this room already. Delete some first.", REFUSED)


_MISSING_BASE = (
    "This checkout is missing the commit the room's work starts from. "
    "Run git fetch, then try again."
)
_GARBLED = "The room's work didn't arrive as expected. Nothing was changed."


def _bundle_ref(top: Path, path: Path, commit: str) -> str:
    if _git(top, "bundle", "verify", "-q", str(path)).code != 0:
        raise _stop(_MISSING_BASE, REFUSED)
    heads = _git(top, "bundle", "list-heads", str(path)).out.splitlines()
    refs = [line.split(" ", 1)[1] for line in heads if line.startswith(f"{commit} ")]
    if len(heads) != 1 or len(refs) != 1:
        raise _Stop(_GARBLED)
    ref = refs[0]
    # The name comes from the room's computer: never an option, a pattern or a refspec.
    if not _BUNDLE_REF.fullmatch(ref) or ".." in ref or "//" in ref or ref.endswith("/"):
        raise _Stop(_GARBLED)
    return ref


def _fetch(top: Path, path: Path, ref: str, env: dict[str, str] | None = None) -> None:
    # Objects only: no ref, no FETCH_HEAD, no checkout.
    # The refspec is only the checked name: no destination, no "+", and after "--".
    fetched = _git(
        top,
        "fetch",
        "--quiet",
        "--no-tags",
        "--no-write-fetch-head",
        "--",
        str(path),
        ref,
        env=env,
    )
    if fetched.code != 0:
        raise _Stop(_GARBLED)


def inspect(
    top: Path, path: Path, commit: str, base: str, aside: Path
) -> tuple[str, str, list[tuple[str, str]]]:
    """Read the bundle in a scratch object store beside this repository's: ref, tree, changes.

    Nothing is written to the repository; the work must be one commit whose only parent is *base*.
    """
    ref = _bundle_ref(top, path, commit)
    objects = _git(top, "rev-parse", "--path-format=absolute", "--git-path", "objects").out
    look = {"GIT_OBJECT_DIRECTORY": str(aside), "GIT_ALTERNATE_OBJECT_DIRECTORIES": objects}
    _fetch(top, path, ref, look)
    parents = _git(top, "rev-list", "--parents", "--max-count=1", commit, env=look).out
    # A merge, or any history beyond the one commit, could carry files nobody reviewed.
    if parents != f"{commit} {base}":
        raise _Stop(_GARBLED)
    tree = _git(top, "rev-parse", f"{commit}^{{tree}}", env=look).out
    names = _git(top, "diff", "--name-status", "--no-renames", "-z", base, commit, env=look)
    if names.code != 0 or not _SHA.fullmatch(tree):
        raise _Stop("Git couldn't read the room's work.")
    parts = [part for part in names.out.split("\0") if part]
    changed = [
        (_STATUS.get(status[:1], "modified"), name)
        for status, name in zip(parts[::2], parts[1::2], strict=False)
    ]
    secret = [name for _, name in changed if looks_secret(name)]
    if secret:
        # The room's computer leaves these out; a copy that still has one is never used.
        raise _Stop(f"The room's work held files that look like secrets: {', '.join(secret)}.")
    return ref, tree, changed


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
    with tempfile.TemporaryDirectory(prefix="neutral-take-") as scratch:
        path = Path(scratch) / "work.bundle"
        path.write_bytes(bundle)
        aside = Path(scratch) / "objects"
        aside.mkdir()
        _review_and_branch(top, path, aside, taken, title, agent, whose, withheld)


def _review_and_branch(
    top: Path,
    bundle: Path,
    aside: Path,
    taken: dict[str, Any],
    title: str,
    agent: str | None,
    whose: str,
    withheld: list[str],
) -> None:
    commit, base = str(taken["commit"]), str(taken["base"])
    ref, tree, changed = inspect(top, bundle, commit, base, aside)
    key = taken.get("agent")
    branch, held = branch_name(top, title, key if agent and isinstance(key, str) else None, tree)
    if held:
        click.echo(f"{whose} from {title} is already on {branch}. Keep going: git switch {branch}")
        return
    on = _git(top, "log", "-1", "--format=%h %s", base).out
    count = len(changed)
    click.echo(f"{whose} from {title}: {count} file{'s' * (count != 1)}, on {on}")
    for status, name in changed[:_SHOWN]:
        click.echo(f"  {status:<{_STATUS_WIDTH}} {name}")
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
    _fetch(top, bundle, ref)
    made = _git(top, "branch", "--no-track", branch, commit)
    if made.code != 0:
        raise _Stop(f"Git couldn't make {branch}. Nothing else was changed.")
    click.echo(f"✓ {branch} has the room's work.")
    click.echo(f"  Keep going: git switch {branch}")
