"""Bring a person's own folder into the room's repository as a commit, leaving the folder alone.

Only a worktree of the room's own repository qualifies; any other folder answers
``same_repo: False`` so the server can offer the brief alone, and nothing is written.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from zof_neutral.runner.neutral_room_git import (
    _ADD_WORK,
    _REF,
    _ZERO_SHA,
    MAX_PATHS,
    RoomGitError,
    _check_branch,
    _git_sync,
    _land_folder,
    _resolved,
)

_NO_ROOM = "The room's folder is not available on its computer."
_NOT_READ = "Zof couldn't read that folder's work. Nothing was copied."
_NO_COMMIT = "That folder's repository has no commit yet, so there's no work to bring in."
_OTHER = {"same_repo": False}


def _top(path: Path) -> Path | None:
    found = _git_sync(["rev-parse", "--show-toplevel"], path)
    return Path(found.stdout.strip()).resolve() if found.code == 0 else None


def _common_dir(top: Path) -> Path | None:
    found = _git_sync(["rev-parse", "--path-format=absolute", "--git-common-dir"], top)
    return Path(found.stdout.strip()).resolve() if found.code == 0 else None


def _rev(top: Path, name: str, refusal: str = _NOT_READ) -> str:
    found = _git_sync(["rev-parse", "--verify", "-q", name], top)
    if found.code != 0:
        raise RoomGitError(refusal)
    return found.stdout.strip()


def _files(top: Path, base: str, tree: str, env: dict[str, str]) -> list[dict[str, Any]]:
    found = _git_sync(["diff", "--numstat", "-z", "--no-renames", base, tree], top, env=env)
    if found.code != 0:
        raise RoomGitError(_NOT_READ)
    files: list[dict[str, Any]] = []
    for entry in found.stdout.split("\0"):
        added, _, rest = entry.partition("\t")
        removed, _, path = rest.partition("\t")
        if not path:
            continue
        files.append(
            {
                "path": path,
                "added": int(added) if added.isdigit() else None,
                "removed": int(removed) if removed.isdigit() else None,
            }
        )
    return files[:MAX_PATHS]


def _branch(top: Path, branch: str, commit: str) -> None:
    """Create *branch* at *commit*, or keep it when a retry already made it there."""
    found = _git_sync(["rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}"], top)
    if found.code == 0:
        if found.stdout.strip() == commit:
            return
        raise RoomGitError("A branch with that name already exists. Try again.")
    # The zero old value makes the create atomic: it fails if the branch appeared meanwhile.
    if _git_sync(["update-ref", f"refs/heads/{branch}", commit, _ZERO_SHA], top).code != 0:
        raise RoomGitError("Zof couldn't make the branch. Try again.")


def _import_sync(
    workspace: Path, folder: Path, room_folder: Path, ref: str | None, branch: str | None
) -> dict[str, Any]:
    if (ref is None) != (branch is None):
        raise RoomGitError("Invalid snapshot name.")
    if ref is not None and (not _REF.fullmatch(ref) or ".." in ref):
        raise RoomGitError("Invalid snapshot name.")
    if branch is not None:
        _check_branch(branch)
    # Only the room's own folder, as Land checks it, is the repository work may come into.
    room = _land_folder(_resolved(workspace, _NO_ROOM, home=True), room_folder)
    source = _resolved(folder, _NOT_READ)
    top = _top(source) if source.is_dir() else None
    common = _common_dir(top) if top is not None else None
    # Only a worktree of the room's own repository: never another folder on this computer.
    if top is None or common is None or common != _common_dir(room):
        return dict(_OTHER)
    head = _rev(top, "HEAD^{commit}", _NO_COMMIT)
    named = _git_sync(["symbolic-ref", "-q", "--short", "HEAD"], top)
    current = named.stdout.strip() if named.code == 0 else None
    found = _git_sync(["merge-base", head, _rev(room, "HEAD^{commit}")], top)
    base = found.stdout.strip() if found.code == 0 and found.stdout.strip() else head
    with tempfile.TemporaryDirectory(prefix="neutral-import-") as scratch:
        # A private index, so the person's staged files, branch and worktree stay as they are.
        env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        if ref is None:
            # A check writes its objects aside, so nothing is added to the repository.
            objects = Path(scratch) / "objects"
            objects.mkdir()
            env["GIT_OBJECT_DIRECTORY"] = str(objects)
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(common / "objects")
        for args in (["read-tree", head], _ADD_WORK):
            if _git_sync(args, top, env=env).code != 0:
                raise RoomGitError(_NOT_READ)
        written = _git_sync(["write-tree"], top, env=env)
        if written.code != 0:
            raise RoomGitError(_NOT_READ)
        tree = written.stdout.strip()
        files = _files(top, base, tree, env)
    answer: dict[str, Any] = {"same_repo": True, "branch": current, "files": files}
    if ref is None or branch is None:
        return answer
    commit = head
    if tree != _rev(top, f"{head}^{{tree}}"):
        made = _git_sync(["commit-tree", tree, "-p", head, "-m", "Brought-in work"], top)
        if made.code != 0:
            raise RoomGitError(_NOT_READ)
        commit = made.stdout.strip()
    if _git_sync(["update-ref", ref, commit], top).code != 0:
        raise RoomGitError(_NOT_READ)
    _branch(top, branch, commit)
    return {**answer, "commit": commit, "head": head}


async def import_folder(
    workspace: Path,
    folder: Path,
    room_folder: Path,
    ref: str | None = None,
    branch: str | None = None,
) -> dict[str, Any]:
    """Copy *folder*'s work, uncommitted files included, to *ref* and a new *branch*.

    Without *ref* and *branch* it only reports whether the folder qualifies and what changed.
    """
    try:
        return await asyncio.to_thread(_import_sync, workspace, folder, room_folder, ref, branch)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RoomGitError(_NOT_READ) from exc


def register_import_route(app: FastAPI, workspace_for: Any, collaboration: Any) -> None:
    """Serve ``import_folder`` on the room's own runner, behind room collaboration."""
    from zof_neutral.runner.neutral_room_git import _collaboration_off, _json_body

    @app.post("/v1/sessions/{session_id}/neutral/import_folder")
    async def neutral_import_folder(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await _json_body(request)
        folder, room = data.get("folder"), data.get("room_folder")
        ref, branch = data.get("ref"), data.get("branch")
        try:
            value = await workspace_for(session_id)
            if not value:
                raise RoomGitError(_NO_ROOM)
            if not (isinstance(folder, str) and folder and isinstance(room, str) and room):
                raise RoomGitError(_NOT_READ)
            if not (ref is None or isinstance(ref, str)) or not (
                branch is None or isinstance(branch, str)
            ):
                raise RoomGitError(_NOT_READ)
            result = await import_folder(Path(value), Path(folder), Path(room), ref, branch)
        except RoomGitError as exc:
            return JSONResponse(status_code=409, content={"error": "room_git", "detail": str(exc)})
        return JSONResponse(result)
