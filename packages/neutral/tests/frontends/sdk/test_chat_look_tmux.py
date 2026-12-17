"""The chat screen in a real tmux pane: what a person sees, at three widths and without colour."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")

DRIVER = Path(__file__).with_name("_chat_look_driver.py")
ROOT = Path(__file__).resolve().parents[5]

WORKING_80 = """\
  Neutral  Claude Code
  Type a message. ? shows keys, /help commands.

  You  10:38
  The login test fails about once in ten runs.␛[31m Find out why.

  Claude Code  10:38
  The test reads the session before the cookie is saved, so a slow write makes
  it fail. I'll wait for the cookie instead of sleeping.

  ─ To Claude Code  adds to the reply in progress ────────────────────────────
  ›

  ────────────────────────────────────────────────────────────────────────────
  ● working 12s                                              Esc stop   ? keys"""


def _capture(
    state: str, cols: int, rows: int, *, env: dict[str, str] | None = None, ansi: bool = False
) -> str:
    sock = f"chat-look-{uuid.uuid4().hex[:8]}"
    tmux = ["tmux", "-L", sock, "-f", os.devnull]
    path = os.pathsep.join(
        str(ROOT / p) for p in ("packages/neutral/src", "packages/sdk-ui", "packages/sdk-python")
    )
    extra = " ".join(f"{k}={v}" for k, v in (env or {}).items())
    cmd = f"env PYTHONPATH={path} CHAT_LOOK_STATE={state} {extra} {sys.executable} {DRIVER}"
    subprocess.run(
        [*tmux, "new-session", "-d", "-s", "t", "-x", str(cols), "-y", str(rows), cmd], check=True
    )
    try:
        last, same = "", 0
        for _ in range(160):
            time.sleep(0.25)
            flags = ["-e"] if ansi else []
            now = subprocess.run(
                [*tmux, "capture-pane", "-p", *flags, "-t", "t"], capture_output=True, text=True
            ).stdout
            same = (
                same + 1
                if now == last and ("? keys" in now or "Esc back" in now or "Enter confirm" in now)
                else 0
            )
            last = now
            if same >= 4:
                break
        return last
    finally:
        subprocess.run([*tmux, "kill-server"], capture_output=True)


def _rows(screen: str) -> list[str]:
    return [r.rstrip() for r in screen.rstrip("\n").split("\n")]


def test_working_chat_at_80_columns_matches_the_design() -> None:
    screen = "\n".join(_rows(_capture("working", 80, 24))).strip("\n")
    assert screen == WORKING_80


@pytest.mark.parametrize("cols", [40, 60, 120])
def test_nothing_spills_past_the_window(cols: int) -> None:
    screen = _capture("ready", cols, 24)
    assert "○ ready" in screen
    assert "To Claude Code" in screen
    for row in screen.split("\n"):
        assert len(row.rstrip()) <= cols - 2 or not row.startswith("  ─")


def test_needs_you_in_a_short_window_keeps_box_and_status() -> None:
    rows = _rows(_capture("needs", 60, 16))
    tail = [r for r in rows if r][-4:]
    assert tail[0].startswith("  ─ Your answer ─")
    assert tail[1] == "  ›"
    assert tail[2].startswith("  ─")
    assert tail[3].startswith("  ! needs you")


def test_no_color_keeps_marks_and_words_but_no_colour() -> None:
    screen = _capture("working", 80, 24, env={"NO_COLOR": "1"}, ansi=True)
    assert "● working" in screen
    colours = {*range(30, 38), 38, *range(40, 48), 48, *range(90, 98), *range(100, 108)}
    for params in re.findall(r"\x1b\[([0-9;]*)m", screen):
        assert not colours & {int(p) for p in params.split(";") if p}, params


ROOM_80_TAIL = """\
  Sam␛[31m  to Claude Code · frontend · 10:38
  Keep the old error text too.

  Claude Code · frontend  Sam's · 10:44
  Kept it. The button says "Trying again".

  ─ Checkout retry  2 people · 3 agents
    ● working    Codex                     yours
    ○ idle       Claude Code · frontend    Sam's
    ◌ offline    OpenCode · tests          Sam's

  ─ To Codex ─────────────────────────────────────────────────────────────────
  ›

  ────────────────────────────────────────────────────────────────────────────
  ○ ready                                                               ? keys"""


def test_room_at_80_columns_names_everyone_and_lists_agents() -> None:
    screen = "\n".join(_rows(_capture("room", 80, 40))).strip("\n")
    assert screen.endswith(ROOM_80_TAIL), screen


def test_room_in_a_narrow_window_folds_the_list() -> None:
    rows = [r for r in _rows(_capture("room", 50, 30)) if r]
    assert "    Agents: 1 working, 2 not" in rows
    assert all(len(r) <= 50 for r in rows)


APPROVE_80_TAIL = """\
! Claude Code asks before it goes on
  Runs a command in your project.

    npm test -- login --repeat 20
    rule: ask before commands

  › n  No
    t  No, and tell Claude Code what to do
    y  Yes, once
    a  Yes, and don't ask again for commands in this chat

  ─ Your answer ──────────────────────────────────────────────────────────────
  ›

  ────────────────────────────────────────────────────────────────────────────
  ! needs you                                        ↑↓ choose   Enter confirm"""


def test_approval_card_at_80_columns() -> None:
    screen = "\n".join(_rows(_capture("approve", 80, 40))).strip("\n")
    assert screen.endswith(APPROVE_80_TAIL), screen


def test_browser_approval_shows_the_link_and_no_yes() -> None:
    screen = _capture("approve-browser", 80, 40)
    assert "  https://neutral.example/approve/e1" in screen
    assert "› o  Open the page" in screen
    assert "    n  No" in screen
    assert "Yes" not in screen


def test_changes_view_lists_files_and_numbers_the_change() -> None:
    screen = _capture("changes", 100, 24)
    assert "tests/login.test.ts  +2 -1" in screen
    assert "tests/helpers/session.ts  new" in screen
    assert "tests/login.test.ts  changed · Added 2 lines, removed 1" in screen
    assert "    2 - await sleep(500)" in screen
    assert "    2 + await cookieSaved()" in screen
    assert "Esc back" in screen
