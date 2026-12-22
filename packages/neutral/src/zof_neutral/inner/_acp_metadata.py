"""What the ACP executors share about the protocol's messages."""

from __future__ import annotations

from zof_neutral.util.json_types import JsonObject

_META_INPUT_ITEM_ID = "ai.zof.neutral/inputItemId"


def tool_arguments(raw_input: object) -> JsonObject:
    """Return an ACP ``rawInput`` as arguments, keeping one that isn't an object for policies."""
    if isinstance(raw_input, dict):
        return raw_input
    return {"rawInput": raw_input} if raw_input else {}
