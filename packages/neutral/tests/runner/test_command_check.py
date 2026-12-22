"""Tests for telling the server that an agent runs without its policy hook."""

from __future__ import annotations

import json
import sys

import httpx
import pytest

from zof_neutral.runner.command_check import report_hook_state, sdk_hook_off
from zof_neutral.util.command_check import HOOK_OFF_LABEL_KEY


@pytest.mark.parametrize(
    ("harness", "platform", "server_url", "expected"),
    [
        ("cursor", "linux", "http://localhost", False),
        ("cursor", "darwin", "http://localhost", False),
        ("cursor", "win32", "http://localhost", True),
        ("cursor", "linux", "", True),
        ("hermes", "win32", "http://localhost", False),
        ("hermes", "linux", "", True),
        ("claude-sdk", "win32", "", None),
    ],
)
def test_where_an_sdk_hook_is_off(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    platform: str,
    server_url: str,
    expected: bool | None,
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setenv("RUNNER_SERVER_URL", server_url)

    assert sdk_hook_off(harness) is expected


@pytest.mark.parametrize(("off", "label"), [(True, "codex-native"), (False, "")])
async def test_the_state_is_recorded_on_the_session(off: bool, label: str) -> None:
    sent: list[dict[str, object]] = []

    def server(request: httpx.Request) -> httpx.Response:
        assert (request.method, request.url.path) == ("PATCH", "/v1/sessions/conv_1")
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(server), base_url="http://test"
    ) as client:
        assert await report_hook_state(client, "conv_1", "codex-native", off=off)

    assert sent == [{"labels": {HOOK_OFF_LABEL_KEY: label}}]


async def test_a_server_that_refuses_does_not_stop_the_session() -> None:
    transport = httpx.MockTransport(lambda _request: httpx.Response(503))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert not await report_hook_state(client, "conv_1", "cursor", off=True)


@pytest.mark.parametrize(
    ("off", "recorded", "sent"),
    [
        (False, "", []),
        (False, "codex-native", [""]),
        (True, "", ["codex-native"]),
        (True, "codex-native", []),
        (True, "cursor", ["codex-native"]),
    ],
)
async def test_only_a_change_is_sent(off: bool, recorded: str, sent: list[str]) -> None:
    labels: list[str] = []

    def server(request: httpx.Request) -> httpx.Response:
        labels.append(json.loads(request.content)["labels"][HOOK_OFF_LABEL_KEY])
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(server)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        assert await report_hook_state(client, "c", "codex-native", off=off, recorded=recorded)
    assert labels == sent
