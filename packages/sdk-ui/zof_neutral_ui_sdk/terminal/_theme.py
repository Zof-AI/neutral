"""Theme definitions for the terminal TUI.

The terminal UI cannot reliably detect whether the user's emulator is
using a light or dark background.  Keep the palette explicit and
mutable so the REPL can offer a small ``/theme`` command instead of
hard-coding dark-terminal assumptions in Markdown and status-bar
rendering.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, cast

from rich.theme import Theme

TerminalThemeName = Literal["dark", "light"]


@dataclass(frozen=True)
class TerminalTheme:
    """Palette used by Rich and prompt-toolkit terminal rendering."""

    name: TerminalThemeName
    code_theme: str
    accent: str
    muted: str
    assistant: str
    warning: str
    error: str
    success: str
    reasoning_style: str
    toolbar_background: str
    toolbar_model: str
    rich_theme: Theme


DARK_THEME = TerminalTheme(
    name="dark",
    code_theme="monokai",
    accent="#FF5CB4",
    muted="#99958A",
    assistant="bold",
    warning="#E8B45A",
    error="bold #FF8B84",
    success="#6CC487",
    reasoning_style="dim italic #99958A",
    toolbar_background="",
    toolbar_model="#99958A",
    rich_theme=Theme(),
)

LIGHT_THEME = TerminalTheme(
    name="light",
    code_theme="default",
    accent="#B0146B",
    muted="#67645B",
    assistant="bold",
    warning="#855000",
    error="bold #AC2420",
    success="#17692F",
    reasoning_style="italic #67645B",
    toolbar_background="",
    toolbar_model="#67645B",
    rich_theme=Theme(
        {
            # Rich's built-in Markdown style for inline code is
            # ``bold cyan on black``. That works on dark terminals but
            # leaves black boxes in light mode, even when code blocks
            # use a light Pygments theme. Override the semantic
            # Markdown code style alongside the rest of the light
            # palette so inline code reads as a subtle light chip.
            "markdown.code": "not bold black on bright_white",
        }
    ),
)

THEMES: dict[TerminalThemeName, TerminalTheme] = {
    "dark": DARK_THEME,
    "light": LIGHT_THEME,
}


def get_theme(name: TerminalThemeName | str) -> TerminalTheme:
    """Return the named terminal theme, raising ``ValueError`` if unknown."""

    key = name.lower()
    try:
        return THEMES[cast(TerminalThemeName, key)]
    except KeyError as exc:
        raise ValueError(f"unknown theme {name!r}; expected dark or light") from exc
