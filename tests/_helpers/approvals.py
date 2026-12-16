"""Answer an approval the way a client does: for exactly the request it was shown."""

from __future__ import annotations

from typing import Any


def shown_answer(
    http: Any,
    session_id: str,
    elicitation_id: str,
    action: str,
    *,
    base_url: str = "",
    **extra: Any,
) -> dict[str, Any]:
    """Read the waiting request in full and return the body that answers it.

    ``http`` is an ``httpx`` client, or the module itself together with ``base_url``.
    """
    card = http.get(
        f"{base_url}/v1/sessions/{session_id}/elicitations/{elicitation_id}",
        params={"full": "true"},
    ).json()
    return {"action": action, **extra, "request_digest": card.get("request_digest")}
