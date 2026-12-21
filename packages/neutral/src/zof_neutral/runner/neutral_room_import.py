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
    _SHA,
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
_CHANGED = "The folder changed since you reviewed it. Review it again, then press Start."
# Files that look like secrets never leave the person's folder, whatever their .gitignore says.
_SECRET_PATTERNS = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.p8",
    "*.p12",
    "*.pfx",
    "*.jks",
    "*.keystore",
    "*.ppk",
    "*.asc",
    "*.gpg",
    "id_rsa*",
    "id_dsa*",
    "id_ecdsa*",
    "id_ed25519*",
    ".ssh/**",
    ".gnupg/**",
    ".aws/**",
    ".azure/**",
    ".config/gcloud/**",
    ".kube/**",
    "kubeconfig*",
    "credentials",
    "credentials.json",
    "*credentials*.json",
    "service-account*.json",
    "client_secret*.json",
    ".npmrc",
    ".yarnrc.yml",
    ".pypirc",
    ".netrc",
    "_netrc",
    ".git-credentials",
    ".docker/config.json",
    ".cargo/credentials*",
    ".gem/credentials",
    ".composer/auth.json",
    "*.tfstate",
    "*.tfstate.*",
    "*.tfvars",
)
_SECRETS = tuple(f":(glob,icase)**/{pattern}" for pattern in _SECRET_PATTERNS)
_NOT_SECRETS = tuple(f":(exclude,glob,icase)**/{pattern}" for pattern in _SECRET_PATTERNS)
_ADD = [*_ADD_WORK, *_NOT_SECRETS]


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


def _withheld(top: Path) -> list[str]:
    """New or changed files that look like secrets, which the copy leaves out."""
    found = _git_sync(
        ["ls-files", "-z", "--others", "--modified", "--exclude-standard", "--", *_SECRETS], top
    )
    if found.code != 0:
        raise RoomGitError(_NOT_READ)
    return sorted({path for path in found.stdout.split("\0") if path})[:MAX_PATHS]


def _tree(
    top: Path, head: str, base: str, objects: Path | None
) -> tuple[str, list[dict[str, Any]]]:
    """The worktree as a tree, secrets and caches left out, and its files since *base*.

    With *objects* (the repository's store) every write goes to a scratch store instead.
    """
    with tempfile.TemporaryDirectory(prefix="neutral-import-") as scratch:
        # A private index, so the person's staged files, branch and worktree stay as they are.
        env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        if objects is not None:
            aside = Path(scratch) / "objects"
            aside.mkdir()
            env["GIT_OBJECT_DIRECTORY"] = str(aside)
            env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = str(objects)
        for args in (["read-tree", head], _ADD):
            if _git_sync(args, top, env=env).code != 0:
                raise RoomGitError(_NOT_READ)
        written = _git_sync(["write-tree"], top, env=env)
        if written.code != 0:
            raise RoomGitError(_NOT_READ)
        tree = written.stdout.strip()
        return tree, _files(top, base, tree, env)


