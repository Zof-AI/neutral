from __future__ import annotations

import pytest

from zof_neutral.model_relay.codes import (
    RETRY_AFTER_CODES,
    RefusalCode,
    Refuse,
    error_body,
    status_for,
)

_EXPECTED_STATUS = {
    "route_not_allowed": 404,
    "relay_token_missing": 401,
    "relay_token_malformed": 401,
    "relay_token_unknown": 401,
    "relay_token_revoked": 401,
    "relay_token_expired": 401,
    "model_not_allowed": 403,
    "body_too_large": 413,
    "body_invalid": 400,
    "relay_budget_reached": 429,
    "session_budget_reached": 429,
    "relay_sessions_full": 429,
    "relay_rate_limited": 429,
    "upstream_auth_failed": 502,
    "upstream_unavailable": 502,
    "credential_unavailable": 503,
    "model_relay_unavailable": 503,
    "model_relay_misconfigured": 503,
    "model_relay_unsupported_harness": 400,
}


def test_code_list_matches_the_plan() -> None:
    assert {code.value for code in RefusalCode} == set(_EXPECTED_STATUS)


@pytest.mark.parametrize("code", list(RefusalCode))
def test_every_code_has_one_allowed_status(code: RefusalCode) -> None:
    assert status_for(code) == _EXPECTED_STATUS[code.value]
    assert status_for(code) in {400, 401, 403, 404, 413, 429, 502, 503}


@pytest.mark.parametrize("code", list(RefusalCode))
def test_error_body_is_openai_shaped_with_one_sentence(code: RefusalCode) -> None:
    body = error_body(code)
    assert set(body) == {"error"}
    error = body["error"]
    assert set(error) == {"code", "message", "type"}
    assert error["code"] == code.value
    message = error["message"]
    assert message.endswith(".")
    assert message.count(". ") == 0
    assert error["type"]


def test_retry_after_codes_are_the_throttling_and_unavailable_ones() -> None:
    assert {
        RefusalCode.RELAY_BUDGET_REACHED,
        RefusalCode.SESSION_BUDGET_REACHED,
        RefusalCode.RELAY_SESSIONS_FULL,
        RefusalCode.RELAY_RATE_LIMITED,
        RefusalCode.CREDENTIAL_UNAVAILABLE,
    } <= RETRY_AFTER_CODES
    assert all(status_for(code) in {429, 503} for code in RETRY_AFTER_CODES)


@pytest.mark.parametrize("code", sorted(RETRY_AFTER_CODES))
@pytest.mark.parametrize("retry_after_s", [None, 0, -5])
def test_retry_after_codes_need_a_positive_wait(
    code: RefusalCode, retry_after_s: int | None
) -> None:
    with pytest.raises(ValueError, match="retry_after_s"):
        Refuse(code, retry_after_s)


def test_other_codes_take_no_wait_by_default() -> None:
    assert Refuse(RefusalCode.BODY_INVALID).retry_after_s is None
    assert Refuse(RefusalCode.RELAY_RATE_LIMITED, 3).retry_after_s == 3
