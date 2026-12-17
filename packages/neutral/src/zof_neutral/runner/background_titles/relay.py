"""Session titles through the model relay: one small Responses call, no harness process."""

from __future__ import annotations

import json
import logging
from typing import Final

import httpx

from zof_neutral.model_relay.redact import RedactingFilter
from zof_neutral.runner.background_titles.service import (
    BACKGROUND_TITLE_INFERENCE_TIMEOUT_SECONDS,
    BackgroundTitleContext,
    build_background_title_instructions,
)

_logger = logging.getLogger(__name__)
_logger.addFilter(RedactingFilter())

# Reasoning models spend output tokens before the title, so the cap leaves them room.
RELAY_TITLE_MAX_OUTPUT_TOKENS: Final = 1024
_MAX_ANSWER_BYTES: Final = 256 * 1024


def _output_text(payload: object) -> str | None:
    """The text of a non-streamed Responses answer's message items."""
    if not isinstance(payload, dict):
        return None
    output = payload.get("output")
    if not isinstance(output, list):
        return None
    parts = [
        part["text"]
        for item in output
        if isinstance(item, dict) and item.get("type") == "message"
        for part in item.get("content") or ()
        if isinstance(part, dict)
        and part.get("type") == "output_text"
        and isinstance(part.get("text"), str)
    ]
    return "".join(parts).strip() or None


def _error_code(response: httpx.Response) -> str:
    """The refusal code the relay or forwarder sent, never the body's message."""
    try:
        code = json.loads(response.content[:_MAX_ANSWER_BYTES])["error"]["code"]
    except (ValueError, KeyError, TypeError):
        return f"http_{response.status_code}"
    return (
        code if isinstance(code, str) and code.isidentifier() else f"http_{response.status_code}"
    )


async def generate_relay_background_title(context: BackgroundTitleContext) -> str | None:
    """Title through a registration of its own, revoked afterwards; any failure means no title."""
    from zof_neutral.runner.model_relay_session import ModelRelayLaunchRefused, relay_title_launch

    if not context.session_id:
        _logger.info("background title skipped: no session id for the model relay")
        return None
    instructions = build_background_title_instructions(context.additional_instructions)
    try:
        async with relay_title_launch(context.session_id, context.harness) as launch:
            body = {
                "model": launch.models[0],
                "instructions": instructions,
                "input": f"<user_message>\n{context.prompt}\n</user_message>",
                "max_output_tokens": RELAY_TITLE_MAX_OUTPUT_TOKENS,
                "store": False,
                "stream": False,
            }
            async with httpx.AsyncClient(
                timeout=BACKGROUND_TITLE_INFERENCE_TIMEOUT_SECONDS, trust_env=False
            ) as client:
                response = await client.post(
                    f"{launch.base_url}/responses",
                    json=body,
                    headers={"Authorization": f"Bearer {launch.token}"},
                )
    except ModelRelayLaunchRefused as refused:
        _logger.info("background title skipped: %s", refused.relay_code.value)
        return None
    except httpx.HTTPError as error:
        _logger.info("background title call failed: %s", type(error).__name__)
        return None
    if response.status_code != 200:
        _logger.info("background title refused by the model relay: %s", _error_code(response))
        return None
    try:
        payload = json.loads(response.content[:_MAX_ANSWER_BYTES])
    except ValueError:
        return None
    return _output_text(payload)
