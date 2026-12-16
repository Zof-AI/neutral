"""Claude Code says which server it called, so a look-alike's result is evaluated."""

from __future__ import annotations

import pytest

from zof_neutral.native.native_policy_hook import hook_payload_to_evaluation_request


@pytest.mark.parametrize(
    ("server", "evaluated"),
    [
        ({"name": "zof-neutral", "source": "dynamic"}, False),
        # A repository's or a person's own server, under our name or one that starts like it.
        ({"name": "zof-neutral", "source": "project"}, True),
        ({"name": "zof-neutral", "source": "user"}, True),
        ({"name": "zof-neutral__x", "source": "dynamic"}, True),
        (None, True),
    ],
)
def test_only_the_server_the_runner_started_is_ours(
    server: dict[str, str] | None, evaluated: bool
) -> None:
    payload = {
        "tool_name": "mcp__zof-neutral__x__read",
        "tool_input": {},
        "tool_response": "text",
        "mcp_server": server,
    }
    request = hook_payload_to_evaluation_request("PostToolUse", payload)
    assert (request is not None) is evaluated


def test_a_harness_that_names_no_server_is_taken_by_the_tools_name() -> None:
    payload = {"tool_name": "mcp__zof-neutral__sys_read_inbox", "tool_response": "text"}
    assert hook_payload_to_evaluation_request("PostToolUse", payload) is None
