"""What changed in a chat: files listed, one file's change numbered, failures said plainly."""

from __future__ import annotations

import io
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from rich.console import Console

from zof_neutral.repl import _changes

STYLES = {"good": "green", "bad": "red", "muted": "dim"}


def _plain(item: Any, width: int = 80) -> str:
    buf = io.StringIO()
    Console(file=buf, width=width, color_system=None).print(item)
    return buf.getvalue()


def test_parse_changes_keeps_good_rows_only() -> None:
    files = _changes.parse_changes(
        {
            "data": [
                {"path": "api/pay.ts", "status": "modified", "lines_added": 4, "lines_removed": 2},
                {"path": "new.ts", "status": "created"},
                {"status": "deleted"},
                "junk",
                {"path": "x", "status": "weird", "lines_added": "3"},
            ]
        }
    )
    assert [f.path for f in files] == ["api/pay.ts", "new.ts", "x"]
    assert files[2].status == "modified" and files[2].added is None
    assert _changes.parse_changes("nonsense") == []


def test_file_labels() -> None:
    files = _changes.parse_changes(
        {
            "data": [
                {"path": "a.ts", "status": "modified", "lines_added": 4, "lines_removed": 2},
                {"path": "b.ts", "status": "created"},
                {"path": "c.ts", "status": "deleted"},
                {"path": "evil\x1b[2J.ts", "status": "created"},
            ]
        }
    )
    labels = [_changes.file_label(f) for f in files]
    assert labels[:3] == ["a.ts  +4 -2", "b.ts  new", "c.ts  deleted"]
    assert "\x1b" not in labels[3]


def test_diff_has_line_numbers_marks_and_a_summary() -> None:
    before = "a\nb\nc\n"
    after = "a\nB\nc\nd\n"
    out = _plain(_changes.render_diff("x.py", before, after, **STYLES))
    assert "x.py  changed · Added 2 lines, removed 1" in out
    assert "    2 - b" in out
    assert "    2 + B" in out
    assert "    4 + d" in out
    assert "    1   a" in out


def test_new_and_deleted_files() -> None:
    assert "new · Added 1 line, removed 0" in _plain(
        _changes.render_diff("n", None, "x\n", **STYLES)
    )
    assert "deleted · Added 0 lines, removed 1" in _plain(
        _changes.render_diff("d", "x\n", None, **STYLES)
    )


def test_binary_files_point_to_the_web() -> None:
    out = _plain(_changes.render_diff("logo.png", "\x00\x01", "\x00\x02", **STYLES))
    assert "binary" in out and "Open it on the web" in out


def test_long_changes_say_how_much_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_changes, "MAX_DIFF_LINES", 5)
    out = _plain(_changes.render_diff("big", "", "\n".join(str(i) for i in range(20)), **STYLES))
    assert "15 more lines. Open the file on the web to see all of it." in out


def test_changed_text_is_inert() -> None:
    out = _plain(_changes.render_diff("p\x1b]0;t\x07", "a\n", "b\x1b[31m\n", **STYLES))
    assert "\x1b" not in out and "\x07" not in out


def _client(answer: Any) -> Any:
    async def get(url: str, timeout: Any) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return (
            httpx.Response(status, json=body)
            if not isinstance(body, bytes)
            else httpx.Response(status, content=body)
        )

    return SimpleNamespace(_http=SimpleNamespace(get=get), _base_url="http://s")


@pytest.mark.asyncio
async def test_fetch_failures_are_sentences() -> None:
    assert (
        await _changes.fetch_changes(_client(httpx.ConnectError("x")), "c")
        == "the server didn't answer"
    )
    # A chat with nothing to compare shows the empty view, not an error.
    assert await _changes.fetch_changes(_client((404, {})), "c") == []
    assert (
        await _changes.fetch_changes(
            _client((503, {"error": {"message": "No runner is connected."}})), "c"
        )
        == "No runner is connected."
    )
    assert (
        await _changes.fetch_changes(_client((200, b"<html>")), "c")
        == "the server sent something unreadable"
    )
    assert (
        await _changes.fetch_diff(_client((500, b"oops")), "c", "a.ts")
        == "the server answered 500"
    )


@pytest.mark.asyncio
async def test_fetch_diff_reads_before_and_after() -> None:
    got = await _changes.fetch_diff(
        _client((200, {"before": None, "after": "x"})), "c", "dir/a b.ts"
    )
    assert got == (None, "x")


def test_the_changes_key_and_command_open_the_view() -> None:
    from zof_neutral_ui_sdk.terminal import Overlay, TerminalHost

    from zof_neutral.repl import _repl

    host = TerminalHost(model_name="x")

    async def builder(_t: Any) -> str:
        return ""

    host.add_overlay(Overlay(trigger=_repl.CHANGES_TRIGGER, builder=builder))
    assert host._kb.get_bindings_for_keys(("c-x", "d"))
    host.open_overlay(_repl.CHANGES_TRIGGER)
    assert host._pending_overlay == _repl.CHANGES_TRIGGER
    assert "/changes" in _repl.COMMANDS


def test_huge_files_are_not_diffed() -> None:
    import time

    before = "same\n" * 50_000
    after = before + "one more\n"
    start = time.monotonic()
    out = _plain(_changes.render_diff("lock.json", before, after, **STYLES))
    assert time.monotonic() - start < 2
    assert "Too large to show here. Open it on the web." in out
    big = "x" * 1_100_000
    assert "Too large" in _plain(_changes.render_diff("blob.txt", None, big, **STYLES))
