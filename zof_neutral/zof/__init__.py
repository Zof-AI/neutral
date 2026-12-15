"""Neutral integration with the Zof Copilot service."""

from zof_neutral.errors import ErrorCode, ZofNeutralError

DIRECT_RESPONSE_PREFIX = "zof_speaker_"
# Messages a room stores for its member agents: a person's routed message and each reply.
ROOM_AGENT_RESPONSE_PREFIX = "room_agent_"
# A message that waits for an OK; agents never get it as background, only as an approved turn.
ROOM_REQUEST_RESPONSE_PREFIX = "room_request_"
# Room events only the server writes: Land's record, requests, decisions, conflicts.
SERVER_EVENT_PREFIX = "neutral."


def reject_direct_response_id(response_id: str) -> None:
    if response_id.strip().startswith(DIRECT_RESPONSE_PREFIX):
        raise ZofNeutralError("This response ID is reserved for Zof", code=ErrorCode.INVALID_INPUT)
    if response_id.strip().startswith((ROOM_AGENT_RESPONSE_PREFIX, ROOM_REQUEST_RESPONSE_PREFIX)):
        raise ZofNeutralError(
            "This response ID is reserved for room agents", code=ErrorCode.INVALID_INPUT
        )


def reject_server_event(item_type: str, data: object) -> None:
    """Refuse a room event from outside the server, so what a room shows is what happened."""
    if item_type != "resource_event" or not isinstance(data, dict):
        return
    event_type = data.get("event_type")
    if isinstance(event_type, str) and event_type.strip().startswith(SERVER_EVENT_PREFIX):
        raise ZofNeutralError(
            "This event type is reserved for the server", code=ErrorCode.INVALID_INPUT
        )
