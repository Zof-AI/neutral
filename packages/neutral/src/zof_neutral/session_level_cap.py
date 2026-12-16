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
# The runner turns an untrusted tool result was seen in.
UNTRUSTED_TURN_LABEL = "zof_neutral.untrusted_turn"
# Stands in that label for what the session this one was started from had read.
UNTRUSTED_SOURCE_MARK = "started_from"


def fold_label_key(key: str) -> str:
    """*key* as a database that ignores case, accents and padding compares it."""
    folded = unicodedata.normalize("NFKD", key).casefold().rstrip(" ")
    return "".join(char for char in folded if not unicodedata.combining(char))


def is_zof_turn_label(key: str) -> bool:
    """Recognize reserved server turn keys, including case, accent and padding variants."""
    return fold_label_key(key) in (ZOF_TURNS_LABEL, ZOF_SPEAKER_CLAIM, UNTRUSTED_TURN_LABEL)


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
