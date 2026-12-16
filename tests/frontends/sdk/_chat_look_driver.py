"""Driver for test_chat_look_tmux.py: a real TerminalHost showing one chat turn.

Runs inside a tmux pane; the test captures the pane. ``CHAT_LOOK_STATE`` picks
the bottom strip: ``ready``, ``working`` or ``needs``.
"""

from __future__ import annotations

import asyncio
import os
import time
import traceback

from zof_neutral_client import BlockContext, ResponseStartBlock, TextChunk, TextDone
from zof_neutral_ui_sdk.terminal import _look
from zof_neutral_ui_sdk.terminal._formatter import RichBlockFormatter
from zof_neutral_ui_sdk.terminal._host import TerminalHost

REPLY = (
    "The test reads the session before the cookie is saved, so a slow write makes it "
    "fail. I'll wait for the cookie instead of sleeping."
)


async def _drive(host: TerminalHost, fmt: RichBlockFormatter, state: str) -> None:
    await asyncio.sleep(0.4)
    host.output(fmt.welcome("Claude Code"))
    # A name carrying an escape sequence must print as inert marks.
    host.output(
        fmt.user_message("The login test fails about once in ten runs.\x1b[31m Find out why.")
    )
    ctx = BlockContext()
    for block in (
        ResponseStartBlock(ctx=ctx, model="claude", response_id="r1"),
        TextChunk(ctx=ctx, text=REPLY),
        TextDone(ctx=ctx, full_text=REPLY),
    ):
        for item in fmt.format(block):
            host.output(item)
    if state == "working":
        _look.elapsed = lambda _secs: "12s"  # a still clock for a stable capture
        host._stream_start = time.monotonic() - 12
        host._tasks.append(asyncio.create_task(asyncio.sleep(3600)))
    elif state == "needs":
        host.needs_you_getter = lambda: True
    host._invalidate_prompt()
    await asyncio.sleep(3600)


def _report(task: asyncio.Task[None]) -> None:
    # The pane is the only output; a driver failure must show there, not vanish.
    if not task.cancelled() and task.exception() is not None:
        with open(os.environ.get("CHAT_LOOK_ERR", os.devnull), "w") as fh:
            traceback.print_exception(task.exception(), file=fh)


async def main() -> None:
    state = os.environ.get("CHAT_LOOK_STATE", "ready")
    host = TerminalHost(model_name="Claude Code", theme="dark", history_file=os.devnull)
    fmt = RichBlockFormatter(theme="dark")
    fmt.agent_name = "Claude Code"
    fmt.clock = lambda: "10:38"
    async with host:
        task = asyncio.create_task(_drive(host, fmt, state))
        task.add_done_callback(_report)

        async def handler(_text: str) -> None:
            return None

        try:
            await host.run(handler)
        finally:
            task.cancel()


if __name__ == "__main__":
    asyncio.run(main())
