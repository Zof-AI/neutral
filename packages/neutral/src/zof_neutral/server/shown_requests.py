"""Tie an approval to exactly the request the person was shown."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, Final

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.runtime import pending_elicitations

SHOWN_REQUEST_MAX_CHARS: Final = 1024
DIGEST_KEY: Final = "request_digest"
SHORTENED_KEY: Final = "request_shortened"
# Approves a shortened request, for a client that draws all of it in a form of its own.
WHOLE_FORM_KEY: Final = "whole_form_digest"
# Set by the server alone, so a prompt that arrives with one can't vouch for itself.
_SERVER_KEYS = frozenset({DIGEST_KEY, SHORTENED_KEY, WHOLE_FORM_KEY, "target_session_id"})

REQUEST_CHANGED = "This request changed. Reload to see the current request."
REQUEST_NOT_NAMED = "This page is out of date. Reload to see the current request."
REQUEST_CUT_SHORT = "Open the full request before approving it."
REQUEST_GONE = "This request was already answered or is no longer waiting."


# Controls, text-direction marks and invisible characters, which can hide or reorder what a
# card shows. Emoji joiners stay, since they are common in ordinary text.
_HIDING_CHARACTERS = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\xad\u034f\u061c\u115f\u1160\u180b-\u180f\u200b\u200e\u200f"
    "\u2028-\u202e\u2060-\u206f\u2800\u3164\ufeff\uffa0\ufff9-\ufffb\U000e0000-\U000e0fff]"
)


def show_hidden_characters(text: str) -> str:
    """Write characters that would hide text as ``\\uXXXX``, which also keeps JSON valid."""

    def escaped(match: re.Match[str]) -> str:
        units = match[0].encode("utf-16-be")
        return "".join(f"\\u{units[i]:02x}{units[i + 1]:02x}" for i in range(0, len(units), 2))

    return _HIDING_CHARACTERS.sub(escaped, text)


def request_digest(request: Mapping[str, Any]) -> str:
    """Digest everything that decides what a request does; any difference changes it."""
    # ASCII escapes keep unpaired surrogates distinct, and a non-JSON value must fail.
    canonical = json.dumps(request, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _shortened_digest(digest: str) -> str:
    """Name a request whose card is cut short: enough to turn it down, not to approve it."""
    return hashlib.sha256(f"shortened:{digest}".encode("ascii")).hexdigest()


def shown_arguments(text: str, limit: int = SHOWN_REQUEST_MAX_CHARS) -> str:
    """Shorten what an approval card shows, saying how much it leaves out."""
    hidden = len(text) - limit
    return text if hidden <= 0 else f"{text[:limit]} … {hidden} more characters not shown"


def _has_whole_form(params: Mapping[str, Any]) -> bool:
    """Whether the web card can draw the request in a form that shows what a cut preview hides."""
    edit = params.get("file_edit")
    change = edit.get("tool_input") if isinstance(edit, Mapping) else None
    plan = params.get("exit_plan_mode")
    questions = params.get("ask_user_question")
    return (
        (params.get("phase") == "codex_command_approval" and bool(params.get("command")))
        or (isinstance(questions, Mapping) and bool(questions.get("questions")))
        or (isinstance(plan, Mapping) and isinstance(plan.get("plan"), str))
        or (isinstance(change, Mapping) and _shows_as_diff(change))
    )


def _shows_as_diff(change: Mapping[str, Any]) -> bool:
    old, new = change.get("old_string"), change.get("new_string")
    replaces = isinstance(old, str) and isinstance(new, str) and old != new
    return replaces or isinstance(change.get("content"), str) or bool(change.get("edits"))


def plan_asks_for_more(plan: object) -> bool:
    """Whether a plan asks for something its card doesn't show, such as allowed prompts."""
    return isinstance(plan, Mapping) and any(
        value and key not in ("plan", "planFilePath") for key, value in plan.items()
    )


