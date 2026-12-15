"""An answer approves exactly the request that was shown, and nothing else."""

from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runtime import pending_elicitations
from zof_neutral.server.shown_requests import (
    DIGEST_KEY,
    SHORTENED_KEY,
    WHOLE_FORM_KEY,
    may_open,
    require_shown_request,
    seal_request,
)

pytestmark = pytest.mark.names_its_request

_JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=40),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=8), inner, max_size=3)
    ),
    max_leaves=8,
)
# Text around the cut, so requests that differ only past what a card shows are common.
_PREVIEW = st.builds(
    lambda size, tail: "x" * size + tail, st.sampled_from([0, 1020, 1024, 5000]), st.text()
)
_FIELD_VALUES: dict[str, st.SearchStrategy[Any]] = {
    "tool": st.text(max_size=8),
    "connector": st.text(max_size=8),
    "arguments": _JSON,
    "agent_id": st.none() | st.text(max_size=4),
    "asked_by": st.none() | st.text(max_size=4),
    "source": st.sampled_from(["policy", "runner", "hook:codex"]),
    "content_preview": _PREVIEW,
    "choices": st.lists(st.text(max_size=6), max_size=3),
    "cwd": st.none() | st.text(max_size=6),
    "questions": st.none() | _JSON,
}
_FIELDS = sorted(_FIELD_VALUES)
_REQUEST = st.fixed_dictionaries(_FIELD_VALUES)


def _publish(request: dict[str, Any], session_id: str = "conv_a") -> dict[str, Any]:
    sealed = seal_request(
        session_id,
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_x",
            "params": {
                "message": "Allow?",
                "content_preview": request["content_preview"],
                "choices": request["choices"],
                "cwd": request["cwd"],
                "ask_user_question": request["questions"],
            },
        },
        source=request["source"],
        agent_id=request["agent_id"],
        asked_by=request["asked_by"],
        effect=[request["connector"], request["tool"], request["arguments"]],
    )
    pending_elicitations.record_publish(session_id, sealed)
    return sealed


def _every_digest(session_id: str = "conv_a") -> list[str]:
    """Everything a client could have learned about the request now shown."""
    full = pending_elicitations.full_request_for(session_id, "elicit_x")
    found = pending_elicitations.lookup("elicit_x", conversation_id=session_id)
    assert full is not None and found is not None
    return [full.digest, found[1]["params"][DIGEST_KEY]]


def _refusal(answer: dict[str, Any], session_id: str = "conv_a") -> ErrorCode | None:
    try:
        require_shown_request(session_id, "elicit_x", {"action": "accept", **answer})
    except ZofNeutralError as error:
        return error.code
    return None


@given(first=_REQUEST, second=_REQUEST, changed=st.none() | st.sampled_from(_FIELDS))
def test_an_answer_never_approves_a_request_that_differs(
    first: dict[str, Any], second: dict[str, Any], changed: str | None
) -> None:
    if changed is not None:
        second = {**first, changed: second[changed]}
    pending_elicitations.reset_for_tests()
    _publish(first)
    learned = _every_digest()
    assert _refusal({DIGEST_KEY: learned[0]}) is None

    _publish(second)

    # Compared as JSON, so 1, 1.0 and True count as different requests.
    same = json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert (_refusal({DIGEST_KEY: learned[0]}) is None) == same
    if not same:
        assert _refusal({DIGEST_KEY: learned[1]}) is ErrorCode.CONFLICT


@given(request=_REQUEST)
def test_an_answer_in_one_session_never_approves_another_sessions_request(
    request: dict[str, Any],
) -> None:
    pending_elicitations.reset_for_tests()
    _publish(request, "conv_a")
    learned = _every_digest("conv_a")
    _publish(request, "conv_b")
    for digest in learned:
        assert _refusal({DIGEST_KEY: digest}, "conv_b") is ErrorCode.CONFLICT


_PLAIN: dict[str, Any] = {
    "tool": "write",
    "connector": "jira",
    "arguments": {},
    "agent_id": "ag",
    "asked_by": None,
    "source": "policy",
    "content_preview": "short",
    "choices": [],
    "cwd": "/work",
    "questions": None,
}


