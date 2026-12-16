"""Approvals in the terminal: one card, No first, a key only moves the choice, Enter confirms."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from prompt_toolkit.formatted_text import to_plain_text
from zof_neutral_client import ElicitationRequestCtx
from zof_neutral_ui_sdk.terminal import RichBlockFormatter, TerminalHost
from zof_neutral_ui_sdk.terminal import _host as host_mod

from zof_neutral.repl import _repl


def _ctx(**over: Any) -> ElicitationRequestCtx:
    base: dict[str, Any] = {
        "elicitation_id": "e1",
        "message": "Runs a command in your project.",
        "policy_name": "ask before commands",
        "phase": "tool_call",
        "content_preview": "npm test -- login --repeat 20",
        "requested_schema": {},
        "mode": "form",
        "response_id": "r1",
    }
    base.update(over)
    return ElicitationRequestCtx(**base)


@pytest.fixture
def settled(monkeypatch: pytest.MonkeyPatch) -> None:
    # Cards ignore Enter for half a second; tests don't wait for it.
    monkeypatch.setattr(host_mod, "CARD_SETTLE_SECONDS", 0.0)


def _setup(
    full_url: str | None = None,
) -> tuple[TerminalHost, Any, _repl._ApprovalState, asyncio.Future[bool]]:
    host = TerminalHost(model_name="Claude Code")
    fmt = RichBlockFormatter()
    fmt.agent_name = "Claude Code"
    state = _repl._ApprovalState()
    future = state.begin(
        "ask before commands", "tool_call", elicitation_id="e1", url_mode=full_url is not None
    )
    card = _repl._approval_card(_ctx(), fmt, state, host, full_url)
    host.open_card(card)
    future.add_done_callback(lambda _f: host.close_card())
    return host, card, state, future


def _rows(host: TerminalHost) -> list[str]:
    return [to_plain_text(r) for r in host._pinned_rows(80)]


@pytest.mark.asyncio
async def test_no_is_first_and_selected() -> None:
    host, card, _state, _future = _setup()
    assert _rows(host)[0] == "  › n  No"
    assert [k for k, _ in card.choices] == ["n", "t", "y", "a"]
    assert "Yes, and don't ask again for ask before commands in this chat" in _rows(host)[3]


@pytest.mark.asyncio
async def test_enter_on_a_fresh_card_does_nothing() -> None:
    host, _card, state, future = _setup()
    assert host._card_enter("") is True
    assert state.pending and not future.done()


@pytest.mark.asyncio
async def test_enter_confirms_the_selected_choice(settled: None) -> None:
    host, card, _state, future = _setup()
    card.selected = 2  # y
    assert host._card_enter("")
    assert future.result() is True
    await asyncio.sleep(0)
    assert host.card is None


@pytest.mark.asyncio
async def test_enter_alone_declines(settled: None) -> None:
    host, _card, _state, future = _setup()
    host._card_enter("")
    assert future.result() is False


@pytest.mark.asyncio
async def test_a_sentence_never_answers(settled: None) -> None:
    host, _card, state, future = _setup()
    assert host._card_enter("sure, but only for tests") is False
    assert state.pending and not future.done()


@pytest.mark.asyncio
async def test_old_typed_answers_still_work(settled: None) -> None:
    for typed, want in (("y", True), ("yes", True), ("a", True), ("n", False), ("no", False)):
        host, _card, _state, future = _setup()
        assert host._card_enter(typed)
        assert future.result() is want, typed


@pytest.mark.asyncio
async def test_browser_only_offers_the_page_and_no(settled: None) -> None:
    host, card, state, future = _setup("https://example.test/approve/e1")
    assert [k for k, _ in card.choices] == ["o", "n"]
    assert _rows(host)[0] == "  › o  Open the page"
    assert host._card_enter("y") is True
    assert not future.done() and state.pending
    assert "Nothing was approved. It needs your browser." in "\n".join(_rows(host))


@pytest.mark.asyncio
async def test_browser_only_can_still_be_declined(settled: None) -> None:
    host, _card, _state, future = _setup("https://example.test/approve/e1")
    assert host._card_enter("n")
    assert future.result() is False


@pytest.mark.asyncio
async def test_opening_the_page_approves_nothing(
    settled: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import webbrowser

    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    host, _card, state, future = _setup("https://example.test/approve/e1")
    host._card_enter("")
    assert opened == ["https://example.test/approve/e1"]
    assert state.pending and not future.done()
    assert host.card is not None


@pytest.mark.asyncio
async def test_an_answer_given_elsewhere_closes_the_card() -> None:
    host, _card, state, future = _setup()
    assert state.resolve_elsewhere("e1", "decline")
    await asyncio.sleep(0)
    assert future.result() is False and host.card is None


def test_card_text_is_inert() -> None:
    fmt = RichBlockFormatter()
    fmt.agent_name = "Bad\x1b]0;x\x07"
    ctx = _ctx(message="m\x1b[2J", content_preview="rm -rf /\x1b[31m", policy_name="p\x1b[1m")
    lines = _repl._approval_card_lines(ctx, fmt, "https://e.test/\x1b[0m")
    for line in lines:
        assert "\x1b" not in line.plain and "\x07" not in line.plain
    card = _repl._approval_card(
        ctx, fmt, _repl._ApprovalState(), TerminalHost(model_name="x"), None
    )
    assert all("\x1b" not in label for _, label in card.choices)


def test_browser_card_keeps_the_link_in_history() -> None:
    fmt = RichBlockFormatter()
    lines = [t.plain for t in _repl._approval_card_lines(_ctx(), fmt, "https://e.test/approve/e1")]
    assert "  https://e.test/approve/e1" in lines
    assert any("needs your browser" in t for t in lines)


@pytest.mark.asyncio
async def test_keys_while_a_card_waits(settled: None) -> None:
    host, _card, _state, _future = _setup()
    bar = to_plain_text(host.build_toolbar())
    assert bar.startswith("  ! needs you")
    assert bar.rstrip().endswith("↑↓ choose   Enter confirm")
    assert "Your answer" in to_plain_text(host.build_prompt())