def _full_request_text(params: Mapping[str, Any]) -> str:
    lines = [str(params.get("content_preview") or "")]
    for key, label in (
        ("action_description", "Description"),
        ("cwd", "Working folder"),
        ("permission_mode", "Permission mode"),
        ("reason", "Reason"),
        ("grant_root", "Write access under"),
    ):
        if value := params.get(key):
            lines.append(f"{label}: {value}")
    if questions := params.get("ask_user_question"):
        lines.append(json.dumps(questions, indent=2, ensure_ascii=False))
    text = show_hidden_characters("\n\n".join(line for line in lines if line))
    # An unpaired surrogate can't be sent as UTF-8.
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def seal_request(
    session_id: str,
    event: Mapping[str, Any],
    *,
    source: str,
    agent_id: str | None,
    asked_by: str | None = None,
    effect: Any = None,
    card_hides_details: bool = False,
) -> dict[str, Any]:
    """Return the prompt as it must be published, naming exactly what an answer approves.

    Every prompt passes through here. Pass the whole preview: a long one is cut here, and a
    client then can't approve it until the person opens the full text or sees all of it drawn.

    :param source: What opened the prompt; nothing else may replace it while it is open.
    :param effect: What the server will act on, when the card's own fields don't say it all.
    """
    raw = event.get("params")
    given = raw if isinstance(raw, Mapping) else {}
    params = {key: value for key, value in given.items() if key not in _SERVER_KEYS}
    digest = request_digest(
        {
            "session_id": session_id,
            "elicitation_id": event.get("elicitation_id"),
            "agent_id": agent_id,
            "asked_by": asked_by,
            "source": source,
            "effect": effect,
            # Delivery attempts change while the request stays the same.
            "shown": {key: value for key, value in params.items() if key != "native_delivery"},
        }
    )
    for key in ("message", "content_preview"):
        if isinstance(params.get(key), str):
            params[key] = show_hidden_characters(params[key])
    preview = params.get("content_preview")
    cut = isinstance(preview, str) and len(preview) > SHOWN_REQUEST_MAX_CHARS
    full_text = _full_request_text(params)
    if cut:
        params["content_preview"] = shown_arguments(str(preview))
    hides_details = card_hides_details or plan_asks_for_more(params.get("exit_plan_mode"))
    shortened = hides_details or cut
    params[DIGEST_KEY] = _shortened_digest(digest) if shortened else digest
    if shortened:
        params[SHORTENED_KEY] = True
        if not hides_details and _has_whole_form(params):
            params[WHOLE_FORM_KEY] = digest
    elicitation_id = event.get("elicitation_id")
    if isinstance(elicitation_id, str):
        pending_elicitations.remember_full_request(
            session_id, elicitation_id, digest=digest, text=full_text, shown=params[DIGEST_KEY]
        )
    return {**event, "params": params, "source": source}


def shown_digest(event: Mapping[str, Any]) -> str | None:
    """Return the digest a published prompt carries."""
    params = event.get("params")
    digest = params.get(DIGEST_KEY) if isinstance(params, Mapping) else None
    return digest if isinstance(digest, str) else None


def may_open(session_id: str, elicitation_id: str, source: str) -> bool:
    """Whether a prompt from *source* may use this id: it can't replace another source's."""
    found = pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
    if found is None:
        return True
    params = found[1].get("params")
    if isinstance(params, Mapping) and params.get("target_session_id") not in (None, session_id):
        return True
    return found[1].get("source") == source


def require_shown_request(
    session_id: str, elicitation_id: object, answer: Mapping[str, Any]
) -> None:
    """Refuse an answer that doesn't name exactly the request now waiting under this id.

    :raises ZofNeutralError: 404 when nothing is waiting; 409 when the answer names no request,
        another one, or approves one whose card was cut short.
    """
    found = (
        pending_elicitations.lookup(elicitation_id, conversation_id=session_id)
        if isinstance(elicitation_id, str)
        else None
    )
    if found is None or not isinstance(elicitation_id, str):
        raise ZofNeutralError(REQUEST_GONE, code=ErrorCode.NOT_FOUND)
    named = answer.get(DIGEST_KEY)
    if not isinstance(named, str) or not named:
        raise ZofNeutralError(REQUEST_NOT_NAMED, code=ErrorCode.CONFLICT)
    full = pending_elicitations.full_request_for(session_id, elicitation_id)
    shown = shown_digest(found[1])
    # The full text must belong to the prompt on screen, not to one that replaced it.
    if full is not None and full.shown == shown and named == full.digest:
        return
    if shown is None or named != shown:
        raise ZofNeutralError(REQUEST_CHANGED, code=ErrorCode.CONFLICT)
    params = found[1].get("params")
    if answer.get("action") == "accept" and isinstance(params, Mapping):
        if params.get(SHORTENED_KEY):
            raise ZofNeutralError(REQUEST_CUT_SHORT, code=ErrorCode.CONFLICT)
