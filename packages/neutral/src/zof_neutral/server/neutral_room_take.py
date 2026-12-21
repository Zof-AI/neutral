"""Take a room's work home: landed work, or one agent's current work, for a person's own checkout.

Nothing in the room changes, so reading the room's files is the only right this needs.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.neutral_room_changes import NOT_READABLE, RoomChangesReader
from zof_neutral.server.neutral_room_folder import stored_folder

if TYPE_CHECKING:
    from zof_neutral.stores.entities import Conversation

NEEDS_UPDATE = "Update Neutral on the room's computer to take its work home."
NO_AGENT = "No agent by that name in this room has work to take. Check the room's Changes."


class TakenFile(BaseModel):
    path: str
    status: Literal["added", "modified", "deleted"]


class TakenWork(BaseModel):
    """One commit on ``base``, as a base64 git bundle; ``commit`` is null when nothing is new."""

    what: Literal["landed", "agent"]
    name: str | None = None
    agent: str | None = None
    commit: str | None
    base: str
    files: list[TakenFile]
    more: int = 0
    withheld: list[str] = []
    bundle: str | None = None


def _message(name: str | None) -> str:
    text = f"{name}'s work from a Neutral room" if name else "Landed work from a Neutral room"
    return text[:200] if text.isprintable() else "Work from a Neutral room"


async def take_work(
    changes: RoomChangesReader, conv: Conversation, agent: str | None, have: list[str]
) -> TakenWork:
    rooms = changes.rooms
    payload: dict[str, Any] = {"have": have}
    name: str | None = None
    key: str | None = None
    if agent is None:
        sessions = [conv.id]
        payload |= {"folder": stored_folder(conv.labels) or conv.workspace or ""}
    else:
        wanted = agent.strip().casefold()
        found = [
            one
            for one in changes._writers(conv)
            if one.key.casefold() == wanted or one.name.casefold() == wanted
        ]
        if len(found) != 1:
            raise ZofNeutralError(NO_AGENT, code=ErrorCode.NOT_FOUND)
        chosen = found[0]
        commit, _ = await changes._commit(conv.id, chosen)
        if commit is None:
            raise ZofNeutralError(
                f"{chosen.name} hasn't finished a turn yet, so it has no work to take.",
                code=ErrorCode.CONFLICT,
            )
        sessions = [chosen.session_id or conv.id, conv.id]
        name, key = chosen.name, chosen.key
        payload |= {"commit": commit}
    payload["message"] = _message(name)
    answer = None
    for session in dict.fromkeys(sessions):
        found_answer = await rooms._runner_call(session, "take_work", payload)
        answer = found_answer or answer
        if found_answer is not None and "error" not in found_answer:
            break
    if answer is None:
        raise ZofNeutralError(NOT_READABLE, code=ErrorCode.RUNNER_UNAVAILABLE)
    error = answer.get("error")
    if error is not None:
        if answer.get("missing_step"):
            raise ZofNeutralError(NEEDS_UPDATE, code=ErrorCode.CONFLICT)
        reason = error if isinstance(error, str) and error else "The room's work couldn't be read."
        raise ZofNeutralError(reason, code=ErrorCode.CONFLICT)
    try:
        return TakenWork.model_validate(
            {
                **answer,
                "what": "agent" if key else "landed",
                "name": name,
                "agent": key,
            }
        )
    except ValueError as exc:
        raise ZofNeutralError(NEEDS_UPDATE, code=ErrorCode.CONFLICT) from exc
