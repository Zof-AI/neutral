"""The shared terminal look: typing area, status line and name lines."""

from __future__ import annotations

import pytest
from prompt_toolkit.formatted_text import to_plain_text
from rich.console import Console
from zof_neutral_ui_sdk.terminal import RichBlockFormatter, TerminalHost, _look


def _render(item: object, width: int = 80) -> str:
    console = Console(width=width, color_system=None, record=True, file=open("/dev/null", "w"))  # noqa: SIM115
    console.print(item)
    return console.export_text()


@pytest.fixture
def cols(monkeypatch: pytest.MonkeyPatch) -> object:
    def set_cols(n: int, rows: int = 30) -> None:
        monkeypatch.setattr("zof_neutral_ui_sdk.terminal._host._term_width", lambda: n)
        monkeypatch.setattr("zof_neutral_ui_sdk.terminal._host._term_height", lambda: rows)

    return set_cols


def test_upper_rule_names_the_recipient_and_stops_two_columns_early() -> None:
    parts = _look.upper_rule("To Claude Code", "adds to the reply in progress", 80)
    line = parts.lead + parts.label + parts.detail + parts.tail
    assert line.startswith("  ─ To Claude Code  adds to the reply in progress ─")
    assert _look.width(line) == 78


def test_upper_rule_drops_the_detail_before_the_name_when_narrow() -> None:
    parts = _look.upper_rule("To Claude Code", "adds to the reply in progress", 30)
    assert parts.label == "To Claude Code"
    assert parts.detail == ""
    assert _look.width(parts.lead + parts.label + parts.tail) <= 28


def test_upper_rule_makes_escape_sequences_inert() -> None:
    parts = _look.upper_rule("To \x1b]0;owned\x07Agent", "", 80)
    assert "\x1b" not in parts.label and "\x07" not in parts.label


def test_status_line_never_drops_the_state(cols) -> None:  # type: ignore[no-untyped-def]
    state, keys, _ = _look.status_parts("● working 12s", [("Esc", "stop"), ("?", "keys")], 20)
    assert state == "● working 12s"
    assert keys == []


def test_status_keys_drop_before_the_state() -> None:
    _, keys, _ = _look.status_parts("● working 12s", [("Esc", "stop"), ("?", "keys")], 32)
    assert keys == [("?", "keys")]


def test_ready_not_sleeping(cols) -> None:  # type: ignore[no-untyped-def]
    cols(80)
    host = TerminalHost(model_name="Claude Code")
    bar = to_plain_text(host.build_toolbar())
    assert bar.startswith("  ○ ready")
    assert "sleeping" not in bar
    assert bar.rstrip().endswith("? keys")
    assert _look.width(bar) == 78


def test_typing_area_says_who_gets_the_message(cols) -> None:  # type: ignore[no-untyped-def]
    cols(80)
    host = TerminalHost(model_name="Claude Code")
    prompt = to_plain_text(host.build_prompt()).split("\n")
    assert prompt[0] == ""
    assert prompt[1].startswith("  ─ To Claude Code ─")
    assert prompt[2] == "  › "


def test_needs_you_takes_the_typing_area(cols) -> None:  # type: ignore[no-untyped-def]
    cols(80)
    host = TerminalHost(model_name="Claude Code")
    host.needs_you_getter = lambda: True
    assert "Your answer" in to_plain_text(host.build_prompt())
    assert to_plain_text(host.build_toolbar()).startswith("  ! needs you")


@pytest.mark.asyncio
async def test_shell_line_says_where_it_runs(cols) -> None:  # type: ignore[no-untyped-def]
    cols(80)
    host = TerminalHost(model_name="Claude Code")
    host._prompt.default_buffer.text = "!ls"
    assert "Shell on this computer" in to_plain_text(host.build_prompt())
    host._prompt.default_buffer.text = "!!hi"
    assert "To Claude Code" in to_plain_text(host.build_prompt())


def test_low_context_shows_only_when_little_is_left(cols) -> None:  # type: ignore[no-untyped-def]
    cols(80)
    host = TerminalHost(model_name="Claude Code")
    host.update_context_usage(50_000, 100_000)
    assert "context" not in to_plain_text(host.build_toolbar())
    host.update_context_usage(90_000, 100_000)
    assert "10% context left  /compact" in to_plain_text(host.build_toolbar())


def test_narrow_status_line_fits(cols) -> None:  # type: ignore[no-untyped-def]
    cols(24)
    host = TerminalHost(model_name="A very long agent name that cannot fit")
    host.update_context_usage(95_000, 100_000)
    assert _look.width(to_plain_text(host.build_toolbar())) <= 24
    for row in to_plain_text(host.build_prompt()).split("\n"):
        assert _look.width(row) <= 24


