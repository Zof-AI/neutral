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


def opens_with_name(text: str) -> bool:
    """Whether *text* opens like it addresses someone; cheap, so most messages stop here."""
    match = _OPENING_NAME.match(text)
    return match is not None and not _DECORATED_CODE.match(text, match.end())


def unknown_opening_name(
    text: str, agents: list[RoomAgent], people: Iterable[str], *, absent_answered: bool = True
) -> UnknownName | None:
    """The name *text* opens by addressing when no agent, person or Zof here has it.

    *absent_answered*: a known kind that isn't in the room, like "@Goose", gets its own reply.
    """
    match = _OPENING_NAME.match(text)
    if match is None or not opens_with_name(text):
        return None
    names = list(people)
    turns = split_turns(text, agents)
    if turns and (turns[0].kind != "absent" or absent_answered):
        return None
    if _addresses_person(text, match.group(1), names):
        return None
    return UnknownName(
        match.group(1), _closest(match.group(1).casefold(), [*tag_names(agents), *names])
    )


def _addresses_person(text: str, typed: str, names: list[str]) -> bool:
    """Ids are often e-mail addresses, and people are called by their first name too."""
    said = text.lstrip()[1:].casefold()
    for person in names:
        if typed.casefold() in {
            part.casefold() for part in (person.split("@")[0], *person.split()[:1])
        }:
            return True
        full = person.casefold()
        if said.startswith(full) and (len(said) == len(full) or not said[len(full)].isalnum()):
            return True
    return False


def _closest(typed: str, names: list[str]) -> str | None:
    by_word = {
        word.casefold(): name
        for name in reversed(names)
        # An agent called "Claude Code · Menu finisher" is close to "@Menu" too.
        for word in (name, *re.split(r"[\s·]+", name))
        if word
    }
    starts = [word for word in by_word if word.startswith(typed) or _runs_on(typed, word)]
    if starts:
        return by_word[min(starts, key=lambda word: (abs(len(word) - len(typed)), word))]
    near = difflib.get_close_matches(typed, sorted(by_word), n=1, cutoff=0.7)
    return by_word[near[0]] if near else None


def _runs_on(typed: str, word: str) -> bool:
    """Whether more text follows *word* without a space, as in "codex-fix" or "codex修复"."""
    rest = typed[len(word) :]
    return typed.startswith(word) and bool(rest) and not (rest[0].isascii() and rest[0].isalnum())


def refuse_unknown_name(unknown: UnknownName, default: RoomAgent | None) -> ZofNeutralError:
    """Why the message wasn't sent, and the two ways to send it."""
    hint = f" Did you mean @{unknown.closest}?" if unknown.closest else ""
    example = default.name if default else "Agent"
    return ZofNeutralError(
        f"No one here is called @{unknown.name}.{hint} To send it as typed, start it with an "
        f'agent\'s name, like "@{example} @{unknown.name} …".',
        code=ErrorCode.UNKNOWN_ROOM_NAME,
    )
