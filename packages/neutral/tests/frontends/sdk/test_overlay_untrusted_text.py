"""Names and errors shown in an overlay never reach the terminal as control sequences."""

from __future__ import annotations

import asyncio
import io

import pytest
from prompt_toolkit.application import create_app_session
from prompt_toolkit.data_structures import Size
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output.vt100 import Vt100_Output
from zof_neutral_ui_sdk.terminal._host import Overlay, OverlayTarget, TerminalHost

_HOSTILE = "t\x01\x1b]0;PWN\x07\x02"


@pytest.mark.parametrize("place", ["label", "content", "builder error", "targets error"])
async def test_overlay_text_cannot_control_the_terminal(place: str) -> None:
    async def targets() -> list[OverlayTarget]:
        if place == "targets error":
            raise RuntimeError(_HOSTILE)
        label = _HOSTILE if place == "label" else "main"
        return [OverlayTarget(key="main", label=label)]

    async def build(_target: OverlayTarget | None) -> str:
        if place == "builder error":
            raise RuntimeError(_HOSTILE)
        return f"\x1b[31mred\x1b[0m {_HOSTILE}" if place == "content" else "ready"

    screen = io.StringIO()
    with create_pipe_input() as keys:
        output = Vt100_Output(screen, lambda: Size(rows=24, columns=100), term="xterm-256color")
        with create_app_session(input=keys, output=output):
            overlay = Overlay(trigger="c-o", builder=build, targets_builder=targets, title="T")

            async def close_soon() -> None:
                await asyncio.sleep(0.5)
                keys.send_text("q")

            closing = asyncio.create_task(close_soon())
            await asyncio.wait_for(TerminalHost()._show_overlay(overlay), 10)
            await closing

    shown = screen.getvalue()
    assert "\x1b]0;PWN" not in shown
    if place != "targets error":
        # With no targets there is no sidebar to show their error in.
        assert "PWN" in shown
