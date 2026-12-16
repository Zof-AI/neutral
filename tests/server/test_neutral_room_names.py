"""Holding back a message that opens with a name nobody in the room has."""

import pytest

from zof_neutral.server.neutral_room_names import (
    UnknownName,
    refuse_unknown_name,
    unknown_opening_name,
)
from zof_neutral.server.neutral_rooms import RoomAgent

CODEX = RoomAgent("codex", "codex-native", "leila", "room", default=True)
OPENCODE = RoomAgent("opencode", "opencode-native", "theo", "s2")
FINISHER = RoomAgent("menu-finisher", "claude-native", "theo", "s3", label="Menu finisher")
PI = RoomAgent("pi", "pi-native", "theo", "s4")
AGENTS = [CODEX, OPENCODE, FINISHER, PI]
PEOPLE = ["Leila Arden", "theo@example.test", "Dr. Lee", "Vale, Noor"]


@pytest.mark.parametrize(
    ("text", "name", "closest"),
    [
        ("@Open fix the menu", "Open", "OpenCode"),
        ("  @open, fix the menu", "open", "OpenCode"),
        ("@Codx: review", "Codx", "Codex"),
        ("@Menue go", "Menue", "Claude Code · Menu finisher"),
        ("@Leyla can you look?", "Leyla", "Leila Arden"),
        ("@nobody", "nobody", None),
        ("@Open.", "Open", "OpenCode"),
        ("@Open\nfix the menu", "Open", "OpenCode"),
        # A named agent never answers to its kind's own tag, so this reaches nobody.
        ("@Claude fix the menu", "Claude", "Claude Code · Menu finisher"),
        # Written without a space, as Chinese and Japanese are.
        ("@Codex修复菜单", "Codex修复菜单", "Codex"),
        ("@Codex-fix the menu", "Codex-fix", "Codex"),
        # "Pi" isn't close just because the word starts with it.
        ("@Pipeline is red", "Pipeline", None),
    ],
)
def test_an_opening_name_nobody_has_is_held(text, name, closest):
    assert unknown_opening_name(text, AGENTS, PEOPLE) == UnknownName(name, closest)


@pytest.mark.parametrize(
    "text",
    [
        "@Codex go",
        "@Menu finisher, go",
        "@Zof, check this",
        # A known agent that isn't here already gets its own answer.
        "@Goose go",
        "@Leila can you look?",
        "@Leila Arden look",
        "@theo look",
        # Picked from the menu, so the name is there in full, punctuation and all.
        "@Dr. Lee look",
        "@Vale, Noor look",
        "fix the menu",
        "mail leila@example.test about it",
        "ask @Open about it",
        "leila@example.test wrote this",
        "@app.route('/menu') returns 500",
        "@types/node is missing",
        "why is @media ignored?",
        "@property\ndef total(self): ...",
        "@Override\n  public void run() {}",
        "@a\n@b\ndef f(): ...",
        "@",
        "@ home",
        "",
    ],
)
def test_everything_else_goes_through(text):
    assert unknown_opening_name(text, AGENTS, PEOPLE) is None


def test_a_kind_that_is_not_here_is_held_where_nobody_answers_for_it():
    text = "@Goose fix the menu"
    assert unknown_opening_name(text, AGENTS, PEOPLE) is None
    held = unknown_opening_name(text, AGENTS, PEOPLE, absent_answered=False)
    assert held == UnknownName("Goose", None)


def test_the_refusal_names_both_ways_to_send_it():
    refused = refuse_unknown_name(UnknownName("Open", "OpenCode"), CODEX)
    assert refused.code == "unknown_room_name"
    assert refused.message == (
        "No one here is called @Open. Did you mean @OpenCode? To send it as typed, start it "
        'with an agent\'s name, like "@Codex @Open …".'
    )
    # And that way really goes through.
    assert unknown_opening_name("@Codex @Open fix the menu", AGENTS, PEOPLE) is None
    bare = refuse_unknown_name(UnknownName("nobody", None), CODEX).message
    assert "Did you mean" not in bare
