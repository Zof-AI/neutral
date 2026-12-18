"""Driver for test_chat_look_tmux.py: a real TerminalHost showing one chat turn.

Runs inside a tmux pane; the test captures the pane. ``CHAT_LOOK_STATE`` picks
the bottom strip: ``ready``, ``working`` or ``needs``.
"""

from __future__ import annotations

import asyncio
import os
import time
import traceback

from rich.text import Text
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
    elif state in ("approve", "approve-browser"):
        _show_approval(host, fmt, browser=state == "approve-browser")
    elif state == "room":
        _show_room(host, fmt)
    elif state == "needs":
        host.needs_you_getter = lambda: True
    host._invalidate_prompt()
    await asyncio.sleep(3600)


def _show_room(host: TerminalHost, fmt: RichBlockFormatter) -> None:
    # Imported here so the SDK-only states don't need the server package.
    from zof_neutral.repl import _room

    room = _room.room_from_members(
        {
            "people": [{"id": "me", "name": "Ada"}, {"id": "sam", "name": "Sam\x1b[31m"}],
            "agents": [
                {
                    "key": "codex",
                    "name": "Codex",
                    "status": "working",
                    "default": True,
                    "added_by": "me",
                },
                {
                    "key": "cc",
                    "name": "Claude Code · frontend",
                    "status": "idle",
                    "added_by": "sam",
                    "added_by_name": "Sam",
                },
                {
                    "key": "oc",
                    "name": "OpenCode · tests",
                    "status": "offline",
                    "added_by": "sam",
                    "added_by_name": "Sam",
                },
            ],
        },
        "me",
        "Checkout retry",
    )
    name, _ = room.author("sam")
    host.output(
        fmt.user_message(
            "Keep the old error text too.", author=name, detail="to Claude Code · frontend"
        )
    )
    agent = room.agent("cc")
    host.output(Text(""))
    host.output(
        fmt.agent_message(
            agent.name,
            'Kept it. The button says "Trying again".',
            room.whose(agent),
            "10:44",
            slot=agent.slot,
        )
    )
    host.pinned_rows_getter = lambda width: _room.agent_rows(room, width)

    def recipient(text: str) -> tuple[str, str, int] | None:
        target, note = room.recipient(text)
        target = target or room.default_agent()
        return (target.name, note, target.slot) if target else None

    host.recipient_getter = recipient


def _show_approval(host: TerminalHost, fmt: RichBlockFormatter, *, browser: bool) -> None:
    from zof_neutral_client import ElicitationRequestCtx

    from zof_neutral.repl import _repl

    ctx = ElicitationRequestCtx(
        elicitation_id="e1",
        message="Runs a command in your project.",
        requested_schema={},
        mode="url" if browser else "form",
        phase="tool_call",
        policy_name="ask before commands",
        content_preview="npm test -- login --repeat 20",
        response_id="r1",
    )
    url = "https://neutral.example/approve/e1" if browser else None
    for line in _repl._approval_card_lines(ctx, fmt, url):
        host.output(line)
    state = _repl._ApprovalState()
    state.begin(ctx.policy_name, ctx.phase, elicitation_id="e1", url_mode=browser)
    host.open_card(_repl._approval_card(ctx, fmt, state, host, url))


def _add_changes(host: TerminalHost, fmt: RichBlockFormatter) -> None:
    from zof_neutral_ui_sdk.terminal import Overlay, OverlayTarget

    from zof_neutral.repl import _changes, _repl

    files = {
        "tests/login.test.ts": (
            "await page.goto('/login')\nawait sleep(500)\nexpect(user).ok()\n",
            "await page.goto('/login')\nawait cookieSaved()\nexpect(user).ok()\n"
            "expect(cookie).set()\n",
        ),
        "tests/helpers/session.ts": (None, "export const cookieSaved = () => waitFor('sid')\n"),
    }

    async def targets() -> list[OverlayTarget]:
        rows = [
            _changes.ChangedFile("tests/login.test.ts", "modified", 2, 1),
            _changes.ChangedFile("tests/helpers/session.ts", "created", None, None),
        ]
        return [OverlayTarget(key=f.path, label=_changes.file_label(f)) for f in rows]

    async def builder(target: OverlayTarget | None) -> object:
        if target is None:
            return _changes.no_changes()
        before, after = files[target.key]
        return _changes.render_diff(
            target.key, before, after, good=fmt.success, bad=fmt.error, muted=fmt.muted
        )

    host.add_overlay(
        Overlay(
            trigger=_repl.CHANGES_TRIGGER,
            builder=builder,
            targets_builder=targets,
            title=" Changes",
            close_hint="Esc back",
            sidebar_width=36,
        )
    )
    host.open_overlay(_repl.CHANGES_TRIGGER)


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
    if state == "changes":
        _add_changes(host, fmt)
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
