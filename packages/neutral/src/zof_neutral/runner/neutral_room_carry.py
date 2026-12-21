"""Carry the room agent's unlanded edits from the room folder into its own copy.

Before a room has members its agent edits the room folder itself. Once each agent works in
its own copy, those edits move there so they land as its work; they are never committed to the
room's branch, and a failure leaves the room folder as it was.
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
    _FOLDER_STATUS,
    _NOT_CACHES,
    _REF,
    _TIMEOUT_S,
    RoomGitError,
    _git_sync,
    _resolved,
    _run_git,
)
from zof_neutral.runner.neutral_room_import import _withheld
from zof_neutral.runner.neutral_room_secrets import NOT_SECRETS

_NOT_FOLDER = "The folder to move edits from must be the room's folder."
_PATCH = [
    "diff",
    "--binary",
    "--full-index",
    "--no-renames",
    "--no-color",
    "--no-ext-diff",
    "--no-textconv",
]
_KEPT = "Zof couldn't move the room folder's edits; they are still in the room folder."


def _top(path: Path) -> Path | None:
    found = _git_sync(["rev-parse", "--show-toplevel"], path)
    return Path(found.stdout.strip()).resolve() if found.code == 0 else None


def _common_dir(top: Path) -> str | None:
    found = _git_sync(["rev-parse", "--path-format=absolute", "--git-common-dir"], top)
    return str(Path(found.stdout.strip()).resolve()) if found.code == 0 else None


def _status(top: Path) -> str:
    found = _git_sync(_FOLDER_STATUS, top)
    if found.code != 0:
        raise RoomGitError(_KEPT)
    return found.stdout.strip()


def _tree(top: Path, head: str) -> str:
    """The working tree with untracked files, not caches or secrets, as a tree; the index stays."""
    with tempfile.TemporaryDirectory(prefix="neutral-carry-") as scratch:
        index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        for args in (["read-tree", head], [*_ADD_WORK, *NOT_SECRETS]):
            if _git_sync(args, top, env=index).code != 0:
                raise RoomGitError(_KEPT)
        tree = _git_sync(["write-tree"], top, env=index)
    if tree.code != 0:
        raise RoomGitError(_KEPT)
    return tree.stdout.strip()


def _rev(top: Path, name: str) -> str:
    found = _git_sync(["rev-parse", "--verify", name], top)
    if found.code != 0:
        raise RoomGitError(_KEPT)
    return found.stdout.strip()


def _apply(lane: Path, head: str, commit: str) -> None:
    """Apply the edits to the copy's working tree, all or nothing."""
    # Untruncated: the patch is applied, not shown.
    patch = _run_git([*_PATCH, head, commit], lane, None, _TIMEOUT_S)
    if patch.returncode != 0:
        raise RoomGitError(_KEPT)
    with tempfile.TemporaryDirectory(prefix="neutral-carry-") as scratch:
        path = Path(scratch) / "edits.patch"
        path.write_bytes(patch.stdout)
        if _git_sync(["apply", "--whitespace=nowarn", str(path)], lane).code != 0:
            raise RoomGitError(_KEPT)


def _remove_moved(source: Path) -> bool:
    """Remove the untracked files that moved; caches and secret-looking files stay."""
    # Listed file by file: git clean would take a whole new folder, secrets in it included.
    listed = _git_sync(
        [
            "ls-files",
            "-z",
            "--others",
            "--exclude-standard",
            "--",
            ".",
            *_NOT_CACHES,
            *NOT_SECRETS,
        ],
        source,
    )
    if listed.code != 0:
        return False
    for path in filter(None, listed.stdout.split("\0")):
        if path.endswith("/"):
            # A nested repository was never moved, so it stays.
            continue
        (source / path).unlink()
        for parent in (source / path).parents:
            if parent == source or any(parent.iterdir()):
                break
            parent.rmdir()
    return True


def _carry_sync(workspace: Path, folder: Path, ref: str) -> dict[str, Any]:
    if not _REF.fullmatch(ref) or ".." in ref:
        raise RoomGitError("Invalid snapshot name.")
    lane = _top(_resolved(workspace, "The agent's workspace is not available on its host."))
    source = _resolved(folder, _NOT_FOLDER)
    if lane is None or not source.is_dir() or _top(source) != source or source == lane:
        raise RoomGitError(_NOT_FOLDER)
    # Only a worktree of the copy's own repository: never another folder on this host.
    if _common_dir(source) is None or _common_dir(source) != _common_dir(lane):
        raise RoomGitError(_NOT_FOLDER)
    if not _status(source):
        return {"carried": False}
    if _status(lane):
        raise RoomGitError(
            "The agent's copy already has changes, so the room folder's edits stay there."
        )
    head = _rev(source, "HEAD^{commit}")
    withheld = _withheld(source)
    tree = _tree(source, head)
    made = _git_sync(["commit-tree", tree, "-p", head, "-m", "Room folder edits"], source)
    commit = made.stdout.strip()
    # Kept under a ref first, so the edits stay reachable whatever happens next.
    if made.code != 0 or _git_sync(["update-ref", ref, commit], source).code != 0:
        raise RoomGitError(_KEPT)
    raw = _git_sync(["diff", "--raw", "--no-renames", head, commit], source)
    modes = [mode for line in raw.stdout.splitlines() for mode in line.lstrip(":").split()[:2]]
    if raw.code != 0 or "160000" in modes:
        # A nested repository can't be moved as a file.
        raise RoomGitError(_KEPT)
    _apply(lane, head, commit)
    # The folder is cleared only if it still holds exactly what moved.
    if _rev(source, "HEAD^{commit}") != head or _tree(source, head) != tree:
        return {"carried": True, "cleared": False, "commit": commit, "withheld": withheld}
    cleared = (
        _git_sync(["reset", "-q", head], source).code == 0
        and _git_sync(["checkout", "-q", head, "--", ".", *NOT_SECRETS], source).code == 0
        and _remove_moved(source)
    )
    return {"carried": True, "cleared": cleared, "commit": commit, "withheld": withheld}


async def carry_edits(workspace: Path, folder: Path, ref: str) -> dict[str, Any]:
    """Move *folder*'s uncommitted edits into the copy at *workspace*, keeping them at *ref*."""
    try:
        return await asyncio.to_thread(_carry_sync, workspace, folder, ref)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RoomGitError(_KEPT) from exc


def register_carry_route(app: FastAPI, workspace_for: Any, collaboration: Any) -> None:
    """Serve ``carry_edits`` for a session's own copy, behind room collaboration."""
    from zof_neutral.runner.neutral_room_git import _collaboration_off, _json_body

    @app.post("/v1/sessions/{session_id}/neutral/carry_edits")
    async def neutral_carry_edits(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await _json_body(request)
        folder, ref = data.get("folder"), data.get("ref")
        try:
            if not (isinstance(folder, str) and folder and isinstance(ref, str)):
                raise RoomGitError(_NOT_FOLDER)
            value = await workspace_for(session_id)
            if not value:
                raise RoomGitError("The agent's workspace is not known on its host.")
            result = await carry_edits(Path(value).expanduser(), Path(folder), ref)
        except RoomGitError as exc:
            return JSONResponse(status_code=409, content={"error": "room_git", "detail": str(exc)})
        return JSONResponse(result)