def _import_sync(
    workspace: Path,
    folder: Path,
    room_folder: Path,
    ref: str | None,
    branch: str | None,
    tree: str | None,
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
    if ref is not None and not (isinstance(tree, str) and _SHA.fullmatch(tree)):
        raise RoomGitError(_CHANGED)
    head = _rev(top, "HEAD^{commit}", _NO_COMMIT)
    named = _git_sync(["symbolic-ref", "-q", "--short", "HEAD"], top)
    current = named.stdout.strip() if named.code == 0 else None
    found = _git_sync(["merge-base", head, _rev(room, "HEAD^{commit}")], top)
    base = found.stdout.strip() if found.code == 0 and found.stdout.strip() else head
    # Computed aside first: nothing reaches the repository unless it is what was reviewed.
    seen, files = _tree(top, head, base, common / "objects")
    answer: dict[str, Any] = {
        "same_repo": True,
        "branch": current,
        "files": files,
        "withheld": _withheld(top),
        "tree": seen,
    }
    if ref is None or branch is None:
        return answer
    if seen != tree:
        return {**answer, "changed": True}
    if _tree(top, head, base, None)[0] != seen:
        raise RoomGitError(_CHANGED)
    commit = head
    if seen != _rev(top, f"{head}^{{tree}}"):
        made = _git_sync(["commit-tree", seen, "-p", head, "-m", "Brought-in work"], top)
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
    *,
    tree: str | None = None,
) -> dict[str, Any]:
    """Copy *folder*'s work, uncommitted files included, to *ref* and a new *branch*.

    Without *ref* and *branch* it only reports whether the folder qualifies, what changed,
    what looks like secrets and stays, and the ``tree`` a copy must match.
    """
    try:
        return await asyncio.to_thread(
            _import_sync, workspace, folder, room_folder, ref, branch, tree
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise RoomGitError(_NOT_READ) from exc


def _drop_sync(workspace: Path, room_folder: Path, ref: str, branch: str, commit: str) -> None:
    if not _REF.fullmatch(ref) or ".." in ref or not _SHA.fullmatch(commit):
        raise RoomGitError("Invalid snapshot name.")
    _check_branch(branch)
    room = _land_folder(_resolved(workspace, _NO_ROOM, home=True), room_folder)
    # Each goes only while it still names the copy, so nothing that moved on is lost.
    for name in (f"refs/heads/{branch}", ref):
        _git_sync(["update-ref", "-d", name, commit], room)


async def drop_import(
    workspace: Path, room_folder: Path, ref: str, branch: str, commit: str
) -> None:
    """Take back the ref and branch a copy made, after a Start that didn't finish."""
    try:
        await asyncio.to_thread(_drop_sync, workspace, room_folder, ref, branch, commit)
    except (OSError, RuntimeError, ValueError) as exc:
        raise RoomGitError(_NOT_READ) from exc


def register_import_route(app: FastAPI, workspace_for: Any, collaboration: Any) -> None:
    """Serve ``import_folder`` and ``drop_import`` on the room's runner, behind rooms."""
    from zof_neutral.runner.neutral_room_git import _collaboration_off, _json_body

    @app.post("/v1/sessions/{session_id}/neutral/import_folder")
    async def neutral_import_folder(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await _json_body(request)
        folder, room = data.get("folder"), data.get("room_folder")
        ref, branch, tree = data.get("ref"), data.get("branch"), data.get("tree")
        try:
            value = await workspace_for(session_id)
            if not value:
                raise RoomGitError(_NO_ROOM)
            if not (isinstance(folder, str) and folder and isinstance(room, str) and room):
                raise RoomGitError(_NOT_READ)
            if not all(name is None or isinstance(name, str) for name in (ref, branch, tree)):
                raise RoomGitError(_NOT_READ)
            result = await import_folder(
                Path(value),
                Path(folder),
                Path(room),
                ref if isinstance(ref, str) else None,
                branch if isinstance(branch, str) else None,
                tree=tree if isinstance(tree, str) else None,
            )
        except RoomGitError as exc:
            return JSONResponse(status_code=409, content={"error": "room_git", "detail": str(exc)})
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/drop_import")
    async def neutral_drop_import(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await _json_body(request)
        room, ref = data.get("room_folder"), data.get("ref")
        branch, commit = data.get("branch"), data.get("commit")
        try:
            value = await workspace_for(session_id)
            if not value:
                raise RoomGitError(_NO_ROOM)
            texts = [room, ref, branch, commit]
            if not all(isinstance(text, str) and text for text in texts):
                raise RoomGitError(_NOT_READ)
            assert isinstance(room, str) and isinstance(ref, str)
            assert isinstance(branch, str) and isinstance(commit, str)
            await drop_import(Path(value), Path(room), ref, branch, commit)
        except RoomGitError as exc:
            return JSONResponse(status_code=409, content={"error": "room_git", "detail": str(exc)})
        return JSONResponse({"dropped": True})
