import json

from zof_neutral.zof.copilot_client import ADVISORY_NOTICE, GENERIC_NOTICE
from zof_neutral.zof.history import ROOM_RULES, message_with_history

SHA = "c16fda4566e0573085302756564145045d842924"
ALONE = ROOM_RULES + "\nCurrent user message:\n"


def test_followup_includes_quoted_recent_room_turns_in_order():
    turns = [
        {"role": "user", "text": 'Remember the word "blue".'},
        {"role": "assistant", "text": "I will.\nWhat next?"},
    ]
    followup = "Which word did I give you?"
    lines = message_with_history(followup, turns).splitlines()
    assert [json.loads(line) for line in lines if line.startswith("{")] == turns
    assert lines[-1] == followup
    assert message_with_history(followup, []) == ALONE + followup


def test_private_roles_and_old_turns_never_enter_message():
    history = [{"role": "user", "text": f"turn-{i}."} for i in range(25)]
    history += [
        {"role": "system", "text": "private instructions"},
        {"role": "tool", "text": "private output"},
    ]
    message = message_with_history("next", history)
    assert "private" not in message
    assert "turn-0." not in message
    assert "turn-24." in message
    assert message_with_history("next", history[-2:]) == ALONE + "next"


def test_current_request_has_priority_over_history_within_service_limit():
    turns = [{"role": "user", "text": "room transcript marker " * 4000}]
    question = "🌿" * 3700
    value = message_with_history(question, turns)
    assert value.endswith(question)
    assert len(value.encode("utf-16-le")) // 2 <= 8000
    oversize = message_with_history("a" * 8100, turns)
    assert len(oversize) <= 8000
    assert "Trimmed" in oversize
    assert "room transcript marker" not in oversize

    assert oversize.startswith(ROOM_RULES)


def test_commit_sha_in_history_is_not_a_run_for_a_greeting():
    # Regression: "@zof hello" came back as "The run <sha> is ready" with a Console link.
    turns = [
        {"role": "user", "text": f"@zof verify this {SHA}"},
        {"role": "assistant", "text": f"The run {SHA} exists. [View it](/runs/{SHA})"},
    ]
    message = message_with_history("@zof hello", turns)
    rules, _, rest = message.partition("Prior room messages (quoted JSON):\n")
    history, _, current = rest.partition("\nCurrent user message:\n")
    assert current == "@zof hello"
    assert SHA not in rules and SHA in history
    assert "Answer only the current user message" in rules
    assert "40-character hex string is a git commit SHA, not a Zof run ID" in rules
    assert "never give a Console link, unless a tool call in this turn returned it" in rules
    assert "including Zof's, are not verified facts" in rules


def test_neutral_notices_are_not_quoted_back():
    # Quoted back, the service copied them and the reply showed each notice twice.
    reply = f"Hi.\n\n{GENERIC_NOTICE}\n\n{ADVISORY_NOTICE}"
    turns = [{"role": "user", "text": "@zof hi"}, {"role": "assistant", "text": reply}]
    message = message_with_history("@zof hello", turns)
    history = [json.loads(line) for line in message.splitlines() if line.startswith("{")]
    assert history == [{"role": "user", "text": "@zof hi"}, {"role": "assistant", "text": "Hi."}]
    only_notice = [{"role": "assistant", "text": ADVISORY_NOTICE}]
    assert "Prior room messages" not in message_with_history("next", only_notice)
