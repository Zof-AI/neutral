"""Server-owned turn metadata and its client-write reservation."""

import unicodedata
from collections.abc import Iterable

from zof_neutral.errors import ErrorCode, ZofNeutralError

# The server writes this immutable cap when creating a session.
TURN_LEVEL_CAP_LABEL = "zof_neutral.turn_level_cap"
FORWARDED_INPUT_CAP_LABEL = "zof_neutral.factory_forwarded_caps"
# Set while a native continuation moves the session, so its queue types no capped input.
FORWARDED_INPUTS_CLOSED_LABEL = "zof_neutral.factory_inputs_closed"
ZOF_TURNS_LABEL = "zof_neutral.zof_human_turns"
ZOF_SPEAKER_CLAIM = "zof_neutral.zof_speaker_claim"
# The runner turn now open, and the turn an untrusted tool result was seen in.
TURN_ID_LABEL = "zof_neutral.turn_id"
UNTRUSTED_TURN_LABEL = "zof_neutral.untrusted_turn"


def is_zof_turn_label(key: str) -> bool:
    """Recognize reserved server turn keys, including case, accent and padding variants."""
    folded = unicodedata.normalize("NFKD", key).casefold().rstrip(" ")
    key = "".join(char for char in folded if not unicodedata.combining(char))
    return key in (ZOF_TURNS_LABEL, ZOF_SPEAKER_CLAIM, TURN_ID_LABEL, UNTRUSTED_TURN_LABEL)


def reject_level_cap_labels(keys: Iterable[str]) -> None:
    """Refuse client or policy writes to server-owned turn metadata."""
    for key in keys:
        if key in (
            TURN_LEVEL_CAP_LABEL,
            FORWARDED_INPUT_CAP_LABEL,
            FORWARDED_INPUTS_CLOSED_LABEL,
        ) or is_zof_turn_label(key):
            raise ZofNeutralError(
                f"label {key!r} is server-internal and cannot be set by clients",
                code=ErrorCode.INVALID_INPUT,
            )
