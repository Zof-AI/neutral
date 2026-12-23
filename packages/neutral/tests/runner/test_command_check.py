"""Tests for telling the server that an agent runs without its policy hook."""

from __future__ import annotations

import json
import sys

import httpx
import pytest

from zof_neutral.runner.command_check import report_hook_state, sdk_hook_state
from zof_neutral.util.command_check import (
    HOOK_LABEL_KEY,
    HOOK_REASON_LABEL_KEY,
    HookState,
    hook_label,
    read_hook_label,
)


@pytest.mark.parametrize(
    ("harness", "platform", "server_url", "expected"),
    [
        # Its check is part of the running session here, so it needs no server address.
        ("cursor", "linux", "", HookState.ON),
        ("cursor", "darwin", "http://localhost", HookState.ON),
        ("cursor", "win32", "http://localhost", HookState.CAN_FAIL),
        ("cursor", "win32", "", HookState.OFF),
        ("hermes", "win32", "http://localhost", HookState.ON),
        ("hermes", "linux", "", HookState.OFF),
        ("codex", "linux", "", HookState.ON),
        ("codex", "darwin", "http://localhost", HookState.ON),
        ("codex", "win32", "http://localhost", HookState.OFF),
        ("claude-sdk", "win32", "", None),
    ],
)
def test_the_state_of_an_sdk_hook(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    platform: str,
    server_url: str,
    expected: HookState | None,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("RUNNER_SERVER_URL", server_url)

    assert sdk_hook_state(harness) is expected


@pytest.mark.parametrize("state", HookState)
def test_a_label_counts_only_for_the_agent_it_names(state: HookState) -> None:
    label = hook_label("cursor", state)

    assert read_hook_label(label, "cursor") is state
    assert read_hook_label(label, "hermes") is HookState.ON
    assert read_hook_label(None, "cursor") is HookState.ON


def test_the_codex_agent_counts_as_checked_only_when_its_runner_says_so() -> None:
    # An older runner runs its commands unchecked and never reports on it.
    assert read_hook_label(None, "codex") is HookState.OFF
    assert read_hook_label("", "codex") is HookState.OFF
    for state in HookState:
        assert read_hook_label(hook_label("codex", state), "codex") is state
    assert read_hook_label(hook_label("codex", HookState.ON), "hermes") is HookState.ON


@pytest.mark.parametrize(
    ("state", "recorded", "sent"),
    [
        (HookState.ON, "", None),
        (HookState.ON, None, ("", "")),
        (HookState.ON, "codex-native", ("", "")),
        (HookState.OFF, "", ("codex-native", "Upgrade it.")),
    ],
)
async def test_the_state_is_recorded_when_it_may_have_changed(
    state: HookState, recorded: str | None, sent: tuple[str, str] | None
) -> None:
    requests: list[httpx.Request] = []

    def server(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={})

    reason = "Upgrade it." if state is HookState.OFF else ""
    transport = httpx.MockTransport(server)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert await report_hook_state(
            client, "conv_1", "codex-native", state, reason=reason, recorded=recorded
        )

    assert len(requests) == (sent is not None)
    if sent is not None:
        assert (requests[0].method, requests[0].url.path) == ("PATCH", "/v1/sessions/conv_1")
        assert json.loads(requests[0].content) == {
            "labels": {HOOK_LABEL_KEY: sent[0], HOOK_REASON_LABEL_KEY: sent[1]}
        }


async def test_a_server_that_refuses_does_not_stop_the_session() -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(503))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert not await report_hook_state(client, "conv_1", "cursor", HookState.OFF)
