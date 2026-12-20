"""A room agent's Codex card offers only what the room allows: this one request."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from tests.server.integration.test_room_mode_locked import _ADDER, _session
from zof_neutral.server.neutral_room_mode import without_standing_offers

_COMMAND = {
    "id": 7,
    "method": "item/commandExecution/requestApproval",
    "params": {
        "threadId": "t1",
        "turnId": "u1",
        "itemId": "i1",
        "command": "git status",
        "availableDecisions": [
            "accept",
            {"acceptWithExecpolicyAmendment": {"execpolicy_amendment": ["git", "status"]}},
            "decline",
        ],
    },
}


async def _shown(
    auth_client: httpx.AsyncClient, db_uri: str, labels: dict[str, str], monkeypatch: Any
) -> dict[str, Any]:
    from zof_neutral.server.routes.sessions import routes_hooks

    shown: list[dict[str, Any]] = []

    async def publish(request: Any, **kwargs: Any) -> None:
        del request
        shown.append(kwargs["params"].model_dump(by_alias=True))

    monkeypatch.setattr(routes_hooks, "_publish_and_wait_for_harness_elicitation", publish)
    session_id = await asyncio.to_thread(_session, db_uri, labels)
    response = await auth_client.post(
        f"/v1/sessions/{session_id}/hooks/codex-elicitation-request",
        headers={"X-Forwarded-Email": _ADDER},
        json=_COMMAND,
    )
    assert response.status_code == 200, response.text
    (params,) = shown
    return params


async def test_a_room_agents_codex_card_offers_no_remembered_commands(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    labels = {"neutral.room": "a" * 32, "neutral.room_agent": "codex"}
    params = await _shown(auth_client, db_uri, labels, monkeypatch)
    assert "execpolicy_amendment" not in params
    assert params["command"] == "git status"


async def test_a_codex_card_outside_a_room_still_offers_remembered_commands(
    auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    params = await _shown(auth_client, db_uri, {}, monkeypatch)
    assert params["execpolicy_amendment"] == ["git", "status"]


def test_a_room_card_keeps_only_this_requests_choices() -> None:
    params = {
        "message": "Codex wants to run ls",
        "execpolicy_amendment": ["ls"],
        "allow_auto_mode": True,
        "allow_all_edits": True,
        "remember_scope": {"tool": "Bash"},
        "always_allow_pattern": "ls *",
        "_meta": {"codex_approval_kind": "mcp_tool_call", "persist": ["session", "always"]},
    }
    assert without_standing_offers(params) == {
        "message": "Codex wants to run ls",
        "_meta": {"codex_approval_kind": "mcp_tool_call"},
    }
