"""Neutral's shared terminal look: marks, rules, name lines and the status line.

Every chat screen builds its bottom strip and name lines from these helpers so
narrow terminals, ``NO_COLOR`` and ASCII-only terminals behave the same way.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass

from wcwidth import wcswidth

from ._linkify import visible_controls

# Agent name colours by join slot (shared look section 8); people stay neutral, "You" pink.
AGENT_COLOURS: dict[str, tuple[str, ...]] = {
    "dark": ("#9DEEF7", "#927FE7", "#4B99A9", "#CBBAEB", "#6AA7F4"),
    "light": ("#0871C1", "#612F8D", "#2A4752", "#835F8C", "#17226D"),
}

GUTTER = 2
RIGHT_MARGIN = 2
TEXT_WRAP = 96

_UNICODE_MARKS = {
    "working": "●",
    "ready": "○",
    "idle": "○",
    "needs": "!",
    "done": "✓",
    "stopped": "✗",
    "offline": "◌",
    "select": "›",
    "rule": "─",
}
_ASCII_MARKS = {
    "working": "*",
    "ready": "o",
    "idle": "o",
    "needs": "!",
    "done": "ok",
    "stopped": "x",
    "offline": "-",
    "select": ">",
    "rule": "-",
}


def no_color() -> bool:
    """True when the user asked for no colour (https://no-color.org)."""
    return bool(os.environ.get("NO_COLOR"))


def ascii_only() -> bool:
    """True when the terminal can't be trusted with Unicode marks."""
    if os.environ.get("ZOF_NEUTRAL_ASCII") == "1" or os.environ.get("TERM") == "dumb":
        return True
    encoding = (getattr(sys.stdout, "encoding", None) or "").lower()
    return bool(encoding) and "utf" not in encoding


def mark(state: str) -> str:
    """The mark for a state word, e.g. ``mark("working") == "●"``."""
    table = _ASCII_MARKS if ascii_only() else _UNICODE_MARKS
    return table[state]


def clean(text: str) -> str:
    """One-line form of untrusted text: controls show as marks and can't act."""
    return " ".join(visible_controls(text, one_line=True).split())


def width(text: str) -> int:
    """Visible width in terminal columns."""
    w = wcswidth(text)
    return w if w >= 0 else len(text)


def fit(text: str, room: int) -> str:
    """Cut ``text`` to ``room`` columns, ending with an ellipsis when cut."""
    if room <= 0:
        return ""
    if width(text) <= room:
        return text
    out = ""
    for ch in text:
        if width(out + ch) > room - 1:
            break
        out += ch
    return out + "…"


def rule_width(columns: int) -> int:
    """Lines start in column 3 and stop two columns before the right edge."""
    return max(1, columns - GUTTER - RIGHT_MARGIN)


def lower_rule(columns: int) -> str:
    return " " * GUTTER + mark("rule") * rule_width(columns)


@dataclass(frozen=True)
class RuleParts:
    """The upper line split into styled parts: dash, label, detail and the tail."""

    lead: str
    label: str
    detail: str
    tail: str


def upper_rule(label: str, detail: str, columns: int) -> RuleParts:
    """``  ─ To Claude Code  detail ─────`` fitted to the window, label first."""
    line = mark("rule")
    total = rule_width(columns)
    lead = " " * GUTTER + line + " "
    room = total - 2 - 1
    label = fit(clean(label), max(1, room))
    detail = clean(detail)
    left = room - width(label)
    # The detail shows whole or not at all; the name matters more.
    detail = detail if detail and width(detail) <= left - 2 else ""
    used = width(label) + (2 + width(detail) if detail else 0)
    tail_len = max(0, total - 2 - used - 1)
    tail = " " + line * tail_len if tail_len else ""
    return RuleParts(lead=lead, label=label, detail=("  " + detail) if detail else "", tail=tail)


def status_parts(
    state: str, keys: list[tuple[str, str]], columns: int
) -> tuple[str, list[tuple[str, str]], int]:
    """Fit the status line: the state never drops, keys drop from the left.

    Returns the state text, the keys that fit and the padding between them.
    """
    room = max(1, columns - GUTTER - RIGHT_MARGIN)
    state = fit(state, room)
    kept = list(keys)

    def keys_width(items: list[tuple[str, str]]) -> int:
        return sum(width(k) + 1 + width(a) for k, a in items) + 3 * max(0, len(items) - 1)

    while kept and width(state) + 3 + keys_width(kept) > room:
        kept.pop(0)
    pad = room - width(state) - keys_width(kept) if kept else 0
    return state, kept, pad


def elapsed(seconds: int) -> str:
    """``12s``, ``4m``, ``2h``, ``1d``: the clock is the sign of life, no spinner."""
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def agent_colour(theme: str, slot: int = 1) -> str:
    """The colour for an agent's name; slots past five repeat from the first."""
    colours = AGENT_COLOURS.get(theme, AGENT_COLOURS["dark"])
    return colours[(max(1, slot) - 1) % len(colours)]
