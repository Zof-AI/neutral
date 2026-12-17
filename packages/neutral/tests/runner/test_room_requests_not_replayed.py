"""A runner replaying history never hands an agent a room request it can't tell was approved."""

import httpx

from zof_neutral.harnesses.claude_native import main as claude_native
from zof_neutral.runner.native.orchestration import (
    _cursor_fork_history_preamble,
    _render_opencode_transcript_text,
)
from zof_neutral.zof import ROOM_AGENT_RESPONSE_PREFIX, ROOM_REQUEST_RESPONSE_PREFIX
from zof_neutral.zof.room_requests import DECISION_EVENT, REQUEST_EVENT, is_room_request

ASKED = "@Codex, delete the old retries."


def _message(text, response, role="user"):
    kind = "input_text" if role == "user" else "output_text"
    return {
        "type": "message",
        "id": response[-6:],
        "role": role,
        "response_id": response,
        "content": [{"type": kind, "text": text}],
    }


ITEMS = [
    _message("@Codex, hello", ROOM_AGENT_RESPONSE_PREFIX + "a" * 32),
    _message(ASKED, ROOM_REQUEST_RESPONSE_PREFIX + "b" * 32),
    {"type": "resource_event", "id": "card", "event_type": REQUEST_EVENT, "resource": {}},
    _message("Anything else?", "resp_last", role="assistant"),
]


def test_opencode_cold_resume_leaves_out_requests():
    text = _render_opencode_transcript_text(list(ITEMS))
    assert ASKED not in text
    assert "@Codex, hello" in text and "Anything else?" in text


def test_cursor_and_devin_preamble_leaves_out_requests():
    text = _cursor_fork_history_preamble(list(ITEMS))
    assert ASKED not in text
    assert "@Codex, hello" in text and "Anything else?" in text


async def test_claude_transcript_rebuild_leaves_out_requests():
    def handler(request):
        return httpx.Response(200, json={"data": ITEMS, "has_more": False, "last_id": "x"})

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport, base_url="https://example.com") as client:
        items = await claude_native._fetch_all_session_items_for_claude_resume(client, "conv")
    assert [item["id"] for item in items] == [ITEMS[0]["id"], ITEMS[3]["id"]]


def test_what_counts_as_a_room_request():
    assert is_room_request({"response_id": ROOM_REQUEST_RESPONSE_PREFIX + "c" * 32})
    assert is_room_request({"type": "resource_event", "event_type": DECISION_EVENT})
    assert not is_room_request({"response_id": ROOM_AGENT_RESPONSE_PREFIX + "c" * 32})
    assert not is_room_request({"type": "message"})
    assert not is_room_request("not an item")
