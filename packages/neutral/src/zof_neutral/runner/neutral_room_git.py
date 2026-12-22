"""Git steps a Neutral room asks of an agent's host: snapshot, diff, combine and share.

Each coding agent in a room works in its own worktree on its own branch. The server
asks the agent's runner to record the working tree as a commit (without touching the
worktree, its index or its branch), to list what a turn changed, and asks the room's
runner to merge every agent's snapshot in a temporary worktree so Zof can verify the
combined change. Snapshots live under ``refs/neutral/`` so they stay reachable from
every worktree of the repository.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from zof_neutral.host.identity_env import GIT_PROXY_URL_ENV_VAR, in_managed_sandbox
from zof_neutral.runner.neutral_room_secrets import NOT_SECRETS, SECRETS
from zof_neutral.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags

_logger = logging.getLogger(__name__)

_SHA = re.compile(r"[0-9a-f]{40}")
_REF = re.compile(r"refs/neutral/[A-Za-z0-9._/-]{1,160}")
_BRANCH = re.compile(r"neutral/[A-Za-z0-9._/-]{1,160}")
_BASE = re.compile(r"[A-Za-z0-9._/-]{1,200}")
_TIMEOUT_S = 60.0
# A turn's chip shows at most this much of each file's patch, and this many files.
MAX_PATCH_CHARS = 4000
MAX_FILES = 40
_MAX_DIFF_BYTES = 2 * 1024 * 1024
_IDENTITY = {
    "GIT_AUTHOR_NAME": "Zof Neutral",
    "GIT_AUTHOR_EMAIL": "neutral@zof.invalid",
    "GIT_COMMITTER_NAME": "Zof Neutral",
    "GIT_COMMITTER_EMAIL": "neutral@zof.invalid",
}
# Caches tools write beside the code are never anyone's work, even without a .gitignore.
_NOT_CACHES = tuple(
    f":(exclude,glob)**/{pattern}"
    for pattern in (
        "__pycache__/**",
        "*.py[co]",
        ".pytest_cache/**",
        ".mypy_cache/**",
        ".ruff_cache/**",
        ".DS_Store",
    )
)
# Secret-looking files stay the person's own: no snapshot or checkpoint records them.
_ADD_WORK = ["add", "--all", "--", ".", *_NOT_CACHES, *NOT_SECRETS]
# Secret-looking files in a folder are the person's own: they neither block Land nor move.
_FOLDER_STATUS = [
    "status",
    "--porcelain",
    "--untracked-files=all",
    "--ignore-submodules=all",
    "--",
    ".",
    *_NOT_CACHES,
    *NOT_SECRETS,
]
# No hooks, fsmonitor, pager, external diff or editor may run for these commands.
_SAFE_CONFIG = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.pager=cat",
    "-c",
    "diff.external=",
    "-c",
    "core.editor=true",
    # Nor gpg, nor a remote URL that is itself a command.
    "-c",
    "protocol.ext.allow=never",
    "-c",
    "commit.gpgSign=false",
    "-c",
    "tag.gpgSign=false",
    "-c",
    "push.gpgSign=false",
    "-c",
    "merge.verifySignatures=false",
    # Nor anything inside a submodule, whose settings the guard below never reads.
    "-c",
    "submodule.recurse=false",
    "-c",
    "fetch.recurseSubmodules=false",
    "-c",
    "push.recurseSubmodules=no",
    "-c",
    "diff.ignoreSubmodules=all",
)
# Only network remotes: a local-path origin runs that repository's own hooks on this host.
_PROTOCOL_CONFIG = (
    "-c",
    "protocol.allow=never",
    "-c",
    "protocol.file.allow=never",
    "-c",
    "protocol.https.allow=always",
    "-c",
    "protocol.ssh.allow=always",
    "-c",
    "protocol.git.allow=always",
)
# A box's repo routes under its credential proxy, as ``git_proxy_config`` names them.
_PROXY_ROUTE = r"/repo-[1-9][0-9]{0,3}"
_REMOTE_URL = re.compile(
    r"(https|ssh|git|git\+ssh|ssh\+git)://[^/\s]+(/\S*)?"
    # scp-like "host:path"; a one-letter host would be a Windows drive.
    r"|([A-Za-z0-9._-]+@)?[A-Za-z0-9][A-Za-z0-9._-]+(?<!\.):(?!/)\S+"
)
_LOCAL_ORIGIN = (
    "The room's origin isn't a network remote; Zof only pushes to https, ssh or git remotes. "
    "Point origin at one, then try again."
)
# Repo settings an agent can write that name a program; a step refuses rather than run one.
_REPO_PROGRAM_KEY = re.compile(
    r"(filter\..+\.(clean|smudge|process)"
    r"|diff\..+\.(textconv|command)"
    r"|merge\..+\.driver"
    r"|core\.(sshcommand|askpass|gitproxy|alternaterefscommand)"
    r"|credential\.(.+\.)?helper"
    r"|remote\..+\.(uploadpack|receivepack)"
    r"|uploadpack\.packobjectshook)"
)
# Drivers in the user's own config are switched off per call, since agents may write it too.
_DRIVER_KEY = re.compile(
    r"(filter|diff|merge)\.(.+)\.(clean|smudge|process|textconv|command|driver)"
)
_DRIVER_OFF = {
    "filter": ("clean", "smudge", "process"),
    "diff": ("textconv", "command"),
    "merge": ("driver",),
}
_REPO_SCOPES = {"local", "worktree"}
# Git LFS's own install lines are allowed verbatim; "git-lfs" resolves only from absolute PATH.
_LFS_FILTER = {
    "filter.lfs.process": "git-lfs filter-process",
    "filter.lfs.smudge": "git-lfs smudge -- %f",
    "filter.lfs.clean": "git-lfs clean -- %f",
}
# git-lfs itself runs these; while any is set, its filter is never trusted.
_LFS_PROGRAM_KEY = re.compile(r"lfs\.(customtransfer\..+\.path|extension\..+\.(clean|smudge))")


def _shown(text: str) -> str:
    return (
        text
        if len(text) <= 120 and text.isprintable()
        else text[:120].encode("unicode_escape").decode()
    )


def _runs_program(key: str, submodule: str = "") -> RoomGitError:
    where = f" in submodule {_shown(submodule)}" if submodule else ""
    return RoomGitError(
        f"The room folder's Git setting {_shown(key)}{where} runs a program; Zof won't run it. "
        "Remove it, then try again."
    )


# Submodules are scanned too, since git runs commands inside them; deeper or more is refused.
_MAX_SUBMODULE_DEPTH = 4
_MAX_SUBMODULES = 100
# Variables that point git at the parent's repository or index; a submodule scan drops them.
_REPO_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX")

# Steps behind ``room_collaboration``; rooms already rely on every other step.
COLLABORATION_STEPS = frozenset(
    {
        "land",
        "checkpoint",
        "push_branch",
        "fetch_branch",
        "branch_from",
        "rebase_onto",
        "restore",
        "ask_tree",
        "drop_tree",
        "trial_merge_local",
        "combine_local",
        "file_at",
        "rooms_ready",
        "room_work",
        "undo_work",
        "carry_edits",
        "import_folder",
        "drop_import",
        "take_work",
    }
)
COLLABORATION_OFF = "Room collaboration is turned off on this server."
# The room steps that close and reopen typing (see ``room_typing``), behind the same switch.
TYPING_STEPS = frozenset({"close_typing", "reopen_typing"})
# Sent by the server with each of those steps, only while its rooms are on.
ROOMS_ON_HEADER = "X-Neutral-Rooms"


class RoomGitError(Exception):
    """A user-safe reason a room Git step could not finish."""


@dataclass(frozen=True)
class _Result:
    code: int
    stdout: str
    stderr: str


def _probe(args: list[str], cwd: Path, env: dict[str, str], timeout: float) -> _Result:
    try:
        # The same safe settings: reading the index alone can start an fsmonitor.
        done = subprocess.run(
            ["git", *_SAFE_CONFIG, *_protocol_config(), *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RoomGitError("Git could not run on the agent's host.") from exc
    return _Result(
        done.returncode,
        done.stdout.decode("utf-8", "replace"),
        done.stderr.decode("utf-8", "replace"),
    )


def _scan_config(
    cwd: Path, env: dict[str, str], timeout: float, submodule: str
) -> tuple[dict[tuple[str, str], None], bool]:
    """Refuse repo-level program settings here; name the drivers to switch off."""
    listed = _probe(["config", "--list", "-z", "--show-scope"], cwd, env, timeout)
    if listed.code != 0:
        where = f" in submodule {_shown(submodule)}" if submodule else ""
        raise RoomGitError(f"Git couldn't read the room folder's settings{where}.")
    fields = listed.stdout.split("\x00")
    drivers: dict[tuple[str, str], None] = {}
    lfs_trusted = True
    for scope, entry in zip(fields[0::2], fields[1::2], strict=False):
        key, _, value = entry.partition("\n")
        lowered = key.lower()
        repo = scope in _REPO_SCOPES
        lfs_value = _LFS_FILTER.get(key)
        if lfs_value is not None and value.strip() == lfs_value:
            continue
        if _LFS_PROGRAM_KEY.fullmatch(lowered):
            if repo:
                raise _runs_program(key, submodule)
            lfs_trusted = False
            continue
        if repo and _REPO_PROGRAM_KEY.fullmatch(lowered):
            raise _runs_program(key, submodule)
        driver = _DRIVER_KEY.fullmatch(key)
        if driver is None:
            continue
        section, name = driver.group(1).lower(), driver.group(2)
        # "-c" splits at the first "=", so such a name can't be switched off.
        if "=" in name or "\n" in name:
            raise _runs_program(key, submodule)
        drivers[(section, name)] = None
    return drivers, lfs_trusted


def _submodules(cwd: Path, env: dict[str, str], timeout: float) -> tuple[Path, list[str]]:
    """The work tree's top and its checked-out submodule paths; none outside a work tree."""
    top = _probe(["rev-parse", "--show-toplevel"], cwd, env, timeout)
    if top.code != 0:
        # Not a work tree (a fresh folder, a bare repo): git can't enter submodules from here.
        return cwd, []
    root = Path(top.stdout.strip())
    listed = _probe(["ls-files", "--stage", "-z"], root, env, timeout)
    if listed.code != 0:
        raise RoomGitError("Git couldn't read the room folder's files.")
    paths = []
    for entry in listed.stdout.split("\x00"):
        meta, _, path = entry.partition("\t")
        if meta.startswith("160000 ") and path and os.path.lexists(root / path / ".git"):
            paths.append(path)
    return root, list(dict.fromkeys(paths))


def _program_overrides(cwd: Path, environment: dict[str, str], timeout: float) -> list[str]:
    """Refuse repo settings that run programs, here and in every checked-out submodule.

    Drivers from any other config are switched off. Read fresh before every call, so
    names that only exist at run time are still covered.
    """
    drivers, lfs_trusted = _scan_config(cwd, environment, timeout, "")
    inner = {k: v for k, v in environment.items() if k not in _REPO_ENV}
    pending = [(cwd, environment, "", 0)]
    seen = 0
    while pending:
        folder, env, prefix, depth = pending.pop()
        root, paths = _submodules(folder, env, timeout)
        for path in paths:
            seen += 1
            name = f"{prefix}{path}"
            if depth >= _MAX_SUBMODULE_DEPTH or seen > _MAX_SUBMODULES:
                raise RoomGitError(
                    "The room folder has too many nested submodules for Zof to check."
                )
            found, trusted = _scan_config(root / path, inner, timeout, name)
            drivers.update(found)
            lfs_trusted = lfs_trusted and trusted
            pending.append((root / path, inner, f"{name}/", depth + 1))
    if not lfs_trusted:
        drivers[("filter", "lfs")] = None
    overrides: list[str] = []
    for section, name in drivers:
        for setting in _DRIVER_OFF[section]:
            overrides += ["-c", f"{section}.{name}.{setting}="]
        if section == "filter":
            overrides += ["-c", f"filter.{name}.required=false"]
    return overrides


