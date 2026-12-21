"""Take a room's work home: one commit of it, as a git bundle a person's own checkout can read.

The commit sits on the nearest commit the person already has and carries the work's files with
secret-looking ones left as that commit has them, so no in-between commit can carry a secret.
"""

from __future__ import annotations

import asyncio
import base64
import tempfile
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from zof_neutral.runner.neutral_room_git import (
    _SHA,
    MAX_WORK_FILES,
    RoomGitError,
    _collaboration_off,
    _git_sync,
    _git_top,
    _json_body,
    _land_folder,
    _resolved,
    _without_secrets,
)

MAX_HAVE = 64
MAX_BUNDLE_BYTES = 25 * 1024 * 1024
_MAX_MESSAGE = 200
_UNREAD = "Git couldn't read the room's work on its host."
_NO_SHARED_HISTORY = (
    "This folder doesn't share history with the room's repository. "
    "Run it in a checkout of the same repository, after a git fetch."
)
_STATUS = {"A": "added", "D": "deleted"}


def _commit_of(top: Path, name: str) -> str | None:
    found = _git_sync(["rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"], top)
    sha = found.stdout.strip()
    return sha if found.code == 0 and _SHA.fullmatch(sha) else None


def _nearest_base(top: Path, tip: str, have: list[str]) -> str | None:
    """The commit the person has that leaves the fewest of *tip*'s commits to send."""
    nearest: tuple[int, str] | None = None
    for sha in have:
        if _commit_of(top, sha) is None:
            continue
        fork = _git_sync(["merge-base", tip, sha], top)
        base = fork.stdout.strip()
        if fork.code != 0 or not _SHA.fullmatch(base):
            continue
        ahead = _git_sync(["rev-list", "--count", f"{base}..{tip}"], top).stdout.strip()
        if ahead.isdigit() and (nearest is None or int(ahead) < nearest[0]):
            nearest = (int(ahead), base)
    return nearest[1] if nearest else None


def _files(top: Path, base: str, commit: str) -> list[dict[str, str]]:
    listed = _git_sync(["diff", "--name-status", "-z", "--no-renames", base, commit], top)
    if listed.code != 0:
        raise RoomGitError(_UNREAD)
    parts = [part for part in listed.stdout.split("\0") if part]
    return [
        {"path": path, "status": _STATUS.get(status[:1], "modified")}
        for status, path in zip(parts[::2], parts[1::2], strict=False)
    ]


def _bundle(top: Path, commit: str, base: str) -> bytes:
    # A bundle needs a ref; this one lives only while the bundle is written.
    ref = f"refs/neutral/take/{uuid.uuid4().hex}"
    if _git_sync(["update-ref", ref, commit, "0" * 40], top).code != 0:
        raise RoomGitError(_UNREAD)
    try:
        with tempfile.TemporaryDirectory(prefix="neutral-take-") as scratch:
            path = Path(scratch) / "work.bundle"
            made = _git_sync(["bundle", "create", "-q", str(path), ref, f"^{base}"], top)
            if made.code != 0 or not path.is_file():
                raise RoomGitError(_UNREAD)
            if path.stat().st_size > MAX_BUNDLE_BYTES:
                raise RoomGitError(
                    "The room's work is over 25 MB as a bundle, too big to take this way. "
                    "Push it from the room and fetch it instead."
                )
            return path.read_bytes()
    finally:
        _git_sync(["update-ref", "-d", ref], top)


def _take_sync(
    workspace: Path, have: object, commit: object, folder: object, message: object
) -> dict[str, Any]:
    if (
        not isinstance(have, list)
        or not have
        or len(have) > MAX_HAVE
        or not all(isinstance(sha, str) and _SHA.fullmatch(sha) for sha in have)
    ):
        raise RoomGitError("Invalid list of the commits this folder has.")
    if (
        not isinstance(message, str)
        or not message.strip()
        or len(message) > _MAX_MESSAGE
        or not message.isprintable()
    ):
        raise RoomGitError("Invalid commit message.")
    if isinstance(folder, str) and folder:
        top = _land_folder(workspace, Path(folder))
        tip = _commit_of(top, "HEAD")
    elif isinstance(commit, str) and _SHA.fullmatch(commit):
        found = _git_top(_resolved(workspace, "The agent's workspace is not available."))
        if found is None:
            raise RoomGitError("The agent's workspace is not available on its host.")
        top = found
        tip = _commit_of(top, commit)
    else:
        raise RoomGitError("Invalid revision.")
    if tip is None:
        raise RoomGitError("That work isn't in the repository on the room's host.")
    base = _nearest_base(top, tip, have)
    if base is None:
        raise RoomGitError(_NO_SHARED_HISTORY)
    tree, withheld = _without_secrets(top, base, tip)
    if tree == _git_sync(["rev-parse", f"{base}^{{tree}}"], top).stdout.strip():
        # Nothing new for this folder: it already has the work, or the work is only secrets.
        return {"commit": None, "base": base, "files": [], "more": 0, "withheld": withheld}
    made = _git_sync(["commit-tree", tree, "-p", base, "-m", message.strip()], top)
    squashed = made.stdout.strip()
    if made.code != 0 or not _SHA.fullmatch(squashed):
        raise RoomGitError(_UNREAD)
    files = _files(top, base, squashed)
    return {
        "commit": squashed,
        "base": base,
        "files": files[:MAX_WORK_FILES],
        "more": max(0, len(files) - MAX_WORK_FILES),
        "withheld": withheld,
        "bundle": base64.b64encode(_bundle(top, squashed, base)).decode("ascii"),
    }


async def take_work(
    workspace: Path,
    have: object,
    *,
    commit: object = None,
    folder: object = None,
    message: object = "Work from a Neutral room",
) -> dict[str, Any]:
    """One commit of landed work (*folder*) or an agent's *commit*, on what *have* holds."""
    return await asyncio.to_thread(_take_sync, workspace, have, commit, folder, message)


def register_take_route(app: FastAPI, workspace_for: Any, collaboration: Any) -> None:
    @app.post("/v1/sessions/{session_id}/neutral/take_work")
    async def neutral_take_work(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await _json_body(request)
        try:
            value = await workspace_for(session_id)
            if not value:
                raise RoomGitError("The agent's workspace is not known on its host.")
            workspace = _resolved(Path(value), "The workspace is not available.", home=True)
            result = await take_work(
                workspace,
                data.get("have"),
                commit=data.get("commit"),
                folder=data.get("folder"),
                message=data.get("message", "Work from a Neutral room"),
            )
        except RoomGitError as exc:
            return JSONResponse(status_code=409, content={"error": "room_git", "detail": str(exc)})
        return JSONResponse(result)
