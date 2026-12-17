"""Refusal codes the relay and the runner answer with, in the OpenAI error shape."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final


class RefusalCode(StrEnum):
    ROUTE_NOT_ALLOWED = "route_not_allowed"
    RELAY_TOKEN_MISSING = "relay_token_missing"
    RELAY_TOKEN_MALFORMED = "relay_token_malformed"
    RELAY_TOKEN_UNKNOWN = "relay_token_unknown"
    RELAY_TOKEN_REVOKED = "relay_token_revoked"
    RELAY_TOKEN_EXPIRED = "relay_token_expired"
    MODEL_NOT_ALLOWED = "model_not_allowed"
    BODY_TOO_LARGE = "body_too_large"
    BODY_INVALID = "body_invalid"
    RELAY_BUDGET_REACHED = "relay_budget_reached"
    SESSION_BUDGET_REACHED = "session_budget_reached"
    RELAY_SESSIONS_FULL = "relay_sessions_full"
    RELAY_RATE_LIMITED = "relay_rate_limited"
    UPSTREAM_AUTH_FAILED = "upstream_auth_failed"
    UPSTREAM_UNAVAILABLE = "upstream_unavailable"
    CREDENTIAL_UNAVAILABLE = "credential_unavailable"
    MODEL_RELAY_UNAVAILABLE = "model_relay_unavailable"
    MODEL_RELAY_MISCONFIGURED = "model_relay_misconfigured"
    MODEL_RELAY_UNSUPPORTED_HARNESS = "model_relay_unsupported_harness"


_STATUS: Final[dict[RefusalCode, int]] = {
    RefusalCode.ROUTE_NOT_ALLOWED: 404,
    RefusalCode.RELAY_TOKEN_MISSING: 401,
    RefusalCode.RELAY_TOKEN_MALFORMED: 401,
    RefusalCode.RELAY_TOKEN_UNKNOWN: 401,
    RefusalCode.RELAY_TOKEN_REVOKED: 401,
    RefusalCode.RELAY_TOKEN_EXPIRED: 401,
    RefusalCode.MODEL_NOT_ALLOWED: 403,
    RefusalCode.BODY_TOO_LARGE: 413,
    RefusalCode.BODY_INVALID: 400,
    RefusalCode.RELAY_BUDGET_REACHED: 429,
    RefusalCode.SESSION_BUDGET_REACHED: 429,
    RefusalCode.RELAY_SESSIONS_FULL: 429,
    RefusalCode.RELAY_RATE_LIMITED: 429,
    RefusalCode.UPSTREAM_AUTH_FAILED: 502,
    RefusalCode.UPSTREAM_UNAVAILABLE: 502,
    RefusalCode.CREDENTIAL_UNAVAILABLE: 503,
    RefusalCode.MODEL_RELAY_UNAVAILABLE: 503,
    RefusalCode.MODEL_RELAY_MISCONFIGURED: 503,
    RefusalCode.MODEL_RELAY_UNSUPPORTED_HARNESS: 400,
}

_MESSAGES: Final[dict[RefusalCode, str]] = {
    RefusalCode.ROUTE_NOT_ALLOWED: (
        "The model relay only serves POST /v1/responses, POST /v1/chat/completions "
        "and GET /v1/models over plain HTTP, so use one of those."
    ),
    RefusalCode.RELAY_TOKEN_MISSING: (
        "Send the session's relay token as a Bearer token or in the api-key header."
    ),
    RefusalCode.RELAY_TOKEN_MALFORMED: (
        "The relay token is not in the expected form, so restart the session to get a new one."
    ),
    RefusalCode.RELAY_TOKEN_UNKNOWN: (
        "The relay does not know this token, so restart the session to register again."
    ),
    RefusalCode.RELAY_TOKEN_REVOKED: (
        "This session's relay token was revoked, so start a new session."
    ),
    RefusalCode.RELAY_TOKEN_EXPIRED: (
        "This session's relay token expired, so resume or restart the session for a new one."
    ),
    RefusalCode.MODEL_NOT_ALLOWED: (
        "This model is not on the relay's allowed list for the session, so pick an allowed one."
    ),
    RefusalCode.BODY_TOO_LARGE: (
        "The request body is larger than the relay accepts, so shorten the input."
    ),
    RefusalCode.BODY_INVALID: (
        "The request body must be a JSON object with valid fields, so fix the request."
    ),
    RefusalCode.RELAY_BUDGET_REACHED: (
        "The relay's daily token budget is used up, so wait until it resets."
    ),
    RefusalCode.SESSION_BUDGET_REACHED: (
        "This session's daily token budget is used up, so wait until it resets."
    ),
    RefusalCode.RELAY_SESSIONS_FULL: (
        "The relay has the maximum number of live sessions, so end one or retry later."
    ),
    RefusalCode.RELAY_RATE_LIMITED: (
        "Too many model requests right now, so retry after the time in Retry-After."
    ),
    RefusalCode.UPSTREAM_AUTH_FAILED: (
        "The model provider refused the relay's credential, so ask the operator to check it."
    ),
    RefusalCode.UPSTREAM_UNAVAILABLE: (
        "The model provider could not be reached, so retry shortly."
    ),
    RefusalCode.CREDENTIAL_UNAVAILABLE: (
        "The relay has no valid model credential right now, so retry after Retry-After."
    ),
    RefusalCode.MODEL_RELAY_UNAVAILABLE: (
        "The model relay is not reachable, so ask the operator to start it and retry."
    ),
    RefusalCode.MODEL_RELAY_MISCONFIGURED: (
        "The model relay settings are invalid, so ask the operator to fix the configuration."
    ),
    RefusalCode.MODEL_RELAY_UNSUPPORTED_HARNESS: (
        "This harness cannot run behind the model relay, so pick a supported harness."
    ),
}

_TYPES: Final[dict[int, str]] = {
    400: "invalid_request_error",
    401: "authentication_error",
    403: "permission_error",
    404: "not_found_error",
    413: "invalid_request_error",
    429: "rate_limit_error",
    502: "api_error",
    503: "api_error",
}

# Codes whose answer carries Retry-After because waiting can help.
RETRY_AFTER_CODES: Final[frozenset[RefusalCode]] = frozenset(
    {
        RefusalCode.RELAY_BUDGET_REACHED,
        RefusalCode.SESSION_BUDGET_REACHED,
        RefusalCode.RELAY_SESSIONS_FULL,
        RefusalCode.RELAY_RATE_LIMITED,
        RefusalCode.CREDENTIAL_UNAVAILABLE,
    }
)


def status_for(code: RefusalCode) -> int:
    return _STATUS[code]


def error_body(code: RefusalCode) -> dict[str, dict[str, str]]:
    return {
        "error": {
            "code": code.value,
            "message": _MESSAGES[code],
            "type": _TYPES[_STATUS[code]],
        }
    }


@dataclass(frozen=True)
class Refuse:
    """A refusal with its code; ``retry_after_s`` is set for the codes that carry Retry-After."""

    code: RefusalCode
    retry_after_s: int | None = None

    def __post_init__(self) -> None:
        if self.code in RETRY_AFTER_CODES and (
            self.retry_after_s is None or self.retry_after_s <= 0
        ):
            raise ValueError(f"{self.code.value} needs retry_after_s > 0")
