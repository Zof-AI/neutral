"""The git folder a room's agents branch from, kept in a server-written label."""

from __future__ import annotations

import re
from pathlib import PurePosixPath, PureWindowsPath

from zof_neutral.errors import ErrorCode, ZofNeutralError

FOLDER_LABEL = "neutral.room.folder"
MAX_LABEL_CHARS = 256

NOT_CONNECTED = "The room's computer isn't connected, so agents can't get their own copy yet."
WAKING = "The room's computer is waking up. Try again in a moment."
UNREACHABLE = "Zof couldn't reach the room's computer. Try again in a moment."
OUTDATED = "Update Neutral on the room's computer, then add the agent again."
RETRY_AFTER_S = 5


class RetryLater(ZofNeutralError):
    """A 503 the caller can retry after ``retry_after`` seconds; nothing was saved."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.RUNNER_UNAVAILABLE)
        self.retry_after = RETRY_AFTER_S


# Host git messages that mean the folder isn't a repository, or has no commit to branch from.
_NOT_GIT = ("not a git repository",)
_NO_COMMIT = (
    "could not resolve worktree revision",
    "invalid reference",
    "needed a single revision",
    "unknown revision",
    "not a valid object name",
    "does not have any commits",
)
# The host's words when the base doesn't resolve, even after a fetch.
_NO_BASE = "base branch does not exist"


def room_slug(room: str) -> str:
    """The room's short folder name, e.g. ``3f2a9c0d1b7e``."""
    return room.replace("-", "").lower()[:12]


def _absolute(path: str) -> bool:
    return PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()


def encode_folder(path: str) -> str:
    """The label value for *path*; refuses a relative or over-long path instead of cutting it."""
    if not path or not _absolute(path) or len(path) >= MAX_LABEL_CHARS:
        raise ZofNeutralError(
            "The room's folder path is too long or not a full path, so Zof can't keep it.",
            code=ErrorCode.CONFLICT,
        )
    return path


def stored_folder(labels: dict[str, str]) -> str | None:
    """The room's folder, or ``None`` when none was resolved or the label is unreadable."""
    value = labels.get(FOLDER_LABEL)
    if not value or not _absolute(value) or len(value) >= MAX_LABEL_CHARS:
        return None
    return value


def created_notice(slug: str) -> str:
    return f"This room works in a new git folder, rooms/{slug}. Agents get their own copies of it."


def other_host_sentence(name: str, owner: str) -> str:
    return (
        f"{name}'s agent would run on another computer, "
        f"and this room's folder is only on {owner}'s computer."
    )


def _names_base(message: str, base: str) -> bool:
    """Whether *message* names *base* as a whole ref, not inside a longer one."""
    return re.search(rf"(?<![\w./-]){re.escape(base)}(?![\w./-])", message) is not None


def blames_base(message: str, base: str | None) -> bool:
    """Whether a worktree failure may be the room's base branch rather than the folder."""
    text = message.lower()
    if not base or "does not have any commits" in text or any(m in text for m in _NOT_GIT):
        return False
    return _NO_BASE in text or (
        any(marker in text for marker in _NO_COMMIT) and _names_base(message, base)
    )


def worktree_sentence(
    message: str, agent: str, base: str | None = None, has_commit: bool | None = None
) -> str | None:
    """A readable reason for a host's worktree failure, or ``None`` for any other error.

    *has_commit* is the runner's word on the room's repository; ``None`` when it didn't say.
    """
    text = message.lower()
    if any(marker in text for marker in _NOT_GIT):
        return (
            f"{agent} couldn't get its own copy: the room's folder isn't a git folder "
            "on this computer."
        )
    # A bad base fails with the same git words as an empty repository.
    if blames_base(message, base) and has_commit is not False:
        if has_commit:
            return (
                f"The room's base branch {base} isn't in this repository. "
                "Pick another base branch."
            )
        return (
            f"The room's base branch {base} isn't in this repository, or it has no commit yet. "
            "Pick another base branch, or commit once in it."
        )
    if any(marker in text for marker in _NO_COMMIT) or (
        has_commit is False and blames_base(message, base)
    ):
        return (
            f"{agent} couldn't get its own copy: the room's folder has no git commit yet. "
            "Commit once in it, then try again."
        )
    return None
