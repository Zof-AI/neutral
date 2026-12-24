"""Which messages an agent's own input box runs as a command."""

from __future__ import annotations

import unicodedata

from zof_neutral.harness_aliases import NATIVE_HARNESSES, canonicalize_harness
from zof_neutral.harnesses.codex_native.shell_input import shell_command_from_input
from zof_neutral.native.native_coding_agents import native_coding_agent_for_harness

# Letters and symbols that draw as nothing, which Unicode doesn't class as spaces.
_BLANK_CHARACTERS = frozenset("\u115f\u1160\u2800\u3164\uffa0")


def is_direct_command(harness: str | None, content: object) -> bool:
    """Whether *content* sent to *harness* may run as a command instead of reaching the model."""
    name = canonicalize_harness(harness)
    agent = native_coding_agent_for_harness(name)
    if agent is not None:
        if agent.message_input == "parsed":
            return shell_command_from_input(content) is not None
        if agent.message_input == "prompt":
            return False
    elif not (
        # Not settled yet, so the message may still go to a terminal.
        name is None or name == "auto" or name in NATIVE_HARNESSES or name.endswith("-native")
    ):
        return False
    return _first_visible_character(_text(content)) == "!"


def _text(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(_text(block) for block in content)
    if isinstance(content, dict):
        text = content.get("text")
        return text if isinstance(text, str) else _text(content.get("content"))
    return ""


def _first_visible_character(text: str) -> str:
    """The first character left once a terminal drops invisible ones, in its plain-width form."""
    for character in text:
        # Separators, control and format characters, and combining marks.
        if unicodedata.category(character)[0] in "ZCM" or character in _BLANK_CHARACTERS:
            continue
        return unicodedata.normalize("NFKC", character)[:1]
    return ""
