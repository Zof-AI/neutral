"""The git folder a room's agents branch from, kept in a server-written label."""

from __future__ import annotations

from pathlib import PurePosixPath, PureWindowsPath

from zof_neutral.errors import ErrorCode, ZofNeutralError

FOLDER_LABEL = "neutral.room.folder"
MAX_LABEL_CHARS = 256

NOT_CONNECTED = "The room's computer isn't connected, so agents can't get their own copy yet."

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


def worktree_sentence(message: str, agent: str) -> str | None:
    """A readable reason for a host's worktree failure, or ``None`` for any other error."""
    text = message.lower()
    if any(marker in text for marker in _NOT_GIT):
        return (
            f"{agent} couldn't get its own copy: the room's folder isn't a git folder "
            "on this computer."
        )
    if any(marker in text for marker in _NO_COMMIT):
        return (
            f"{agent} couldn't get its own copy: the room's folder has no git commit yet. "
            "Commit once in it, then try again."
        )
    return None
