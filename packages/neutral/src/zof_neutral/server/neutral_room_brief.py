"""A compact hand-off brief built from the room's record, never from a transcript or a model."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from zof_neutral.server.neutral_rooms import _item_text
from zof_neutral.stores.entities.conversation import ConversationItem

BRIEF_CAP = 12_000
CUT = "(cut)"
CLOSING_LINE = "Read files in your copy for detail; ask in the room if something is unclear."
# Brought in as a brief alone: the person's files stayed on their computer.
BRIEF_ONLY_CLOSING_LINE = (
    "Only this brief came in; the session's files stayed on the person's computer, so your "
    "copy doesn't have them. Ask in the room if something is unclear."
)
# Fixed text first and no timestamps, so harnesses that cache prompt prefixes reuse it.
_HEADER = (
    "Hand-off brief\n"
    "You are taking over this work. This brief comes from the room's record, not a transcript."
)
_GOAL_MESSAGES = 5
_DECISIONS = 3
_REPLY_CHARS = 1_500
_MAX_PATHS = 60
# Per-section budgets; with the fixed text they stay well under the cap, and the
# full diff, when asked for, gets whatever is left.
_GOAL_CHARS = 2_000
_DECISION_CHARS = 4_600
_OPEN_CHARS = 800
_FILES_CHARS = 2_400
_CHECK_CHARS = 400


@dataclass(frozen=True)
class BriefLine:
    """One room message: *to* is the agent it assigns work to, *by* the agent that wrote it."""

    sender: str
    text: str
    to: str | None = None
    by: str | None = None


@dataclass(frozen=True)
class FileStat:
    path: str
    added: int | None
    removed: int | None


@dataclass(frozen=True)
class FileDiff:
    path: str
    patch: str


@dataclass(frozen=True)
class Brief:
    goal: tuple[BriefLine, ...]
    decisions: tuple[str, ...]
    files: tuple[FileStat, ...]
    last_check: str | None


def brief_line(
    item: ConversationItem, sender: str, *, to: str | None = None, by: str | None = None
) -> BriefLine:
    """Read a stored message the way room context does, so receipt details stay masked."""
    return BriefLine(sender, _item_text(item), to=to, by=by)


def build_brief(
    lines: Sequence[BriefLine],
    *,
    agent: str,
    files: Sequence[FileStat],
    last_check: str | None,
) -> Brief:
    """Pick what *agent* was asked and what it answered; the same inputs serve every hand-off."""
    goal = [line for line in lines if line.to == agent and line.text.strip()]
    replies = [line.text for line in lines if line.by == agent and line.text.strip()]
    return Brief(
        goal=tuple(goal[-_GOAL_MESSAGES:]),
        decisions=tuple(replies[-_DECISIONS:]),
        files=tuple(files),
        last_check=last_check,
    )


def render_brief(
    brief: Brief,
    *,
    with_diff: bool = False,
    diff_files: Sequence[FileDiff] | None = None,
    header: str = _HEADER,
    files_came: bool = True,
) -> str:
    """Render the brief within ``BRIEF_CAP``; full patches only when the person asks for them.

    Without *files_came* no files came with the brief, so it lists none and says so.
    """
    closing = CLOSING_LINE if files_came else BRIEF_ONLY_CLOSING_LINE
    files = [_section("Files changed", _file_lines(brief.files), _FILES_CHARS)]
    sections = [
        _section("Goal", _goal_lines(brief.goal), _GOAL_CHARS),
        _section("Decisions", _decision_lines(brief.decisions), _DECISION_CHARS),
        _section("Open items", _open_lines(brief.decisions), _OPEN_CHARS, tail=True),
        *(files if files_came else []),
        _section(
            "Last check",
            _quoted(brief.last_check)
            if brief.last_check and brief.last_check.strip()
            else ["No check has run."],
            _CHECK_CHARS,
        ),
    ]
    if with_diff and files_came:
        used = len("\n\n".join([header, *sections, closing])) + 2
        sections.append(_section("Full diff", _diff_lines(diff_files), BRIEF_CAP - used))
    return "\n\n".join([header, *sections, closing])


def estimate_tokens(text: str) -> int:
    return (len(text) + 3) // 4


def _section(title: str, body: list[str], budget: int, *, tail: bool = False) -> str:
    heading = f"## {title}"
    return "\n".join([heading, *_fit(body, budget - len(heading) - 1, tail=tail)])


def _fit(lines: list[str], budget: int, *, tail: bool = False) -> list[str]:
    """Keep whole lines within *budget* and mark a cut; *tail* keeps the end instead."""
    if len("\n".join(lines)) <= budget:
        return lines
    room = budget - len(CUT) - 1
    ordered = list(reversed(lines)) if tail else lines
    kept: list[str] = []
    used = 0
    for line in ordered:
        extra = len(line) + (1 if kept else 0)
        if used + extra > room:
            break
        kept.append(line)
        used += extra
    first = ordered[0] if ordered else ""
    quote = "> " if first.startswith("> ") else ""
    # A single over-long line still says something, if more than its quote fits.
    if not kept and room > len(quote):
        body, span = first[len(quote) :], room - len(quote)
        # A cut line keeps its quote, so its tail can't become a heading.
        kept = [quote + (body[len(body) - span :] if tail else body[:span])]
    if not kept:
        return [CUT]
    if tail:
        return [CUT, *reversed(kept)]
    return [*kept, CUT]


def _lines(text: str) -> list[str]:
    # Every break a reader may honour (form feed, U+2028 and the rest), not only "\n".
    return text.splitlines() or [""]


def _quoted(text: str) -> list[str]:
    # Quoted text can't start a line with "## ", so it never forges a section of the brief.
    return [f"> {line}" for line in _lines(text)]


def _one_line(text: str) -> str:
    return " ".join(_lines(text))


def _goal_lines(goal: tuple[BriefLine, ...]) -> list[str]:
    if not goal:
        return ["No message assigned this agent work."]
    out: list[str] = []
    for line in goal:
        first, *rest = _lines(line.text.strip())
        out.append(f"> {_one_line(line.sender)}: {first}")
        out.extend(f"> {more}" for more in rest)
    return out


def _decision_lines(decisions: tuple[str, ...]) -> list[str]:
    # The latest reply is quoted once, under Open items; this section holds the ones before it.
    if not decisions:
        return ["No replies yet."]
    earlier = decisions[:-1]
    if not earlier:
        return ["Only one reply so far; it is under Open items."]
    out: list[str] = []
    for number, reply in enumerate(earlier, 1):
        out.append(f"Reply {number} of {len(decisions)}:")
        out.extend(_fit(_quoted(reply.strip()), _REPLY_CHARS))
    out.append(f"Reply {len(decisions)} of {len(decisions)} is under Open items.")
    return out


def _open_lines(decisions: tuple[str, ...]) -> list[str]:
    if not decisions:
        return ["None recorded."]
    return _quoted(decisions[-1].strip())


def _file_lines(files: tuple[FileStat, ...]) -> list[str]:
    if not files:
        return ["No files changed."]
    out = []
    for stat in files[:_MAX_PATHS]:
        if stat.added is None or stat.removed is None:
            out.append(f"- {_one_line(stat.path)} (binary)")
        else:
            out.append(f"- {_one_line(stat.path)} +{stat.added} -{stat.removed}")
    if len(files) > _MAX_PATHS:
        out.append(f"and {len(files) - _MAX_PATHS} more files.")
    return out


def _diff_lines(diff_files: Sequence[FileDiff] | None) -> list[str]:
    if not diff_files:
        return ["The full diff isn't available."]
    out: list[str] = []
    for diff in diff_files:
        out.append(f"### {_one_line(diff.path)}")
        out.extend(_quoted(diff.patch))
    return out