def _run_git(
    args: list[str],
    cwd: Path,
    env: dict[str, str] | None,
    timeout: float,
    stdin: bytes | None = None,
) -> subprocess.CompletedProcess[bytes]:
    environment = {
        **os.environ,
        **_IDENTITY,
        "GIT_TERMINAL_PROMPT": "0",
        # No credential window may pop up for a push or fetch nobody is watching.
        "GCM_INTERACTIVE": "never",
        "LC_ALL": "C",
    }
    environment.update(env or {})
    # Only absolute PATH entries: a bare program name must never resolve inside the repo.
    environment["PATH"] = os.pathsep.join(
        part for part in environment.get("PATH", "").split(os.pathsep) if os.path.isabs(part)
    )
    overrides = _program_overrides(cwd, environment, timeout)
    try:
        return subprocess.run(
            ["git", *_SAFE_CONFIG, *_protocol_config(), *overrides, *args],
            cwd=cwd,
            env=environment,
            capture_output=True,
            input=stdin,
            stdin=None if stdin is not None else subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RoomGitError("Git could not run on the agent's host.") from exc


def _git_sync(
    args: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
    timeout: float = _TIMEOUT_S,
    stdin: bytes | None = None,
) -> _Result:
    done = _run_git(args, cwd, env, timeout, stdin)
    return _Result(
        done.returncode,
        done.stdout[:_MAX_DIFF_BYTES].decode("utf-8", "replace"),
        done.stderr.decode("utf-8", "replace"),
    )


async def _git(args: list[str], cwd: Path, *, env: dict[str, str] | None = None) -> str:
    result = await asyncio.to_thread(_git_sync, args, cwd, env=env)
    if result.code != 0:
        raise RoomGitError(f"git {args[0]} failed")
    return result.stdout


async def _top_level(workspace: Path) -> Path:
    if not workspace.is_dir():
        raise RoomGitError("The agent's workspace is not available on its host.")
    return Path((await _git(["rev-parse", "--show-toplevel"], workspace)).strip())


_AUTHOR_EMAIL = re.compile(r"[A-Za-z0-9._-]{1,80}@neutral\.invalid")


def _author_env(author: object) -> dict[str, str]:
    """Git author settings for a snapshot; only the author changes, the committer stays Zof."""
    if author is None:
        return {}
    name = author.get("name") if isinstance(author, dict) else None
    email = author.get("email") if isinstance(author, dict) else None
    if (
        not isinstance(name, str)
        or not isinstance(email, str)
        or not name.strip()
        or len(name) > 80
        or not name.isprintable()
        or "<" in name
        or ">" in name
        or not _AUTHOR_EMAIL.fullmatch(email)
    ):
        raise RoomGitError("Invalid snapshot author.")
    return {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email}


async def snapshot(workspace: Path, ref: str, author: object = None) -> dict[str, str]:
    """Record the working tree, untracked files included, as a commit under *ref*."""
    if not _REF.fullmatch(ref) or ".." in ref:
        raise RoomGitError("Invalid snapshot name.")
    identity = _author_env(author)
    top = await _top_level(workspace)
    head = (await _git(["rev-parse", "--verify", "HEAD^{commit}"], top)).strip()
    with tempfile.TemporaryDirectory(prefix="neutral-index-") as scratch:
        index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        await _git(["read-tree", head], top, env=index)
        await _git(_ADD_WORK, top, env=index)
        tree = (await _git(["write-tree"], top, env=index)).strip()
    head_tree = (await _git(["rev-parse", f"{head}^{{tree}}"], top)).strip()
    commit = head
    if tree != head_tree:
        commit = (
            await _git(
                ["commit-tree", tree, "-p", head, "-m", "Neutral room snapshot"],
                top,
                env=identity,
            )
        ).strip()
    await _git(["update-ref", ref, commit], top)
    return {"commit": commit, "head": head}


async def merge_base(workspace: Path, base: str = "") -> str:
    """The commit the agent's branch started from: its fork from *base* or the default branch.

    Falls back to HEAD when no candidate branch exists here.
    """
    if base and (not _BASE.fullmatch(base) or base.startswith("-")):
        raise RoomGitError("Invalid base branch.")
    top = await _top_level(workspace)
    for candidate in [base] if base else ["origin/HEAD", "main", "master"]:
        result = await asyncio.to_thread(_git_sync, ["merge-base", "HEAD", candidate], top)
        if result.code == 0 and _SHA.fullmatch(result.stdout.strip()):
            return result.stdout.strip()
    return (await _git(["rev-parse", "--verify", "HEAD^{commit}"], top)).strip()


def _split_patch(patch: str) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for chunk in re.split(r"(?m)^(?=diff --git )", patch):
        if not chunk.startswith("diff --git "):
            continue
        header, _, body = chunk.partition("\n@@")
        match = re.search(r"(?m)^\+\+\+ b/(.+)$", header) or re.search(r"(?m)^--- a/(.+)$", header)
        if match is None:
            continue
        status = (
            "added"
            if "\nnew file mode" in header
            else "deleted"
            if "\ndeleted file mode" in header
            else "modified"
        )
        hunks = "@@" + body if body else ""
        lines = hunks.splitlines()
        added = sum(1 for line in lines if line.startswith("+"))
        removed = sum(1 for line in lines if line.startswith("-"))
        truncated = len(hunks) > MAX_PATCH_CHARS
        files.append(
            {
                "path": match.group(1),
                "status": status,
                "added": added,
                "removed": removed,
                "patch": hunks[:MAX_PATCH_CHARS],
                "truncated": truncated,
            }
        )
    return files


async def diff(workspace: Path, before: str, after: str) -> list[dict[str, Any]]:
    """The files *after* changed relative to *before*, each with a bounded patch."""
    if not (_SHA.fullmatch(before) and _SHA.fullmatch(after)):
        raise RoomGitError("Invalid revision.")
    top = await _top_level(workspace)
    patch = await _git(
        [
            "diff",
            "--no-color",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            "-U2",
            before,
            after,
            "--",
        ],
        top,
    )
    return _split_patch(patch)[:MAX_FILES]


def _push_with_lease(top: Path, commit: str, branch: str, expected: str) -> _Result:
    return _git_sync(
        [
            "push",
            "--no-recurse-submodules",
            f"--force-with-lease=refs/heads/{branch}:{expected}",
            "origin",
            f"{commit}:refs/heads/{branch}",
        ],
        top,
    )


def _lease_push(top: Path, commit: str, branch: str, lease: str | None) -> _Result:
    """Push *commit* to *branch* only if the remote still has *lease* there.

    ``None`` means this host never pushed the branch, so it must not exist yet. A
    stale lease on a branch someone deleted is retried once as a create, so deleting
    a moved branch is what lets the room publish again.
    """
    result = _push_with_lease(top, commit, branch, lease or "")
    if not lease or _push_reason(result) != "stale":
        return result
    listed = _git_sync(["ls-remote", "origin", f"refs/heads/{branch}"], top)
    if listed.code != 0 or listed.stdout.strip():
        return result
    return _push_with_lease(top, commit, branch, "")


def _push_reason(result: _Result) -> str | None:
    if result.code == 0:
        return None
    # Someone else moved the branch since this host last pushed it.
    return "stale" if "(stale info)" in result.stderr else "rejected"


# Replacement refs could make a secret commit read as a clean one.
_REAL_OBJECTS = {"GIT_NO_REPLACE_OBJECTS": "1"}


def _origin_commits(top: Path) -> list[str] | None:
    """The commits ``origin`` really holds that exist here; ``None`` when it can't be read.

    Local ``refs/remotes/origin/*`` copies can be stale, and an agent can write them.
    """
    listed = _git_sync(["ls-remote", "origin"], top, env=_REAL_OBJECTS)
    if listed.code != 0:
        return None
    shas = sorted({line[:40] for line in listed.stdout.splitlines() if _SHA.match(line)})
    if not shas:
        return []
    found = _git_sync(
        ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
        top,
        env=_REAL_OBJECTS,
        stdin="".join(f"{sha}\n" for sha in shas).encode(),
    )
    if found.code != 0:
        return None
    return [line[:40] for line in found.stdout.splitlines() if line.endswith(" commit")]


def _push_refusal(top: Path, commit: str) -> str | None:
    """Why *commit* mustn't be pushed: ``"secrets"`` when a commit not yet on ``origin`` touches
    a secret-looking file, ``"unreadable"`` when ``origin`` can't be read; else ``None``."""
    on_origin = _origin_commits(top)
    if on_origin is None:
        return "unreadable"
    # Full history: a side branch that added and removed a secret still sends both commits.
    found = _git_sync(
        [
            *("log", "-m", "--full-history", "--format=", "--name-only", "-z", "--no-renames"),
            *(commit, "--stdin", "--", *SECRETS),
        ],
        top,
        env=_REAL_OBJECTS,
        stdin="".join(f"^{sha}\n" for sha in on_origin).encode(),
    )
    if found.code != 0:
        raise RoomGitError("Git couldn't read the agents' work.")
    return "secrets" if found.stdout.strip("\0\n") else None


def _check_lease(lease: str | None) -> None:
    if lease is not None and not _SHA.fullmatch(lease):
        raise RoomGitError("Invalid revision.")


async def combine(
    workspace: Path,
    commits: list[str],
    *,
    branch: str | None = None,
    lease: str | None = None,
) -> dict[str, Any]:
    """Merge *commits* in a temporary worktree; push the result to *branch* if asked.

    The first commit is the base of the merge. A conflict leaves nothing behind and
    names the conflicting paths. *lease* is the commit last pushed to *branch*.
    """
    if not commits or not all(_SHA.fullmatch(commit) for commit in commits):
        raise RoomGitError("Invalid revision.")
    if branch is not None and (not _BRANCH.fullmatch(branch) or ".." in branch):
        raise RoomGitError("Invalid branch name.")
    _check_lease(lease)
    top = await _top_level(workspace)
    for commit in commits:
        result = await asyncio.to_thread(
            _git_sync, ["cat-file", "-e", f"{commit}^{{commit}}"], top
        )
        if result.code != 0:
            raise RoomGitError(
                "An agent's change is not in this repository. Agents on another computer "
                "must push their branch first."
            )
    scratch = Path(tempfile.mkdtemp(prefix="neutral-combine-"))
    tree = scratch / "tree"
    try:
        await _git(["worktree", "add", "--detach", str(tree), commits[0]], top)
        conflicts: list[str] = []
        conflicting: str | None = None
        for commit in commits[1:]:
            merged = await asyncio.to_thread(
                _git_sync,
                ["merge", "--no-edit", "--no-ff", "-m", "Combine room agents", commit],
                tree,
            )
            if merged.code != 0:
                unmerged = await asyncio.to_thread(
                    _git_sync, ["diff", "--name-only", "-z", "--diff-filter=U"], tree
                )
                conflicts = [path for path in unmerged.stdout.split("\x00") if path][:MAX_FILES]
                conflicting = commit
                await asyncio.to_thread(_git_sync, ["merge", "--abort"], tree)
                if not conflicts:
                    # A merge that failed with nothing unmerged is never a clean result.
                    raise RoomGitError("Git couldn't combine the agents' changes.")
                break
        combined = (await _git(["rev-parse", "HEAD"], tree)).strip()
    finally:
        # Each step runs even if the guard refuses another, so no scratch tree is left.
        for cleanup in (["worktree", "remove", "--force", str(tree)], ["worktree", "prune"]):
            with contextlib.suppress(RoomGitError):
                await asyncio.to_thread(_git_sync, cleanup, top)
        await asyncio.to_thread(_remove_tree, scratch)
    if conflicts:
        return {
            "commit": None,
            "conflicts": conflicts,
            "conflicting": conflicting,
            "pushed": False,
        }
    if branch is None:
        return {"commit": combined, "conflicts": [], "pushed": False, "reason": None}
    if not await _has_origin(top):
        return {"commit": combined, "conflicts": [], "pushed": False, "reason": "no_remote"}
    refused = await asyncio.to_thread(_push_refusal, top, combined)
    if refused is not None:
        reason = "secrets" if refused == "secrets" else "rejected"
        return {"commit": combined, "conflicts": [], "pushed": False, "reason": reason}
    result = await asyncio.to_thread(_lease_push, top, combined, branch, lease)
    reason = _push_reason(result)
    return {"commit": combined, "conflicts": [], "pushed": reason is None, "reason": reason}


async def push_combined(
    workspace: Path, commit: str, branch: str, lease: str | None = None
) -> dict[str, Any]:
    """Push a combined *commit* that :func:`combine` reported, as Land's one sandboxed push.

    The server opens the box's push window for exactly this commit only after it knows it,
    so the secret check here runs on what goes out.
    """
    if not _SHA.fullmatch(commit):
        raise RoomGitError("Invalid revision.")
    if not _BRANCH.fullmatch(branch) or ".." in branch:
        raise RoomGitError("Invalid branch name.")
    _check_lease(lease)
    top = await _top_level(workspace)
    found = await asyncio.to_thread(_git_sync, ["cat-file", "-e", f"{commit}^{{commit}}"], top)
    if found.code != 0:
        raise RoomGitError("The combined work is not in this repository. Run the check again.")
    if not await _has_origin(top):
        return {"pushed": False, "reason": "no_remote"}
    refused = await asyncio.to_thread(_push_refusal, top, commit)
    if refused is not None:
        return {"pushed": False, "reason": "secrets" if refused == "secrets" else "rejected"}
    result = await asyncio.to_thread(_lease_push, top, commit, branch, lease)
    return {"pushed": _push_reason(result) is None, "reason": _push_reason(result)}


# A room's own branches on the remote: ``<space>/<room>/<agent key>``. The server picks
# the space (see ``share_target`` in ``zof_neutral.server.neutral_rooms``). Only this space
# is published to: an agent's own ``neutral/<room>/<key>`` branch never is.
_KEY = r"[A-Za-z0-9._-]{1,80}"
_PUBLISH_BRANCH = re.compile(rf"neutral-wip/{_KEY}/{_KEY}")
_PUBLISH_PREFIX = re.compile(rf"neutral-wip/{_KEY}/")
_AGENT_KEY = re.compile(_KEY)
# Trial merges are pairwise, so the number of agents is kept small.
MAX_TRIAL_AGENTS = 12
MAX_PATHS = 200
_CONFLICT_START = "<<<<<<< "
_CONFLICT_END = ">>>>>>> "


def _room_name(value: str, pattern: re.Pattern[str]) -> bool:
    return bool(pattern.fullmatch(value)) and ".." not in value and not value.startswith("-")


def _box_proxy_base() -> str | None:
    """This box's own credential-proxy URL, as its launcher set it; ``None`` anywhere else."""
    base = (os.environ.get(GIT_PROXY_URL_ENV_VAR) or "").strip().rstrip("/")
    if not base or not in_managed_sandbox():
        return None
    try:
        parts = urlsplit(base)
        port = parts.port
    except ValueError:
        return None
    if (
        parts.scheme != "http"
        or not parts.hostname
        or port is None
        or "@" in parts.netloc
        or parts.query
        or parts.fragment
        or any(c in base for c in "?#\\ ")
        or ".." in parts.path
    ):
        return None
    return base


def _box_proxy_route(url: str) -> bool:
    base = _box_proxy_base()
    return base is not None and re.fullmatch(re.escape(base) + _PROXY_ROUTE, url) is not None


def _remote_allowed(url: str) -> bool:
    return (bool(_REMOTE_URL.fullmatch(url)) and "::" not in url) or _box_proxy_route(url)


def _protocol_config() -> tuple[str, ...]:
    # Plain http only in a box with a proxy; _has_origin admits no http URL but its routes.
    if _box_proxy_base() is None:
        return _PROTOCOL_CONFIG
    return (*_PROTOCOL_CONFIG, "-c", "protocol.http.allow=always")


async def _has_origin(top: Path) -> bool:
    """Whether ``origin`` exists; one that isn't a network remote is refused, not used."""
    if "origin" not in (await _git(["remote"], top)).split():
        return False
    fetch = await _git(["remote", "get-url", "--all", "origin"], top)
    push = await _git(["remote", "get-url", "--push", "--all", "origin"], top)
    urls = [line for line in (fetch + "\n" + push).splitlines() if line]
    if not urls or not all(_remote_allowed(url) for url in urls):
        raise RoomGitError(_LOCAL_ORIGIN)
    return True


async def publish(
    workspace: Path, commit: str, branch: str, lease: str | None = None
) -> dict[str, Any]:
    """Push *commit* to the room's *branch* on ``origin``, replacing the agent's last turn.

    *lease* is the commit this agent last pushed there; if anyone else has moved the
    branch since, nothing is overwritten and the reason is ``"stale"``. The agent's
    worktree, index and branch are untouched, and a refused push is reported, never
    raised, so the agent's turn still counts.
    """
    if not _SHA.fullmatch(commit):
        raise RoomGitError("Invalid revision.")
    if not _room_name(branch, _PUBLISH_BRANCH):
        raise RoomGitError("Invalid branch name.")
    _check_lease(lease)
    top = await _top_level(workspace)
    if not await _has_origin(top):
        return {"pushed": False, "sha": None, "reason": "no_remote"}
    refused = await asyncio.to_thread(_push_refusal, top, commit)
    if refused is not None:
        return {
            "pushed": False,
            "sha": None,
            "reason": "secrets" if refused == "secrets" else "rejected",
        }
    reason = _push_reason(await asyncio.to_thread(_lease_push, top, commit, branch, lease))
    if reason is not None:
        return {"pushed": False, "sha": None, "reason": reason}
    return {"pushed": True, "sha": commit, "reason": None}


_MAX_MESSAGE_CHARS = 200
_ZERO_SHA = "0" * 40


def _check_branch(branch: str) -> None:
    if not _room_name(branch, _BRANCH) or branch.endswith("/") or "//" in branch:
        raise RoomGitError("Invalid branch name.")


async def _branch_commit(top: Path, branch: str) -> str | None:
    found = await asyncio.to_thread(
        _git_sync, ["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"], top
    )
    sha = found.stdout.strip()
    return sha if found.code == 0 and _SHA.fullmatch(sha) else None


async def checkpoint(workspace: Path, message: str = "handoff checkpoint") -> dict[str, Any]:
    """Commit everything in the worktree on its current branch so another agent can take over."""
    if not message or len(message) > _MAX_MESSAGE_CHARS or not message.isprintable():
        raise RoomGitError("Invalid checkpoint message.")
    top = await _top_level(workspace)
    branch = await asyncio.to_thread(_git_sync, ["symbolic-ref", "-q", "HEAD"], top)
    if branch.code != 0:
        raise RoomGitError("The agent's copy is not on a branch, so its work can't be saved.")
    unsaved = "Zof couldn't save the agent's work as a commit. Try again."
    added = await asyncio.to_thread(_git_sync, _ADD_WORK, top)
    if added.code != 0:
        raise RoomGitError(unsaved)
    staged = await asyncio.to_thread(_git_sync, ["diff", "--cached", "--quiet"], top)
    if staged.code not in (0, 1):
        raise RoomGitError(unsaved)
    if staged.code == 1:
        # Hooks are already off through _SAFE_CONFIG; signing would need a key nobody unlocks.
        committed = await asyncio.to_thread(
            _git_sync,
            ["-c", "commit.gpgsign=false", "commit", "--no-verify", "-q", "-m", message],
            top,
        )
        if committed.code != 0:
            # Unstage what Zof staged so the agent's copy isn't left half-saved.
            await asyncio.to_thread(_git_sync, ["reset", "-q"], top)
            raise RoomGitError(unsaved)
    head = await asyncio.to_thread(_git_sync, ["rev-parse", "--verify", "HEAD^{commit}"], top)
    if head.code != 0 or not _SHA.fullmatch(head.stdout.strip()):
        raise RoomGitError(unsaved)
    return {"commit": head.stdout.strip(), "created": staged.code == 1}


async def push_branch(workspace: Path, branch: str) -> dict[str, Any]:
    """Push the agent's own branch to ``origin`` as it is, never forcing over others' work."""
    _check_branch(branch)
    top = await _top_level(workspace)
    if await _branch_commit(top, branch) is None:
        raise RoomGitError("There is no branch with that name here.")
    if not await _has_origin(top):
        return {"pushed": False, "reason": "no_remote"}
    refused = await asyncio.to_thread(_push_refusal, top, f"refs/heads/{branch}")
    if refused is not None:
        return {"pushed": False, "reason": "secrets" if refused == "secrets" else "error"}
    ref = f"refs/heads/{branch}"
    result = await asyncio.to_thread(
        _git_sync, ["push", "--no-recurse-submodules", "origin", f"{ref}:{ref}"], top
    )
    if result.code == 0:
        return {"pushed": True, "reason": None}
    # The remote said no (out of date, or a server rule); anything else means it wasn't reached.
    refused = "[rejected]" in result.stderr or "[remote rejected]" in result.stderr
    return {"pushed": False, "reason": "rejected" if refused else "error"}


async def fetch_branch(workspace: Path, branch: str) -> dict[str, Any]:
    """Make the local *branch* match ``origin``'s, unless a worktree has it checked out."""
    _check_branch(branch)
    top = await _top_level(workspace)
    listed = await _git(["worktree", "list", "--porcelain"], top)
    if f"branch refs/heads/{branch}" in listed.splitlines():
        raise RoomGitError(
            "That branch is in use by an agent's copy here, so it can't be replaced."
        )
    if not await _has_origin(top):
        return {"fetched": False, "commit": None, "reason": "no_remote"}
    ref = f"refs/heads/{branch}"
    fetched = await asyncio.to_thread(
        _git_sync,
        ["fetch", "--no-tags", "--no-recurse-submodules", "origin", f"+{ref}:{ref}"],
        top,
    )
    commit = await _branch_commit(top, branch) if fetched.code == 0 else None
    if commit is None:
        return {"fetched": False, "commit": None, "reason": "error"}
    return {"fetched": True, "commit": commit, "reason": None}


async def branch_from(workspace: Path, commit: str, branch: str) -> dict[str, Any]:
    """Create *branch* at *commit* without checking it out anywhere."""
    if not _SHA.fullmatch(commit):
        raise RoomGitError("Invalid revision.")
    _check_branch(branch)
    top = await _top_level(workspace)
    known = await asyncio.to_thread(_git_sync, ["cat-file", "-e", f"{commit}^{{commit}}"], top)
    if known.code != 0:
        raise RoomGitError("That snapshot is not in this repository.")
    existing = await _branch_commit(top, branch)
    if existing == commit:
        return {"branch": branch, "commit": commit, "created": False}
    if existing is not None:
        raise RoomGitError("A branch with that name already exists. Pick another name.")
    # The zero old value makes the create atomic: it fails if the branch appeared meanwhile.
    made = await asyncio.to_thread(
        _git_sync, ["update-ref", f"refs/heads/{branch}", commit, _ZERO_SHA], top
    )
    if made.code != 0:
        raise RoomGitError("Zof couldn't make the branch. Try again.")
    return {"branch": branch, "commit": commit, "created": True}


def _conflict_lines(text: str) -> list[int] | None:
    """Where the first conflict sits in *text*: its first and last line, 1-based."""
    start = middle = None
    for number, line in enumerate(text.splitlines(), start=1):
        if start is None and line.startswith(_CONFLICT_START):
            start = number
        elif start is not None and line.startswith("======="):
            middle = number
            break
    if start is None or middle is None or middle <= start + 1:
        return None
    # The lines between "<<<<<<<" and "=======" are the conflicting lines as one side
    # has them, numbered as the file reads without the markers.
    return [start, middle - 2]


async def _pair_conflicts(top: Path, first: str, second: str) -> list[dict[str, Any]] | None:
    """Files *first* and *second* both changed in conflicting ways; ``None`` if git can't say."""
    merged = await asyncio.to_thread(
        _git_sync,
        ["merge-tree", "--write-tree", "--name-only", "--no-messages", first, second],
        top,
    )
    if merged.code == 0:
        return []
    if merged.code != 1:
        return None
    lines = merged.stdout.splitlines()
    if not lines or not _SHA.fullmatch(lines[0].strip()):
        return None
    tree = lines[0].strip()
    paths = list(dict.fromkeys(line for line in lines[1:] if line))
    files = []
    for path in paths[:MAX_FILES]:
        shown = await asyncio.to_thread(_git_sync, ["show", f"{tree}:{path}"], top)
        lines_at = _conflict_lines(shown.stdout) if shown.code == 0 else None
        files.append({"path": path, "lines": lines_at})
    return files


async def trial_merge(workspace: Path, prefix: str, keys: list[str]) -> dict[str, Any]:
    """Fetch every agent's shared turn and merge each pair in memory.

    Nothing in the checkout changes: ``git merge-tree --write-tree`` only writes
    objects. ``checked`` is false when there is no remote or git can't merge this
    way, so a caller never reads that as "no conflicts".
    """
    if not _room_name(prefix, _PUBLISH_PREFIX):
        raise RoomGitError("Invalid branch name.")
    if len(keys) > MAX_TRIAL_AGENTS or not all(_room_name(key, _AGENT_KEY) for key in keys):
        raise RoomGitError("Invalid agent name.")
    top = await _top_level(workspace)
    unchecked: dict[str, Any] = {"checked": False, "heads": {}, "missing": [], "pairs": []}
    if not await _has_origin(top):
        return {**unchecked, "reason": "no_remote"}
    local = f"refs/neutral/remote/{prefix}"
    fetched = await asyncio.to_thread(
        _git_sync,
        [
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--prune",
            "origin",
            f"+refs/heads/{prefix}*:{local}*",
        ],
        top,
    )
    if fetched.code != 0:
        return {**unchecked, "reason": "fetch"}
    heads: dict[str, str] = {}
    for key in keys:
        found = await asyncio.to_thread(
            _git_sync, ["rev-parse", "--verify", "--quiet", f"{local}{key}^{{commit}}"], top
        )
        if found.code == 0 and _SHA.fullmatch(found.stdout.strip()):
            heads[key] = found.stdout.strip()
    missing = [key for key in keys if key not in heads]
    pairs = []
    ordered = list(heads.items())
    for index, (first, first_sha) in enumerate(ordered):
        for second, second_sha in ordered[index + 1 :]:
            files = await _pair_conflicts(top, first_sha, second_sha)
            if files is None:
                return {**unchecked, "reason": "git"}
            if files:
                pairs.append({"a": first, "b": second, "paths": files})
    return {"checked": True, "heads": heads, "missing": missing, "pairs": pairs}


async def local_trial_merge(workspace: Path, room: str, keys: list[str]) -> dict[str, Any]:
    """Merge each pair of agents' last snapshots in memory, with no remote and no fetch.

    Snapshot refs ``refs/neutral/<room>/<key>`` are shared by every worktree of the
    repository, so agents on this computer are checked even when push is off.
    """
    if not _room_name(room, _AGENT_KEY):
        raise RoomGitError("Invalid room name.")
    if len(keys) > MAX_TRIAL_AGENTS or not all(_room_name(key, _AGENT_KEY) for key in keys):
        raise RoomGitError("Invalid agent name.")
    top = await _top_level(workspace)
    heads: dict[str, str] = {}
    for key in keys:
        found = await asyncio.to_thread(
            _git_sync,
            ["rev-parse", "--verify", "--quiet", f"refs/neutral/{room}/{key}^{{commit}}"],
            top,
        )
        if found.code == 0 and _SHA.fullmatch(found.stdout.strip()):
            heads[key] = found.stdout.strip()
    pairs = []
    ordered = list(heads.items())
    for index, (first, first_sha) in enumerate(ordered):
        for second, second_sha in ordered[index + 1 :]:
            files = await _pair_conflicts(top, first_sha, second_sha)
            if files is None:
                # Git couldn't merge this way: never read that as "no conflicts".
                return {
                    "checked": False,
                    "local": True,
                    "reason": "git",
                    "heads": {},
                    "missing": [],
                    "pairs": [],
                }
            if files:
                pairs.append({"a": first, "b": second, "paths": files})
    missing = [key for key in keys if key not in heads]
    return {"checked": True, "local": True, "heads": heads, "missing": missing, "pairs": pairs}


async def _line_counts(top: Path, before: str, after: str) -> dict[str, int]:
    """How many files differ between two trees, and the lines added and removed."""
    shown = await _git(["diff", "--numstat", "-z", "--no-renames", before, after, "--"], top)
    counts = {"files": 0, "added": 0, "removed": 0}
    for row in shown.split("\x00"):
        added, _, rest = row.partition("\t")
        removed, tab, _path = rest.partition("\t")
        if not tab:
            continue
        counts["files"] += 1
        # Git prints "-" for a binary file, which has no lines to count.
        counts["added"] += int(added) if added.isdigit() else 0
        counts["removed"] += int(removed) if removed.isdigit() else 0
    return counts


async def _names_github(top: Path) -> bool:
    """Whether any remote of *top* is, or may be, a GitHub repository Zof could check."""
    from zof_neutral.host.workspace_git.context import sanitize_remote_url

    for remote in (await _git(["remote"], top)).splitlines():
        # Reads no network: it prints the address after the user's own URL shorthands.
        url = (await _git(["ls-remote", "--get-url", "--", remote], top)).strip()
        identity = sanitize_remote_url(url)
        host = identity.host if identity is not None else ""
        # A name with no dot is an SSH alias, which only the user's SSH settings can resolve.
        if host and (host == "github.com" or host.endswith(".github.com") or "." not in host):
            return True
    return False


def _without_secrets(top: Path, base: str, work: str) -> tuple[str, list[str]]:
    """*work*'s tree with every secret-looking file put back as *base* has it, and those paths."""
    names = _git_sync(
        ["diff", "--name-only", "-z", "--no-renames", base, work, "--", *SECRETS], top
    )
    tree = _git_sync(["rev-parse", "--verify", f"{work}^{{tree}}"], top)
    if names.code != 0 or tree.code != 0:
        raise RoomGitError("Git couldn't read the agents' work.")
    withheld = sorted({path for path in names.stdout.split("\0") if path})
    if not withheld:
        return tree.stdout.strip(), []
    with tempfile.TemporaryDirectory(prefix="neutral-secrets-") as scratch:
        index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        for args in (["read-tree", work], ["reset", "-q", base, "--", *SECRETS]):
            if _git_sync(args, top, env=index).code != 0:
                raise RoomGitError("Git couldn't read the agents' work.")
        written = _git_sync(["write-tree"], top, env=index)
    if written.code != 0:
        raise RoomGitError("Git couldn't read the agents' work.")
    return written.stdout.strip(), withheld[:MAX_PATHS]


UNLANDED_CHANGES = (
    "Land is blocked: the room's folder has uncommitted changes no agent in the room made"
)
UNLANDED_HOW = (
    "If that's your own work in progress, commit it or set it aside with `git stash -u`, "
    "then press Land again."
)
_UNLANDED_NAMED = 3


def _unlanded_changes(status: str) -> RoomGitError:
    """Land never mixes in work no agent made; name some of it and say how to set it aside."""
    paths = [line[3:].strip() for line in status.splitlines() if len(line) > 3]
    named = ", ".join(paths[:_UNLANDED_NAMED])
    more = len(paths) - _UNLANDED_NAMED
    if more > 0:
        named += f" and {more} more"
    return RoomGitError(f"{UNLANDED_CHANGES} ({named}). {UNLANDED_HOW}")


async def combine_local(workspace: Path, folder: Path, commits: dict[str, str]) -> dict[str, Any]:
    """Combine agents' snapshots onto the room folder's commit; the folder isn't touched.

    ``checked`` is true only when git compared every pair of agents, and every agent with
    the folder. ``commit`` is set only when all of it merges cleanly and changes something.

    :param commits: Each agent's snapshot commit, by agent key.
    """
    if len(commits) > MAX_TRIAL_AGENTS:
        raise RoomGitError(f"Land can combine at most {MAX_TRIAL_AGENTS} agents' work.")
    if not all(_room_name(key, _AGENT_KEY) for key in commits) or not all(
        _SHA.fullmatch(commit) for commit in commits.values()
    ):
        raise RoomGitError("Invalid agent name or revision.")
    top = await asyncio.to_thread(_land_folder, workspace, folder)
    status = await _git(_FOLDER_STATUS, top)
    if status.strip():
        raise _unlanded_changes(status)
    head = (await _git(["rev-parse", "--verify", "HEAD^{commit}"], top)).strip()
    head_tree = (await _git(["rev-parse", "HEAD^{tree}"], top)).strip()
    branch = await asyncio.to_thread(
        _git_sync, ["symbolic-ref", "--quiet", "--short", "HEAD"], top
    )
    result: dict[str, Any] = {
        "checked": False,
        "head": head,
        "branch": branch.stdout.strip() if branch.code == 0 else "",
        "github": await _names_github(top),
        "agents": {},
        "pairs": [],
        "behind": [],
        "commit": None,
        # Secret-looking files the agents changed, which Land leaves out.
        "withheld": [],
    }
    work: dict[str, str] = {}
    for key, commit in commits.items():
        found = await asyncio.to_thread(_git_sync, ["cat-file", "-e", f"{commit}^{{commit}}"], top)
        if found.code != 0:
            raise RoomGitError("An agent's change is not in the room folder's repository.")
        merged = await asyncio.to_thread(
            _git_sync, ["merge-tree", "--write-tree", "--no-messages", head, commit], top
        )
        if merged.code == 0:
            tree = merged.stdout.strip()
            if tree == head_tree:
                # Nothing new: the agent changed nothing, or all of it already landed.
                continue
            shown, _ = await asyncio.to_thread(_without_secrets, top, head_tree, tree)
            result["agents"][key] = await _line_counts(top, head_tree, shown)
        else:
            files = await _pair_conflicts(top, head, commit)
            if not files:
                return {**result, "reason": "git"}
            result["behind"].append({"key": key, "paths": files})
        work[key] = commit
    ordered = list(work.items())
    for index, (first, first_commit) in enumerate(ordered):
        for second, second_commit in ordered[index + 1 :]:
            files = await _pair_conflicts(top, first_commit, second_commit)
            if files is None:
                return {**result, "reason": "git"}
            if files:
                result["pairs"].append({"a": first, "b": second, "paths": files})
    result["checked"] = True
    if result["pairs"] or result["behind"] or not work:
        return result
    combined = await combine(top, [head, *work.values()])
    if combined["conflicts"]:
        # Each pair merges, but not all of them together.
        key = next(key for key, commit in ordered if commit == combined["conflicting"])
        paths = [{"path": path, "lines": None} for path in combined["conflicts"]]
        result["behind"].append({"key": key, "paths": paths})
        return result
    commit = str(combined["commit"])
    tree, withheld = await asyncio.to_thread(_without_secrets, top, head, commit)
    if withheld:
        result["withheld"] = withheld
        if tree == head_tree:
            return {**result, "agents": {}}
        # One commit on the folder's head, so the left-out files aren't even in its history.
        commit = (
            await _git(
                ["commit-tree", tree, "-p", head, "-m", "Combine room agents"], top, env=_IDENTITY
            )
        ).strip()
    return {
        **result,
        "commit": commit,
        "tree": tree,
        "total": await _line_counts(top, head_tree, tree),
    }


async def changed_paths(workspace: Path, before: str, after: str) -> list[str]:
    """The paths *after* changed relative to *before*, at most :data:`MAX_PATHS`."""
    if not (_SHA.fullmatch(before) and _SHA.fullmatch(after)):
        raise RoomGitError("Invalid revision.")
    top = await _top_level(workspace)
    names = await _git(["diff", "--name-only", "--no-renames", before, after, "--"], top)
    return [line for line in names.splitlines() if line][:MAX_PATHS]


MAX_WORK_FILES = 500
_STATUS_WORDS = {"A": "added", "D": "deleted"}


def _parse_work(output: str) -> list[dict[str, Any]]:
    """``git diff --raw --numstat -z``: every file's status, then its line counts."""
    tokens = output.split("\x00")
    files: dict[str, dict[str, Any]] = {}
    index = 0
    while index < len(tokens) - 1:
        token = tokens[index]
        if token.startswith(":"):
            path = tokens[index + 1]
            if path:
                fields = token.split(" ")
                files[path] = {
                    "path": path,
                    "change": _STATUS_WORDS.get(fields[-1], "modified"),
                    # The file's new content id, so a reader reloads only files that changed.
                    "version": fields[3] if len(fields) == 5 else "",
                    "additions": None,
                    "deletions": None,
                }
            index += 2
            continue
        added, _, rest = token.partition("\t")
        removed, _, path = rest.partition("\t")
        if path in files:
            # Binary files keep no line counts.
            files[path]["additions"] = int(added) if added.isdigit() else None
            files[path]["deletions"] = int(removed) if removed.isdigit() else None
        index += 1
    return list(files.values())


def _work_start_sync(
    top: Path, commit: str, room_head: str | None, starts: list[str], last_turn: str | None
) -> str | None:
    """Where the agent's unlanded work starts: its newest fork, or its last landed turn."""
    nearest: tuple[int, str] | None = None
    for start in [*([room_head] if room_head else []), *starts]:
        fork = _git_sync(["merge-base", commit, start], top)
        base = fork.stdout.strip()
        if fork.code != 0 or not _SHA.fullmatch(base):
            continue
        ahead = _git_sync(["rev-list", "--count", f"{base}..{commit}"], top).stdout.strip()
        if ahead.isdigit() and (nearest is None or int(ahead) < nearest[0]):
            nearest = (int(ahead), base)
    if nearest is None:
        return None
    base = nearest[1]
    if room_head is None or last_turn is None:
        return base
    # Landed, but the agent's branch isn't moved onto it until its next turn.
    if _git_sync(
        ["merge-base", "--is-ancestor", last_turn, base], top
    ).code == 1 and _landed_already(top, base, last_turn, room_head):
        return last_turn
    return base


async def _room_head(folder: object) -> str | None:
    """The commit the room's folder is on; only Land moves it."""
    if not isinstance(folder, str) or not folder:
        return None
    path = _resolved(Path(folder), "The room's folder is not available on its host.")
    return (await _git(["rev-parse", "--verify", "HEAD^{commit}"], await _top_level(path))).strip()


async def _work_start(
    top: Path, room: str, key: str, commit: str, room_head: str | None, base: str
) -> str | None:
    if not _room_name(room, _AGENT_KEY):
        raise RoomGitError("Invalid room name.")
    if base and (not _BASE.fullmatch(base) or base.startswith("-")):
        raise RoomGitError("Invalid base branch.")
    ref = await asyncio.to_thread(
        _git_sync,
        ["rev-parse", "--verify", "--quiet", f"refs/neutral/{room}/{key}^{{commit}}"],
        top,
    )
    last_turn = ref.stdout.strip() if ref.code == 0 else ""
    return await asyncio.to_thread(
        _work_start_sync,
        top,
        commit,
        room_head,
        [base, f"origin/{base}"] if base else [],
        last_turn if _SHA.fullmatch(last_turn) else None,
    )


async def room_work(
    workspace: Path, room: str, commits: object, folder: object = None, base: str = ""
) -> dict[str, Any]:
    """What each agent's commit changes that hasn't landed in the room's folder yet."""
    if (
        not isinstance(commits, dict)
        or not commits
        or len(commits) > MAX_TRIAL_AGENTS
        or not all(
            isinstance(key, str)
            and _AGENT_KEY.fullmatch(key)
            and isinstance(commit, str)
            and _SHA.fullmatch(commit)
            for key, commit in commits.items()
        )
    ):
        raise RoomGitError("Invalid revision.")
    top = await _top_level(workspace)
    room_head = await _room_head(folder)
    work: dict[str, Any] = {}
    for key, commit in commits.items():
        start = await _work_start(top, room, key, commit, room_head, base)
        if start is None:
            # Never guess: an unknown start would blame the agent for the whole repository.
            work[key] = {"error": "Git couldn't tell where this agent's work starts."}
            continue
        changed = await asyncio.to_thread(
            _git_sync,
            [
                "diff",
                "--raw",
                "--no-abbrev",
                "--numstat",
                "-z",
                "--no-renames",
                "--no-ext-diff",
                "--no-textconv",
                start,
                commit,
                "--",
            ],
            top,
        )
        if changed.code != 0:
            work[key] = {"error": "Git couldn't read this agent's changes."}
            continue
        files = _parse_work(changed.stdout)
        work[key] = {
            "commit": commit,
            "base": start,
            "files": files[:MAX_WORK_FILES],
            "more": max(0, len(files) - MAX_WORK_FILES),
        }
    return {"work": work}


MAX_FILE_BYTES = 1024 * 1024
_MAX_PATH_CHARS = 4096


def _valid_file_path(path: str) -> bool:
    if not path or len(path) > _MAX_PATH_CHARS or path.startswith(("/", "-")):
        return False
    if "\x00" in path or "\\" in path:
        return False
    # Git reads "<commit>:./x" relative to the working folder; only plain segments are allowed.
    return all(part not in ("", ".", "..") for part in path.split("/"))


async def file_at(workspace: Path, commit: str, path: str) -> dict[str, Any]:
    """*path* as *commit* has it; a link gives its target text and is never followed."""
    if not _SHA.fullmatch(commit):
        raise RoomGitError("Invalid revision.")
    if not _valid_file_path(path):
        raise RoomGitError("Invalid file path.")
    top = await _top_level(workspace)
    known = await asyncio.to_thread(_git_sync, ["cat-file", "-e", f"{commit}^{{commit}}"], top)
    if known.code != 0:
        raise RoomGitError("That snapshot is not in this repository.")
    # Literal paths and no replace objects: the bytes shown are exactly the snapshot's.
    plain = {"GIT_LITERAL_PATHSPECS": "1", "GIT_NO_REPLACE_OBJECTS": "1"}
    listed = await asyncio.to_thread(
        _git_sync, ["ls-tree", "-l", "-z", commit, "--", path], top, env=plain
    )
    if listed.code != 0:
        raise RoomGitError("git ls-tree failed")
    entry = next(
        (line for line in listed.stdout.split("\x00") if line.partition("\t")[2] == path), None
    )
    if entry is None:
        return {"text": None, "binary": False, "missing": True}
    mode, kind, sha, size = entry.partition("\t")[0].split()
    if mode == "160000":
        raise RoomGitError("That path is a submodule, not a file.")
    if kind != "blob" or not _SHA.fullmatch(sha):
        raise RoomGitError("That path is a folder, not a file.")
    if not size.isdigit() or int(size) > MAX_FILE_BYTES:
        raise RoomGitError("This file is too large to show.")
    read = await asyncio.to_thread(_run_git, ["cat-file", "blob", sha], top, plain, _TIMEOUT_S)
    if read.returncode != 0:
        raise RoomGitError("git cat-file failed")
    data = read.stdout
    if b"\x00" in data:
        return {"text": None, "binary": True, "missing": False}
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return {"text": None, "binary": True, "missing": False}
    return {"text": text, "binary": False, "missing": False}


_ROOM_SLUG = re.compile(r"[a-z0-9-]{1,40}")


def _git_top(path: Path) -> Path | None:
    result = _git_sync(["rev-parse", "--show-toplevel"], path)
    return Path(result.stdout.strip()).resolve() if result.code == 0 else None


def _room_folder_sync(workspace: Path, slug: str) -> dict[str, Any]:
    if not _ROOM_SLUG.fullmatch(slug) or slug.startswith("-"):
        raise RoomGitError("Invalid room name.")
    try:
        return _checked_room_folder(workspace, slug)
    except (OSError, RuntimeError, ValueError) as exc:
        # A link loop or a path the disk can't stat (too long, no permission) is refused.
        raise RoomGitError("Zof couldn't read the room's folder on its host.") from exc


def _checked_room_folder(workspace: Path, slug: str) -> dict[str, Any]:
    workspace = _resolved(workspace, "The room's workspace is not available on its host.")
    if not workspace.is_dir():
        raise RoomGitError("The room's workspace is not available on its host.")
    inside = _git_sync(["rev-parse", "--is-inside-work-tree"], workspace)
    if inside.code == 0:
        top = _git_top(workspace)
        if inside.stdout.strip() != "true" or top is None:
            raise RoomGitError("The room's workspace is inside a Git folder agents can't use.")
        # Lets the server tell an empty repository from a missing base branch. Any branch
        # counts: HEAD may name an unborn branch while others have commits.
        branch = _git_sync(["for-each-ref", "--count=1", "--format=%(refname)", "refs/heads"], top)
        # The hint is optional: if git can't list branches the folder still works.
        hint = {"has_commit": bool(branch.stdout.strip())} if branch.code == 0 else {}
        return {"folder": str(workspace), "toplevel": str(top), "created": False, **hint}
    # Only a plain "no repository here" means not git; other errors must not nest a new repo.
    if "not a git repository (or any" not in inside.stderr:
        raise RoomGitError("Git couldn't read the room's workspace.")
    folder = workspace / "rooms" / slug
    # A link must not carry the room folder outside the workspace.
    inside_rooms = _resolved(folder, f"rooms/{slug} must be a folder inside the room's workspace.")
    if inside_rooms.parent != workspace / "rooms" or (workspace / "rooms").is_symlink():
        raise RoomGitError(f"rooms/{slug} must be a folder inside the room's workspace.")
    taken = f"A folder named rooms/{slug} already exists and isn't a room folder."
    created = not folder.exists()
    if created:
        try:
            folder.mkdir(parents=True)
        except OSError as exc:
            raise RoomGitError("Zof couldn't make the room's folder on its host.") from exc
        # An empty template copies no hooks into the new repository.
        if _git_sync(["init", "--template=", "-b", "main"], folder).code != 0:
            raise RoomGitError("Git couldn't make the room's folder.")
    elif not folder.is_dir() or _git_top(folder) != folder:
        raise RoomGitError(taken)
    if _git_sync(["rev-parse", "--verify", "--quiet", "HEAD^{commit}"], folder).code != 0:
        # Also finishes a folder an interrupted earlier call left without its first commit.
        baseline = ["-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "Room folder"]
        if _git_sync(baseline, folder).code != 0:
            raise RoomGitError("Git couldn't make the room's folder.")
    return {"folder": str(folder), "toplevel": str(folder), "created": created, "has_commit": True}


async def room_folder(workspace: Path, slug: str) -> dict[str, Any]:
    """The git folder a room's agents branch from: the workspace if git, else ``rooms/<slug>``."""
    return await asyncio.to_thread(_room_folder_sync, workspace, slug)


def _remove_tree(path: Path) -> None:
    import shutil

    shutil.rmtree(path, ignore_errors=True)


def _resolved(path: Path, refusal: str, *, home: bool = False) -> Path:
    # Link loops, NUL bytes and names that aren't text are bad input, not a runner crash.
    try:
        return (path.expanduser() if home else path).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise RoomGitError(refusal) from exc


def _land_folder(workspace: Path, folder: Path) -> Path:
    """The folder Land may write: the workspace's toplevel or its own ``rooms/<slug>`` repo."""
    try:
        return _checked_land_folder(workspace, folder)
    except (OSError, ValueError) as exc:
        # A folder the disk can't stat (too long, no permission) is refused, never a crash.
        raise RoomGitError("The folder to land into must be the room's folder.") from exc


def _checked_land_folder(workspace: Path, folder: Path) -> Path:
    workspace = _resolved(workspace, "The room's workspace is not available on its host.")
    if not workspace.is_dir():
        raise RoomGitError("The room's workspace is not available on its host.")
    target = _resolved(folder, "The folder to land into must be the room's folder.")
    if target.is_dir():
        if target == _git_top(workspace):
            return target
        rooms = workspace / "rooms"
        if (
            target.parent == rooms
            and not rooms.is_symlink()
            and _ROOM_SLUG.fullmatch(target.name)
            and not target.name.startswith("-")
            and _git_top(target) == target
        ):
            return target
    raise RoomGitError("The folder to land into must be the room's folder.")


_MAX_LAND_MESSAGE = 5000
_LAND_EMAIL = re.compile(r"[^\s<>@]{1,64}@[^\s<>@]{1,190}")
_DEFAULT_LANDER = ("Neutral user", "neutral-user@neutral.invalid")
# Which combined commit each one-commit Land squashed, so agents see their work landed.
_LANDED_FROM = "refs/neutral/landed-from/"
# Only recent Lands matter to an agent catching up; older records are pruned.
_KEEP_LANDED_FROM = 20


def _land_message(message: object) -> str:
    if (
        not isinstance(message, str)
        or not message.strip()
        or len(message) > _MAX_LAND_MESSAGE
        or "\x00" in message
    ):
        raise RoomGitError("Invalid Land message.")
    return message.strip() + "\n"


def _lander(top: Path, author: object) -> tuple[str, str]:
    """Who the Land commit names: the person who landed, else the folder's git identity."""
    if author is not None:
        name = author.get("name") if isinstance(author, dict) else None
        email = author.get("email") if isinstance(author, dict) else None
        if (
            not isinstance(name, str)
            or not isinstance(email, str)
            or not name.strip()
            or len(name) > 120
            or not name.isprintable()
            or "<" in name
            or ">" in name
            or not _LAND_EMAIL.fullmatch(email)
        ):
            raise RoomGitError("Invalid Land author.")
        return name.strip(), email
    found = [_git_sync(["config", "--get", key], top) for key in ("user.name", "user.email")]
    name, email = (result.stdout.strip() for result in found)
    if all(result.code == 0 for result in found) and name and _LAND_EMAIL.fullmatch(email):
        return name, email
    return _DEFAULT_LANDER


def _squash(
    top: Path, commit: str, tree: str, expected_head: str, message: str, author: object
) -> str:
    """One commit on *expected_head* with *commit*'s files, by the person who landed."""
    name, email = _lander(top, author)
    identity = {
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": name,
        "GIT_COMMITTER_EMAIL": email,
    }
    made = _git_sync(
        ["commit-tree", tree, "-p", expected_head, "-m", message],
        top,
        env=identity,
    )
    squashed = made.stdout.strip()
    if made.code != 0 or not _SHA.fullmatch(squashed):
        raise RoomGitError("Git couldn't land the work in the room folder.")
    # Kept only so catch-up knows the agents' snapshots landed; failure loses nothing else.
    _git_sync(["update-ref", f"{_LANDED_FROM}{squashed}", commit], top)
    _prune_landed_from(top, squashed)
    return squashed


def _prune_landed_from(top: Path, newest: str) -> None:
    """Keep the records of the newest Lands on *newest*'s history; drop the rest."""
    listed = _git_sync(["for-each-ref", "--format=%(refname:lstrip=3)", _LANDED_FROM], top)
    history = _git_sync(["rev-list", "--first-parent", "-n", "5000", newest], top)
    if listed.code != 0 or history.code != 0:
        return
    recorded = set(listed.stdout.split())
    kept = [sha for sha in history.stdout.split() if sha in recorded][:_KEEP_LANDED_FROM]
    for sha in recorded.difference(kept):
        if _SHA.fullmatch(sha):
            _git_sync(["update-ref", "-d", f"{_LANDED_FROM}{sha}"], top)


def _land_sync(
    workspace: Path,
    folder: Path,
    commit: str,
    expected_head: str,
    message: object = None,
    author: object = None,
) -> dict[str, Any]:
    if not (_SHA.fullmatch(commit) and _SHA.fullmatch(expected_head)):
        raise RoomGitError("Invalid revision.")
    text = None if message is None else _land_message(message)
    top = _land_folder(workspace, folder)
    unreadable = RoomGitError("Git couldn't read the room folder.")
    status = _git_sync(_FOLDER_STATUS, top)
    if status.code != 0:
        raise unreadable
    if status.stdout.strip():
        raise _unlanded_changes(status.stdout)
    head = _git_sync(["rev-parse", "--verify", "HEAD^{commit}"], top)
    if head.code != 0:
        raise unreadable
    if head.stdout.strip() != expected_head:
        raise RoomGitError("The room folder moved since Land started. Run Land again.")
    branch = _git_sync(["symbolic-ref", "--quiet", "--short", "HEAD"], top)
    name = branch.stdout.strip()
    if branch.code != 0 or not name:
        raise RoomGitError("The room folder isn't on a branch. Check out its branch first.")
    if _git_sync(["cat-file", "-e", f"{commit}^{{commit}}"], top).code != 0:
        raise RoomGitError("The agents' combined work isn't in the room folder. Run Land again.")
    descends = _git_sync(["merge-base", "--is-ancestor", expected_head, commit], top)
    if descends.code == 1:
        raise RoomGitError(
            f"The agents' work doesn't start from {name}. Set the room's base branch to {name}."
        )
    if descends.code != 0:
        raise unreadable
    tree, withheld = _without_secrets(top, expected_head, commit)
    if (
        withheld
        and tree == _git_sync(["rev-parse", f"{expected_head}^{{tree}}"], top).stdout.strip()
    ):
        raise RoomGitError(
            "The work only changes files that look like secrets, so nothing landed."
        )
    if withheld and text is None:
        # A fast-forward would bring the left-out files in with the agents' history.
        text = "Land the room's work"
    target = commit if text is None else _squash(top, commit, tree, expected_head, text, author)
    merged = _git_sync(["merge", "--ff-only", "--no-autostash", "--no-stat", target], top)
    landed = _git_sync(["rev-parse", "--verify", "HEAD^{commit}"], top)
    if merged.code != 0 or landed.code != 0 or landed.stdout.strip() != target:
        raise RoomGitError("Git couldn't land the work in the room folder.")
    left_out = {"withheld": withheld} if withheld else {}
    if text is None:
        return {"landed": commit, "branch": name}
    return {"landed": target, "combined": commit, "branch": name, **left_out}


async def land(
    workspace: Path,
    folder: Path,
    commit: str,
    expected_head: str,
    *,
    message: object = None,
    author: object = None,
) -> dict[str, Any]:
    """Land *commit* on the room folder's branch if nothing moved since *expected_head*.

    With *message*, its files land as one commit by *author*; without, the branch fast-forwards.
    """
    return await asyncio.to_thread(
        _land_sync, workspace, folder, commit, expected_head, message, author
    )


_MAX_NAME_BYTES = 255
# Pathspec magic and wildcards must never widen a restore beyond the named files.
_LITERAL = {"GIT_LITERAL_PATHSPECS": "1"}


def _restore_paths(paths: object) -> list[str]:
    if not isinstance(paths, list) or not paths or len(paths) > MAX_PATHS:
        raise RoomGitError(f"Choose between 1 and {MAX_PATHS} files to restore.")
    chosen: list[str] = []
    for path in paths:
        if (
            not isinstance(path, str)
            or not path
            or len(path) > _MAX_PATH_CHARS
            or path.startswith(("/", "-"))
            or "\x00" in path
            or "\\" in path
            or any(part in ("", ".", "..") or part.lower() == ".git" for part in path.split("/"))
            or not _encodable_name(path)
        ):
            raise RoomGitError("Each file must be a path inside the agent's copy.")
        if path not in chosen:
            chosen.append(path)
    return chosen


def _encodable_name(path: str) -> bool:
    # Names the disk can't hold would crash the file checks instead of refusing.
    try:
        return all(len(part.encode("utf-8")) <= _MAX_NAME_BYTES for part in path.split("/"))
    except UnicodeEncodeError:
        return False


def _exact_name(top: Path, path: str) -> bool:
    folder = top
    for part in path.split("/"):
        try:
            if part not in os.listdir(folder):
                return False
        except OSError:
            return False
        folder = folder / part
    return True


def _sort_restore_path(
    top: Path,
    path: str,
    in_head: dict[str, str],
    in_index: dict[str, str],
    tracked: list[str],
    untracked: list[Path],
    missing: list[str],
) -> None:
    target = top / path
    # Every folder on the way must be a real folder inside the copy, never a link out.
    if target.parent.resolve() != top / Path(path).parent:
        raise RoomGitError(f"{path} is not inside the agent's copy.")
    if in_head.get(path) == "tree" or (target.is_dir() and not target.is_symlink()):
        raise RoomGitError(f"{path} is a folder; choose the files in it.")
    if path in in_head or path in in_index:
        tracked.append(path)
    elif os.path.lexists(target):
        # On a case-blind disk another spelling can reach a tracked file; never delete it.
        if not _exact_name(top, path):
            raise RoomGitError(f"{path} doesn't match a file's exact name.")
        untracked.append(target)
    else:
        missing.append(path)


def _restore_sync(workspace: Path, paths: list[str], source: str = "HEAD") -> dict[str, list[str]]:
    if not workspace.is_dir():
        raise RoomGitError("The agent's workspace is not available on its host.")
    top_result = _git_sync(["rev-parse", "--show-toplevel"], workspace)
    if top_result.code != 0:
        raise RoomGitError("git rev-parse failed")
    top = Path(top_result.stdout.strip()).resolve()

    def names(args: list[str]) -> dict[str, str]:
        # Literal pathspecs, so a name never widens into a wildcard match.
        result = _git_sync([*args, "--", *paths], top, env=_LITERAL)
        if result.code != 0:
            raise RoomGitError(f"git {args[0]} failed")
        found: dict[str, str] = {}
        for entry in result.stdout.split("\x00"):
            meta, _, name = entry.partition("\t")
            if name:
                found[name] = meta.split()[1]
        return found

    in_head = names(["ls-tree", "-z", source])
    in_index = names(["ls-files", "-z", "--stage"])
    tracked: list[str] = []
    untracked: list[Path] = []
    missing: list[str] = []
    for path in paths:
        try:
            _sort_restore_path(top, path, in_head, in_index, tracked, untracked, missing)
        except (OSError, RuntimeError) as exc:
            # A path the disk refuses, or a link loop, is a bad choice, not a runner crash.
            raise RoomGitError("A chosen file can't be read in the agent's copy.") from exc
    if tracked:
        result = _git_sync(
            ["restore", f"--source={source}", "--staged", "--worktree", "--", *tracked],
            top,
            env=_LITERAL,
        )
        if result.code != 0:
            raise RoomGitError("Git couldn't restore the files.")
    for target in untracked:
        try:
            target.unlink()
        except OSError as exc:
            raise RoomGitError("Zof couldn't remove a new file in the agent's copy.") from exc
    return {"restored": [path for path in paths if path not in missing], "missing": missing}


async def restore(workspace: Path, paths: object) -> dict[str, list[str]]:
    """Put the named files back as the last commit has them; new files are removed."""
    chosen = _restore_paths(paths)
    return await asyncio.to_thread(_restore_sync, workspace, chosen)


_WORK_MOVED = "This agent's files changed since you looked, so nothing was undone. Look again."


def _undo_sync(
    top: Path, paths: list[str], source: str, expected: str, head: str
) -> dict[str, Any]:
    if _rebase_in_progress(top):
        raise RoomGitError("Git is in the middle of a rebase in this agent's copy. Try later.")

    def changed(before: str, after: str) -> set[str]:
        found = _git_sync(
            ["diff", "--name-only", "-z", "--no-renames", before, after, "--", *paths],
            top,
            env=_LITERAL,
        )
        if found.code != 0:
            raise RoomGitError("Git couldn't compare this agent's files.")
        return {path for path in found.stdout.split("\x00") if path}

    # Only files listed as this agent's work: never an ignored file such as local settings.
    if changed(source, expected) != set(paths) or changed(expected, _tree_now(top, head)):
        raise RoomGitError(_WORK_MOVED)
    # Keeps the undone version in the repository, so nothing is lost for good.
    kept = _git_sync(["update-ref", f"refs/neutral/undone/{expected}", expected], top)
    if kept.code != 0:
        raise RoomGitError("Git couldn't save this agent's files first, so nothing was undone.")
    before = _tree_now(top, head)
    try:
        done = _restore_sync(top, paths, source)
    except RoomGitError as exc:
        if _tree_now(top, head) != before:
            raise RoomGitError(
                "Git stopped partway, so only some files went back. Check the list first."
            ) from exc
        raise
    # Landed work the agent isn't moved onto yet: its last turn must stay the landed one.
    landed = _git_sync(["merge-base", "--is-ancestor", source, head], top).code != 0
    return {"undone": done["restored"], "landed": landed}


async def undo_work(
    workspace: Path, room: str, key: str, commit: str, paths: object, folder: object, base: str
) -> dict[str, Any]:
    """Put *paths* in an agent's copy back to before its unlanded work, if nothing moved.

    *commit* is the work a person was shown; the room's own folder is always refused.
    """
    chosen = _restore_paths(paths)
    if not _SHA.fullmatch(commit) or not _AGENT_KEY.fullmatch(key):
        raise RoomGitError("Invalid revision.")
    top = (await _top_level(workspace)).resolve()
    room_head = await _room_head(folder)
    if room_head is None or top == (await _top_level(Path(str(folder)))).resolve():
        raise RoomGitError("The room's folder changes only through Land.")
    known = await asyncio.to_thread(_git_sync, ["cat-file", "-e", f"{commit}^{{commit}}"], top)
    if known.code != 0:
        raise RoomGitError(_WORK_MOVED)
    start = await _work_start(top, room, key, commit, room_head, base)
    if start is None:
        raise RoomGitError("Git couldn't tell where this agent's work starts.")
    head = (await _git(["rev-parse", "--verify", "HEAD^{commit}"], top)).strip()
    return await asyncio.to_thread(_undo_sync, top, chosen, start, commit, head)


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except (ValueError, RecursionError):
        # A body nested too deep to parse is bad input like any other.
        data = None
    return data if isinstance(data, dict) else {}


def _collaboration_off() -> JSONResponse:
    return JSONResponse(
        status_code=409, content={"error": "room_git", "detail": COLLABORATION_OFF}
    )


def register_neutral_room_routes(
    app: FastAPI, workspace_for: Any, *, features: FeatureFlags | None = None
) -> None:
    """Serve the room Git steps for a session's own workspace on this runner.

    :param workspace_for: ``async (session_id) -> str | None``, the session's workspace.
    """
    # The routes stay registered while off: a 404 would read as an older runner.
    local = (features or resolve_feature_flags()).enabled(Feature.ROOM_COLLABORATION)

    def collaboration(request: Request) -> bool:
        # The server decides. An older server sends nothing, so this computer's own flag answers.
        return request.headers.get(ROOMS_ON_HEADER) == "on" or local

    _register_ask_tree_routes(app, workspace_for, collaboration)
    from zof_neutral.runner.neutral_room_carry import register_carry_route

    register_carry_route(app, workspace_for, collaboration)
    from zof_neutral.runner.neutral_room_import import register_import_route

    register_import_route(app, workspace_for, collaboration)
    from zof_neutral.runner.neutral_room_take import register_take_route

    register_take_route(app, workspace_for, collaboration)

    @app.post("/v1/sessions/{session_id}/neutral/rooms_ready")
    async def neutral_rooms_ready(request: Request) -> JSONResponse:
        return JSONResponse({"ready": True}) if collaboration(request) else _collaboration_off()

    async def workspace(session_id: str) -> Path:
        value = await workspace_for(session_id)
        if not value:
            raise RoomGitError("The agent's workspace is not known on its host.")
        return _resolved(
            Path(value), "The agent's workspace is not available on its host.", home=True
        )

    body = _json_body

    def failed(exc: RoomGitError) -> JSONResponse:
        return JSONResponse(status_code=409, content={"error": "room_git", "detail": str(exc)})

    @app.post("/v1/sessions/{session_id}/neutral/snapshot")
    async def neutral_snapshot(session_id: str, request: Request) -> JSONResponse:
        data = await body(request)
        try:
            path = await workspace(session_id)
            result = await snapshot(path, str(data.get("ref", "")), data.get("author"))
            base = data.get("base")
            if isinstance(base, str):
                result["base"] = await merge_base(path, base)
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/diff")
    async def neutral_diff(session_id: str, request: Request) -> JSONResponse:
        data = await body(request)
        try:
            files = await diff(
                await workspace(session_id), str(data.get("from", "")), str(data.get("to", ""))
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse({"files": files})

    @app.post("/v1/sessions/{session_id}/neutral/combine")
    async def neutral_combine(session_id: str, request: Request) -> JSONResponse:
        data = await body(request)
        commits = data.get("commits")
        branch = data.get("branch")
        try:
            if not isinstance(commits, list) or not all(isinstance(c, str) for c in commits):
                raise RoomGitError("Invalid revision.")
            lease = data.get("lease")
            result = await combine(
                await workspace(session_id),
                commits,
                branch=branch if isinstance(branch, str) else None,
                lease=lease if isinstance(lease, str) else None,
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/push_combined")
    async def neutral_push_combined(session_id: str, request: Request) -> JSONResponse:
        data = await body(request)
        commit, branch, lease = data.get("commit"), data.get("branch"), data.get("lease")
        try:
            if not (isinstance(commit, str) and isinstance(branch, str)):
                raise RoomGitError("Invalid revision.")
            result = await push_combined(
                await workspace(session_id),
                commit,
                branch,
                lease if isinstance(lease, str) else None,
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/publish")
    async def neutral_publish(session_id: str, request: Request) -> JSONResponse:
        data = await body(request)
        lease = data.get("lease")
        try:
            result = await publish(
                await workspace(session_id),
                str(data.get("commit", "")),
                str(data.get("branch", "")),
                lease if isinstance(lease, str) else None,
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/checkpoint")
    async def neutral_checkpoint(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        message = data.get("message", "handoff checkpoint")
        try:
            if not isinstance(message, str):
                raise RoomGitError("Invalid checkpoint message.")
            result = await checkpoint(await workspace(session_id), message)
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/push_branch")
    async def neutral_push_branch(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        try:
            result = await push_branch(await workspace(session_id), str(data.get("branch", "")))
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/fetch_branch")
    async def neutral_fetch_branch(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        try:
            result = await fetch_branch(await workspace(session_id), str(data.get("branch", "")))
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/branch_from")
    async def neutral_branch_from(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        commit, branch = data.get("commit"), data.get("branch")
        try:
            if not isinstance(commit, str) or not isinstance(branch, str):
                raise RoomGitError("Invalid branch name.")
            result = await branch_from(await workspace(session_id), commit, branch)
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/trial_merge")
    async def neutral_trial_merge(session_id: str, request: Request) -> JSONResponse:
        data = await body(request)
        keys = data.get("keys")
        try:
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                raise RoomGitError("Invalid agent name.")
            result = await trial_merge(
                await workspace(session_id), str(data.get("prefix", "")), keys
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    # Its own route, so an older runner answers 404 instead of merging stale remote heads.
    @app.post("/v1/sessions/{session_id}/neutral/trial_merge_local")
    async def neutral_trial_merge_local(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        keys = data.get("keys")
        try:
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                raise RoomGitError("Invalid agent name.")
            result = await local_trial_merge(
                await workspace(session_id), str(data.get("room", "")), keys
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/combine_local")
    async def neutral_combine_local(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        folder, commits = data.get("folder"), data.get("commits")
        try:
            if not (isinstance(folder, str) and folder):
                raise RoomGitError("The folder to land into must be the room's folder.")
            if not isinstance(commits, dict) or not all(
                isinstance(commit, str) for commit in commits.values()
            ):
                raise RoomGitError("Invalid revision.")
            result = await combine_local(await workspace(session_id), Path(folder), commits)
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/paths")
    async def neutral_paths(session_id: str, request: Request) -> JSONResponse:
        data = await body(request)
        try:
            paths = await changed_paths(
                await workspace(session_id), str(data.get("from", "")), str(data.get("to", ""))
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse({"paths": paths})

    @app.post("/v1/sessions/{session_id}/neutral/room_work")
    async def neutral_room_work(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        try:
            result = await room_work(
                await workspace(session_id),
                str(data.get("room", "")),
                data.get("commits"),
                data.get("folder"),
                str(data.get("base") or ""),
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/undo_work")
    async def neutral_undo_work(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        try:
            result = await undo_work(
                await workspace(session_id),
                str(data.get("room", "")),
                str(data.get("key", "")),
                str(data.get("commit", "")),
                data.get("paths"),
                data.get("folder"),
                str(data.get("base") or ""),
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/file_at")
    async def neutral_file_at(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        commit, path = data.get("commit"), data.get("path")
        try:
            if not isinstance(commit, str) or not isinstance(path, str):
                raise RoomGitError("Invalid file path.")
            result = await file_at(await workspace(session_id), commit, path)
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/room_folder")
    async def neutral_room_folder(session_id: str, request: Request) -> JSONResponse:
        data = await body(request)
        slug = data.get("slug")
        try:
            if not isinstance(slug, str):
                raise RoomGitError("Invalid room name.")
            result = await room_folder(await workspace(session_id), slug)
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/rebase_onto")
    async def neutral_rebase_onto(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        onto, ref = data.get("onto"), data.get("ref")
        try:
            if not isinstance(onto, str) or not isinstance(ref, str):
                raise RoomGitError("Invalid branch name.")
            result = await rebase_onto(await workspace(session_id), onto, ref)
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/land")
    async def neutral_land(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        folder, commit, head = data.get("folder"), data.get("commit"), data.get("expected_head")
        try:
            if not (isinstance(folder, str) and folder):
                raise RoomGitError("The folder to land into must be the room's folder.")
            if not (isinstance(commit, str) and isinstance(head, str)):
                raise RoomGitError("Invalid revision.")
            result = await land(
                await workspace(session_id),
                Path(folder),
                commit,
                head,
                message=data.get("message"),
                author=data.get("author"),
            )
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/restore")
    async def neutral_restore(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        data = await body(request)
        try:
            restored = await restore(await workspace(session_id), data.get("paths"))
        except RoomGitError as exc:
            return failed(exc)
        return JSONResponse(restored)


# Ask copies: a detached checkout of a snapshot that a read-only question turn runs in.
_ASK_MARKER = ".zof-ask-tree"
_ASK_SCRATCH = re.compile(r"ask-[A-Za-z0-9_]{1,64}")
# Filesystem surprises (link loops, bad bytes, a full disk) answer 409, never 500.
_ASK_ERRORS = (OSError, RuntimeError, ValueError)
_NOT_ASK_TREE = "That folder isn't a question copy Zof made."


def _ask_root() -> Path:
    return Path(tempfile.gettempdir()) / "zof-neutral-ask"


def _ensure_ask_root() -> Path:
    root = _ask_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_ask_root(root)
    return root


def _check_ask_root(root: Path) -> None:
    # lstat: a link here could point the copies, and later their removal, anywhere.
    info = root.lstat()
    import stat

    owner = getattr(os, "getuid", None)
    if not stat.S_ISDIR(info.st_mode) or (owner is not None and info.st_uid != owner()):
        raise RoomGitError("Zof's folder for question copies isn't safe to use.")


def _check_ask_commit(commit: str) -> None:
    if commit.startswith("-") or not (
        _SHA.fullmatch(commit) or (_REF.fullmatch(commit) and ".." not in commit)
    ):
        raise RoomGitError("Invalid snapshot.")


def _ask_commit(top: Path, commit: str) -> str:
    found = _git_sync(["rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}"], top)
    sha = found.stdout.strip()
    if found.code != 0 or not _SHA.fullmatch(sha):
        raise RoomGitError("That snapshot is not in this repository.")
    return sha


def _prune_worktrees(top: Path) -> None:
    import contextlib

    # The copy is already gone; a stale worktree entry is only bookkeeping.
    with contextlib.suppress(RoomGitError):
        _git_sync(["worktree", "prune"], top)


def _forget_tree(scratch: Path, top: Path) -> None:
    import shutil

    shutil.rmtree(scratch, ignore_errors=True)
    _prune_worktrees(top)


def _ask_tree_sync(workspace: Path, commit: str) -> dict[str, str]:
    _check_ask_commit(commit)
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise RoomGitError("The agent's workspace is not available on its host.")
    found = _git_sync(["rev-parse", "--show-toplevel"], workspace)
    if found.code != 0 or not found.stdout.strip():
        raise RoomGitError("The agent's workspace is not a Git folder.")
    top = Path(found.stdout.strip())
    sha = _ask_commit(top, commit)
    scratch = Path(tempfile.mkdtemp(prefix="ask-", dir=_ensure_ask_root()))
    tree = scratch / "tree"
    try:
        (scratch / _ASK_MARKER).write_text(str(top))
        # Links check out as small text files, so reading one never leaves the copy.
        added = _git_sync(
            ["-c", "core.symlinks=false", "worktree", "add", "--detach", str(tree), sha], top
        )
        if added.code != 0:
            raise RoomGitError("Git couldn't make a copy of that snapshot.")
    except BaseException:
        _forget_tree(scratch, top)
        raise
    return {"path": str(tree)}


def _drop_tree_sync(path: str) -> dict[str, bool]:
    if not path or "\x00" in path or not os.path.isabs(path):
        raise RoomGitError(_NOT_ASK_TREE)
    tree = Path(path)
    scratch = tree.parent
    root = _ask_root()
    if (
        ".." in tree.parts
        or tree.name != "tree"
        or scratch.parent != root
        or not _ASK_SCRATCH.fullmatch(scratch.name)
        or root.is_symlink()
    ):
        raise RoomGitError(_NOT_ASK_TREE)
    if not os.path.lexists(scratch):
        return {"dropped": False}
    # Another user could have made the shared temp folder first; only ours is trusted.
    _check_ask_root(root)
    marker = scratch / _ASK_MARKER
    if scratch.is_symlink() or not scratch.is_dir() or marker.is_symlink() or not marker.is_file():
        raise RoomGitError(_NOT_ASK_TREE)
    top = Path(marker.read_text()[:4096].strip())
    import shutil

    shutil.rmtree(scratch)
    if top.is_absolute() and top.is_dir():
        _prune_worktrees(top)
    return {"dropped": True}


async def ask_tree(workspace: Path, commit: str) -> dict[str, str]:
    """Check out *commit* (a full id or a room snapshot ref) detached, in a folder Zof owns."""
    try:
        return await asyncio.to_thread(_ask_tree_sync, workspace, commit)
    except _ASK_ERRORS as exc:
        raise RoomGitError("Zof couldn't make a copy of that snapshot on this host.") from exc


async def drop_tree(path: str) -> dict[str, bool]:
    """Remove a copy :func:`ask_tree` made; any other folder is refused."""
    try:
        return await asyncio.to_thread(_drop_tree_sync, path)
    except _ASK_ERRORS as exc:
        raise RoomGitError("Zof couldn't remove that question copy on this host.") from exc


def _register_ask_tree_routes(
    app: FastAPI, workspace_for: Any, collaboration: Callable[[Request], bool]
) -> None:
    body = _json_body

    def failed(detail: str) -> JSONResponse:
        return JSONResponse(status_code=409, content={"error": "room_git", "detail": detail})

    @app.post("/v1/sessions/{session_id}/neutral/ask_tree")
    async def neutral_ask_tree(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        commit = (await body(request)).get("commit")
        try:
            if not isinstance(commit, str):
                raise RoomGitError("Invalid snapshot.")
            value = await workspace_for(session_id)
            if not value:
                raise RoomGitError("The agent's workspace is not known on its host.")
            result = await ask_tree(Path(value).expanduser(), commit)
        except RoomGitError as exc:
            return failed(str(exc))
        except _ASK_ERRORS:
            return failed("Zof couldn't make a copy of that snapshot on this host.")
        return JSONResponse(result)

    @app.post("/v1/sessions/{session_id}/neutral/drop_tree")
    async def neutral_drop_tree(session_id: str, request: Request) -> JSONResponse:
        if not collaboration(request):
            return _collaboration_off()
        path = (await body(request)).get("path")
        try:
            if not isinstance(path, str):
                raise RoomGitError(_NOT_ASK_TREE)
            if not await workspace_for(session_id):
                raise RoomGitError("The agent's workspace is not known on its host.")
            result = await drop_tree(path)
        except RoomGitError as exc:
            return failed(str(exc))
        return JSONResponse(result)


# A user's own settings must not stash, sign, squash, move other branches or reuse a
# recorded resolution (which would hide the conflict list) during this rebase.
_REBASE_CONFIG = [
    "-c",
    "rebase.autoStash=false",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "rebase.updateRefs=false",
    "-c",
    "rerere.enabled=false",
]


def _rebase_in_progress(top: Path) -> bool:
    for name in ("rebase-merge", "rebase-apply"):
        found = _git_sync(["rev-parse", "--git-path", name], top)
        if found.code != 0 or (top / found.stdout.strip()).exists():
            return True
    return False


def _names(args: list[str], top: Path, onto: str) -> list[bytes]:
    # Raw bytes, so a name that isn't UTF-8 still matches the file on disk.
    done = _run_git(args, top, None, _TIMEOUT_S)
    if done.returncode != 0:
        raise RoomGitError(f"Git couldn't compare the agent's branch with {onto}.")
    return [name for name in done.stdout.split(b"\x00") if name]


def _ignored_in_the_way(top: Path, head: str, target: str, onto: str) -> list[str]:
    """Local ignored paths the rebase would replace; git removes them without asking."""
    added = _names(
        ["diff", "--name-only", "-z", "--no-renames", "--diff-filter=A", head, target], top, onto
    )
    tracked: set[bytes] | None = None
    fold = False

    def is_tracked(path: bytes) -> bool:
        # Read once and only when needed: a tracked file here is the rebase's own change.
        nonlocal tracked, fold
        if tracked is None:
            names = _names(["ls-tree", "-r", "-z", "--name-only", "--full-tree", head], top, onto)
            # On a case-insensitive disk a tracked ``readme`` is what's found at ``README``.
            fold = _ignores_case(top)
            tracked = {_folded(name) for name in names} if fold else set(names)
        return (_folded(path) if fold else path) in tracked

    root = os.fsencode(top)
    found: dict[bytes, None] = {}
    for path in added:
        if os.path.lexists(os.path.join(root, path)) and not is_tracked(path):
            found[path] = None
        parts = path.split(b"/")
        # A file (or link) where the room adds a folder is replaced too.
        for depth in range(1, len(parts)):
            parent = b"/".join(parts[:depth])
            full = os.path.join(root, parent)
            if not os.path.lexists(full) or (os.path.isdir(full) and not os.path.islink(full)):
                continue
            if not is_tracked(parent):
                found[parent] = None
    return [_shown(name.decode("utf-8", "replace")) for name in found]


def _ignores_case(top: Path) -> bool:
    # Git records at init whether the disk ignores case; unset means it doesn't.
    found = _git_sync(["config", "--bool", "core.ignorecase"], top)
    return found.code == 0 and found.stdout.strip() == "true"


def _folded(name: bytes) -> bytes:
    # ASCII only: a wider fold could match a name the disk keeps apart and skip a refusal.
    return name.lower()


def _holds(top: Path, head: str, work: str, target: str) -> tuple[bool, list[str]]:
    """Whether *target* descends from *work* or a commit with its tree, and what it added."""
    if _git_sync(["merge-base", "--is-ancestor", work, target], top).code == 0:
        return True, []
    tree = _git_sync(["rev-parse", f"{work}^{{tree}}"], top).stdout.strip()
    added = _git_sync(["log", "--format=%H %T", "-n", "1000", f"{head}..{target}"], top)
    if added.code != 0:
        return False, []
    pairs = [line.split(" ", 1) for line in added.stdout.splitlines() if " " in line]
    return bool(tree) and any(found == tree for _, found in pairs), [sha for sha, _ in pairs]


def _landed_already(top: Path, head: str, work: str, target: str) -> bool:
    """Whether *target* holds *work*: it descends from it, or from a commit with its tree.

    Land combines snapshots, and a later snapshot of the same tree is a new commit.
    """
    held, added = _holds(top, head, work, target)
    if held:
        return True
    # A one-commit Land squashed a combined commit; the work landed if that held it.
    sources = _git_sync(
        ["for-each-ref", "--format=%(refname:lstrip=3) %(objectname)", _LANDED_FROM], top
    )
    landed = set(added)
    for line in sources.stdout.splitlines() if sources.code == 0 else []:
        squashed, _, combined = line.partition(" ")
        if squashed in landed and _SHA.fullmatch(combined):
            if _holds(top, head, work, combined)[0]:
                return True
    return False


def _rebase_onto_sync(
    top: Path, onto: str, head: str, snapshot_commit: str, ref: str
) -> dict[str, Any]:
    # A bare name could match a snapshot under refs/neutral/; only a branch or commit id counts.
    name = onto if _SHA.fullmatch(onto) else f"refs/heads/{onto}"
    resolved = _git_sync(["rev-parse", "--verify", "--quiet", f"{name}^{{commit}}"], top)
    if resolved.code != 0 or not _SHA.fullmatch(resolved.stdout.strip()):
        raise RoomGitError(f"The room branch {onto} isn't in this repository.")
    target = resolved.stdout.strip()
    # The snapshot holds the uncommitted work too, so it is what gets moved.
    work = snapshot_commit
    local = _ignored_in_the_way(top, work, target, onto)
    if local:
        raise RoomGitError(
            f"{onto} adds files the agent has locally but Git ignores: {', '.join(local[:5])}. "
            "Move them, then try again."
        )
    # A write after the snapshot isn't in it, and moving the tree would lose it.
    if _tree_now(top, head) != _git_sync(["rev-parse", f"{work}^{{tree}}"], top).stdout.strip():
        raise RoomGitError("The agent changed files while Zof was moving it. Try again.")
    if _landed_already(top, head, work, target):
        # The room branch already holds all of it, as after a Land of this agent's work.
        moved = _git_sync(["reset", "--quiet", "--hard", target], top)
        if moved.code != 0 or _git_sync(["rev-parse", "HEAD"], top).stdout.strip() != target:
            raise RoomGitError(f"Git couldn't move the agent onto {onto}.")
        return {"rebased": True, "conflicts": [], "head": target, "snapshot": work}
    found = _git_sync(["merge-base", work, target], top)
    if found.code != 0 or not _SHA.fullmatch(found.stdout.strip()):
        raise RoomGitError(f"The agent's branch doesn't share history with {onto}.")
    upstream = found.stdout.strip()
    uncommitted = work != head
    replay = ["rebase", "--no-autosquash"]
    if uncommitted:
        replay += ["--reapply-cherry-picks", "--empty=keep"]
    failed = RoomGitError(f"Git couldn't move the agent onto {onto}.")
    try:
        # The snapshot becomes the branch tip so the rebase carries it, even if it ends up empty.
        if uncommitted and _git_sync(["reset", "--quiet", "--mixed", work], top).code != 0:
            raise failed
        moved = _git_sync([*_REBASE_CONFIG, *replay, "--onto", target, upstream], top)
        if moved.code == 0:
            # Back to uncommitted: the replayed snapshot's changes stay in the tree only.
            if uncommitted and _git_sync(["reset", "--quiet", "--mixed", "HEAD~1"], top).code:
                raise failed
            new_head = _git_sync(["rev-parse", "HEAD"], top).stdout.strip()
            return {"rebased": True, "conflicts": [], "head": new_head, "snapshot": work}
        unmerged = _git_sync(["diff", "--name-only", "-z", "--diff-filter=U"], top)
    except RoomGitError:
        _undo_move(top, head, work, ref)
        raise
    conflicts = [path for path in unmerged.stdout.split("\x00") if path][:MAX_FILES]
    _undo_move(top, head, work, ref)
    if not conflicts:
        raise failed
    return {"rebased": False, "conflicts": conflicts, "head": head, "snapshot": work}


def _tree_now(top: Path, head: str) -> str:
    """The working tree as :func:`snapshot` would record it, without touching the index."""
    with tempfile.TemporaryDirectory(prefix="neutral-index-") as scratch:
        index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        for args in (["read-tree", head], _ADD_WORK):
            if _git_sync(args, top, env=index).code != 0:
                raise RoomGitError("Git couldn't read the agent's files.")
        return _git_sync(["write-tree"], top, env=index).stdout.strip()


def _conflict_base(path: str) -> str:
    # Git names a clashing side ``path~side``; the part before ``~`` is the conflicted path.
    return path.partition("~")[0]


def _late_writes(top: Path, unmerged: set[str]) -> bool:
    """Whether files changed outside Git's own steps: edits it didn't stage, or new files."""
    edited = _git_sync(["diff", "--name-only", "-z"], top)
    new = _git_sync(["ls-files", "-z", "--others", "--exclude-standard"], top)
    if edited.code or new.code:
        return True
    conflicted = {_conflict_base(path) for path in unmerged}
    return any(
        path and path not in unmerged and _conflict_base(path) not in conflicted
        for path in [*edited.stdout.split("\x00"), *new.stdout.split("\x00")]
    )


def _warn_if_only_conflicts_differ(top: Path, tree: str, work: str, unmerged: set[str]) -> None:
    # A write to a conflicted file can't be told from the conflict; leave a trace of it.
    if not unmerged:
        return
    changed = _git_sync(["diff", "--name-only", "-z", tree, f"{work}^{{tree}}"], top)
    paths = {path for path in changed.stdout.split("\x00") if path}
    if changed.code == 0 and paths and paths <= unmerged:
        _logger.warning("room rebase undo differs from the snapshot only in conflicted files")


def _undo_move(top: Path, head: str, work: str, ref: str) -> None:
    """Put the branch back on *head* with the tree as *work* saved it, or say it couldn't.

    The tree is first kept in ``<ref>-undo``'s reflog, since an abort or hard reset rewrites files.
    """
    stuck = RoomGitError("Git couldn't undo the rebase. The agent's work is in its last snapshot.")
    try:
        found = _git_sync(["diff", "--name-only", "-z", "--diff-filter=U"], top)
        unmerged = {path for path in found.stdout.split("\x00") if path}
        late = found.code != 0 or _late_writes(top, unmerged)
        saved_tree = _tree_now(top, head)
        _warn_if_only_conflicts_differ(top, saved_tree, work, unmerged)
        saved = _git_sync(["commit-tree", saved_tree, "-p", head, "-m", "Neutral room undo"], top)
        # The reflog keeps every earlier undo too, so the next one can't replace it.
        undo = ["update-ref", "--create-reflog", "-m", "Neutral room undo", f"{ref}-undo"]
        kept = _git_sync([*undo, saved.stdout.strip()], top)
        if saved.code or kept.code:
            raise stuck
    except RoomGitError:
        # Nothing is touched when the tree as it stands can't be kept first.
        raise stuck from None
    with contextlib.suppress(RoomGitError):
        # Git may refuse to abort when nothing started; only the end state matters.
        _git_sync(["rebase", "--abort"], top)
        # A rebase that never moved HEAD left the files alone; resetting them would lose writes.
        if (
            _rebase_in_progress(top)
            or _git_sync(["rev-parse", "HEAD"], top).stdout.strip() != work
        ):
            _git_sync(["reset", "--quiet", "--hard", work], top)
    try:
        restored = (
            not _rebase_in_progress(top)
            and _git_sync(["reset", "--quiet", "--mixed", head], top).code == 0
            and _git_sync(["rev-parse", "HEAD"], top).stdout.strip() == head
        )
        lost = late and _tree_now(top, head) != saved_tree
    except RoomGitError:
        raise stuck from None
    if not restored:
        raise stuck
    if lost:
        raise RoomGitError(
            "The agent changed files during the move; they're kept in Zof's undo copy of its "
            "work. Nothing was lost."
        )


# One rebase per worktree at a time: two would snapshot and move the same tree at once.
_REBASE_LOCKS: dict[str, asyncio.Lock] = {}


async def rebase_onto(workspace: Path, onto: str, ref: str) -> dict[str, Any]:
    """Move the agent's work, uncommitted changes included, onto *onto*.

    The tree is first saved to *ref*; a conflict is undone and its paths named.
    """
    if not _room_name(onto, _BASE):
        raise RoomGitError("Invalid branch name.")
    top = await _top_level(workspace)
    async with _REBASE_LOCKS.setdefault(str(top), asyncio.Lock()):
        saved = await snapshot(workspace, ref)
        return await asyncio.to_thread(
            _rebase_onto_sync, top, onto, saved["head"], saved["commit"], ref
        )
