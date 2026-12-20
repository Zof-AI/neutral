"""The runner learns from the server which sessions take typing only through the relay."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tests.server.integration.test_room_mode_locked import _ADDER, _session


@pytest.mark.parametrize(
    ("labels", "via_relay"),
    [
        ({}, False),
        ({"neutral.room": "a" * 32, "neutral.room_agent": "claude"}, True),
        ({"neutral.room.sub_agent": "a" * 32}, True),
    ],
    ids=["plain", "member", "sub_agent"],
)
async def test_the_labels_answer_says_whether_typing_goes_through_the_relay(
    auth_client: httpx.AsyncClient, db_uri: str, labels: dict[str, str], via_relay: bool
) -> None:
    session_id = await asyncio.to_thread(_session, db_uri, labels)
    response = await auth_client.get(
        f"/v1/sessions/{session_id}/labels", headers={"X-Forwarded-Email": _ADDER}
    )
    assert response.status_code == 200, response.text
    assert response.json()["typing_via_relay"] is via_relay