@pytest.mark.parametrize("answer", [{}, {DIGEST_KEY: None}, {DIGEST_KEY: ""}, {DIGEST_KEY: 7}])
def test_an_answer_that_names_no_request_is_refused(answer: dict[str, Any]) -> None:
    _publish(_PLAIN)
    assert _refusal(answer) is ErrorCode.CONFLICT
    assert _refusal({**answer, "action": "decline"}) is ErrorCode.CONFLICT


def test_a_request_cut_short_is_approved_only_after_opening_the_whole_text() -> None:
    sealed = _publish({**_PLAIN, "content_preview": "a" * 1024 + "DELETE"})
    params = sealed["params"]
    assert params[SHORTENED_KEY] is True
    assert params["content_preview"].endswith("6 more characters not shown")

    assert _refusal({DIGEST_KEY: params[DIGEST_KEY]}) is ErrorCode.CONFLICT
    assert _refusal({DIGEST_KEY: params[DIGEST_KEY], "action": "decline"}) is None

    full = pending_elicitations.full_request_for("conv_a", "elicit_x")
    assert full is not None and "DELETE" in full.text and "/work" in full.text
    assert _refusal({DIGEST_KEY: full.digest}) is None


def test_only_a_client_that_draws_the_whole_plan_may_approve_it_from_the_card() -> None:
    sealed = seal_request(
        "conv_a",
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_x",
            "params": {"content_preview": "p" * 2000, "exit_plan_mode": {"plan": "p" * 2000}},
        },
        source="hook:claude",
        agent_id=None,
    )
    pending_elicitations.record_publish("conv_a", sealed)
    params = sealed["params"]
    # Text clients see only the cut preview, so what they send back by default can't approve.
    assert params[SHORTENED_KEY] is True
    assert _refusal({DIGEST_KEY: params[DIGEST_KEY]}) is ErrorCode.CONFLICT
    assert _refusal({DIGEST_KEY: params[WHOLE_FORM_KEY]}) is None


def test_a_command_no_form_shows_is_approved_only_from_its_whole_text() -> None:
    sealed = seal_request(
        "conv_a",
        {
            "elicitation_id": "elicit_x",
            "params": {"content_preview": "p" * 2000, "command": "x", "phase": "agy_permission"},
        },
        source="hook:antigravity",
        agent_id=None,
    )
    assert sealed["params"][SHORTENED_KEY] is True
    assert WHOLE_FORM_KEY not in sealed["params"]


def test_the_full_text_is_dropped_once_answered_and_nothing_can_answer_after() -> None:
    _publish(_PLAIN)
    digest = _every_digest()[0]
    pending_elicitations.resolve("conv_a", "elicit_x")
    assert pending_elicitations.full_request_for("conv_a", "elicit_x") is None
    assert _refusal({DIGEST_KEY: digest}) is ErrorCode.NOT_FOUND


def test_a_prompt_cannot_vouch_for_itself() -> None:
    sealed = seal_request(
        "conv_a",
        {"elicitation_id": "elicit_x", "params": {DIGEST_KEY: "mine", "target_session_id": "b"}},
        source="runner",
        agent_id=None,
    )
    assert sealed["params"][DIGEST_KEY] != "mine"
    assert "target_session_id" not in sealed["params"]


def test_only_what_opened_a_prompt_may_replace_it() -> None:
    _publish(_PLAIN)
    assert may_open("conv_a", "elicit_x", "policy")
    assert not may_open("conv_a", "elicit_x", "hook:pi")
    assert may_open("conv_b", "elicit_x", "hook:pi")


def test_a_request_too_large_to_keep_can_only_be_turned_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pending_elicitations, "_MAX_FULL_REQUEST_CHARS", 100)
    params = _publish({**_PLAIN, "content_preview": "a" * 2000})["params"]
    assert pending_elicitations.full_request_for("conv_a", "elicit_x") is None
    assert _refusal({DIGEST_KEY: params[DIGEST_KEY]}) is ErrorCode.CONFLICT
    assert _refusal({DIGEST_KEY: params[DIGEST_KEY], "action": "decline"}) is None