def test_ascii_marks_when_unicode_is_off(monkeypatch: pytest.MonkeyPatch, cols) -> None:  # type: ignore[no-untyped-def]
    cols(80)
    monkeypatch.setenv("ZOF_NEUTRAL_ASCII", "1")
    host = TerminalHost(model_name="Claude Code")
    assert to_plain_text(host.build_toolbar()).startswith("  o ready")
    assert to_plain_text(host.build_prompt()).split("\n")[1].startswith("  - To Claude Code -")


def test_you_name_line_and_text_from_column_three() -> None:
    fmt = RichBlockFormatter(theme="dark")
    fmt.clock = lambda: "10:38"
    out = _render(fmt.user_message("Find out why."))
    assert "  You  10:38\n  Find out why." in out


def test_typed_escape_sequences_print_as_marks() -> None:
    fmt = RichBlockFormatter(theme="dark")
    out = _render(fmt.user_message("hi\x1b[2J\x1b]0;title\x07"))
    assert "\x1b" not in out and "\x07" not in out


def test_agent_name_line_is_inert_text() -> None:
    fmt = RichBlockFormatter(theme="dark")
    fmt.agent_name = "[bold red]Agent\x1b[31m"
    fmt.clock = lambda: "10:39"
    line = _render(fmt.name_line(fmt.agent_name, fmt.clock()))
    assert "[bold red]Agent" in line
    assert "\x1b" not in line


def test_message_text_wraps_at_96_on_wide_terminals() -> None:
    fmt = RichBlockFormatter(theme="dark")
    out = _render(fmt.user_message("word " * 60), width=160)
    assert max(len(row.rstrip()) for row in out.split("\n")) <= 2 + 96


def test_palette_matches_the_shared_look() -> None:
    dark = RichBlockFormatter(theme="dark")
    light = RichBlockFormatter(theme="light")
    assert dark.accent == "#FF5CB4"
    assert light.accent == "#B0146B"
    assert dark.muted == "#99958A"
    assert light.muted == "#67645B"


def test_agent_name_has_its_colour_in_name_line_and_to_line(cols) -> None:  # type: ignore[no-untyped-def]
    cols(80)
    fmt = RichBlockFormatter(theme="dark")
    fmt.agent_name = "Claude Code"
    console = Console(width=80, color_system="truecolor", record=True, file=open("/dev/null", "w"))  # noqa: SIM115
    console.print(fmt._first_paragraph("Hello."))
    assert "38;2;157;238;247" in console.export_text(styles=True)
    host = TerminalHost(model_name="Claude Code", theme="light")
    assert ("class:agent-name", "Claude Code") in list(host.build_prompt())
    assert host._style.get_attrs_for_style_str("class:agent-name").color.lower() == "0871c1"


def test_you_stays_pink_and_people_neutral() -> None:
    fmt = RichBlockFormatter(theme="dark")
    assert fmt.accent in str(fmt.user_message("hi").renderables[1].spans[0].style)
    assert str(fmt.name_line("Sam").spans[0].style) == "bold"


def _press_question_mark(host: TerminalHost, text: str) -> list[str]:
    """Run the ``?`` binding the way prompt_toolkit would; return what got submitted."""
    from prompt_toolkit.key_binding.key_processor import KeyPress

    buf = host._prompt.default_buffer
    buf.text = text
    buf.cursor_position = len(text)
    submitted: list[str] = []
    buf.validate_and_handle = lambda: submitted.append(buf.text)  # type: ignore[method-assign]
    for binding in host._kb.get_bindings_for_keys(("?",)):
        if binding.filter():
            event = type(
                "E", (), {"current_buffer": buf, "app": None, "key_sequence": [KeyPress("?")]}
            )()
            binding.handler(event)  # type: ignore[arg-type]
            return submitted
    buf.insert_text("?")
    return submitted


@pytest.mark.asyncio
async def test_question_mark_opens_help_only_on_an_empty_line() -> None:
    host = TerminalHost(model_name="Claude Code")
    assert _press_question_mark(host, "") == ["/help"]
    assert _press_question_mark(host, "why") == []
    assert host._prompt.default_buffer.text == "why?"


@pytest.mark.asyncio
async def test_question_mark_never_answers_a_waiting_question(cols) -> None:  # type: ignore[no-untyped-def]
    cols(80)
    host = TerminalHost(model_name="Claude Code")
    host.needs_you_getter = lambda: True
    assert _press_question_mark(host, "") == []
    assert host._prompt.default_buffer.text == "?"
    assert "? keys" not in to_plain_text(host.build_toolbar())


def test_line_count_matches_the_drawn_prefix() -> None:
    from zof_neutral_ui_sdk.terminal._host import _prompt_input_visual_line_count

    # "  › " takes four columns, so 77 characters at 80 columns need two rows.
    assert _prompt_input_visual_line_count("x" * 76, columns=80, marker="›") == 1
    assert _prompt_input_visual_line_count("x" * 77, columns=80, marker="›") == 2
