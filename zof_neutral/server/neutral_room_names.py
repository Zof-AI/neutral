"""A message that opens with a name nobody in the room has, so it isn't done by someone else."""

from __future__ import annotations

import difflib
import re
from collections.abc import Iterable
from dataclasses import dataclass

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.neutral_rooms import RoomAgent, split_turns, tag_names

# A name ends like a tag does, so "@types/node", "@app.route(...)" and "@a@b.test" aren't names.
_OPENING_NAME = re.compile(r"\s*@([^\W_][\w-]{0,47})(?=[\s,:;!?]|\.(?:\s|$)|$)")
# A pasted decorator or annotation stands alone on its line, above the code it belongs to.
_DECORATED_CODE = re.compile(
    r"[ \t]*\n\s*(?:@|(?:async|def|class|public|private|protected|static|final|abstract"
    r"|export|function|const|fun|fn|pub|interface|enum|struct|void)\b)"
)


@dataclass(frozen=True)
class UnknownName:
    """The *name* as typed, and the *closest* one in the room, if any is close."""

    name: str
    closest: str | None


def unknown_opening_name(
    text: str, agents: list[RoomAgent], people: Iterable[str]
) -> UnknownName | None:
    """The name *text* opens by addressing when no agent, person or Zof here has it."""
    match = _OPENING_NAME.match(text)
    if match is None or split_turns(text, agents) or _DECORATED_CODE.match(text, match.end()):
        return None
    typed = match.group(1).casefold()
    names = list(people)
    for person in names:
        # Ids are often e-mail addresses; people are tagged by their first name too.
        known = {person, person.split("@")[0], *person.split()[:1]}
        if typed in {name.casefold() for name in known}:
            return None
    return UnknownName(match.group(1), _closest(typed, [*tag_names(agents), *names]))


def _closest(typed: str, names: list[str]) -> str | None:
    by_word = {
        word.casefold(): name
        for name in reversed(names)
        # An agent called "Claude Code · Menu finisher" is close to "@Menu" too.
        for word in (name, *re.split(r"[\s·]+", name))
        if word
    }
    starts = [word for word in by_word if word.startswith(typed) or typed.startswith(word)]
    if starts:
        return by_word[min(starts, key=lambda word: (abs(len(word) - len(typed)), word))]
    near = difflib.get_close_matches(typed, sorted(by_word), n=1, cutoff=0.6)
    return by_word[near[0]] if near else None


def refuse_unknown_name(unknown: UnknownName, default: RoomAgent | None) -> ZofNeutralError:
    """Why the message wasn't sent, and the two ways to send it."""
    hint = f" Did you mean @{unknown.closest}?" if unknown.closest else ""
    example = default.name if default else "Agent"
    return ZofNeutralError(
        f"No one here is called @{unknown.name}.{hint} To send it as typed, start it with an "
        f'agent\'s name, like "@{example} @{unknown.name} …".',
        code=ErrorCode.UNKNOWN_ROOM_NAME,
    )
