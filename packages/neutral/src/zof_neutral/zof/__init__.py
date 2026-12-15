"""Neutral integration with the Zof Copilot service."""

from zof_neutral.errors import ErrorCode, ZofNeutralError

DIRECT_RESPONSE_PREFIX = "zof_speaker_"
# Messages a room stores for its member agents: a person's routed message and each reply.
ROOM_AGENT_RESPONSE_PREFIX = "room_agent_"


def reject_direct_response_id(response_id: str) -> None:
    if response_id.strip().startswith(DIRECT_RESPONSE_PREFIX):
        raise ZofNeutralError("This response ID is reserved for Zof", code=ErrorCode.INVALID_INPUT)
    if response_id.strip().startswith(ROOM_AGENT_RESPONSE_PREFIX):
        raise ZofNeutralError(
            "This response ID is reserved for room agents", code=ErrorCode.INVALID_INPUT
        )
