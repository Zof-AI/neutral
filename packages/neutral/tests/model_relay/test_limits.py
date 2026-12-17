from __future__ import annotations

import pytest

from zof_neutral.model_relay.codes import RefusalCode
from zof_neutral.model_relay.limits import (
    LimitState,
    RelayLimits,
    Reservation,
    estimate_input_tokens,
    reservation_tokens,
)

_DAY = 86_400.0
# A fixed UTC midnight (2026-01-01) keeps day boundaries readable.
_MIDNIGHT = 1_767_225_600.0


def _limits(**overrides: int) -> RelayLimits:
    return RelayLimits(**overrides)


def test_owner_defaults() -> None:
    limits = RelayLimits()
    assert limits.relay_tokens_per_day == 5_000_000
    assert limits.max_live_sessions == 20
    assert limits.relay_requests_per_minute == 240
    assert limits.session_requests_per_minute == 60
    assert limits.session_concurrent_streams == 4
    assert limits.max_output_tokens == 32_768
    assert limits.max_body_bytes == 8 * 1024 * 1024
    assert limits.token_idle_s == 7200
    assert limits.token_hard_max_s == 86_400


@pytest.mark.parametrize(
    "field", ["relay_tokens_per_day", "max_live_sessions", "max_output_tokens", "max_body_bytes"]
)
def test_non_positive_limits_are_rejected(field: str) -> None:
    with pytest.raises(ValueError, match=field):
        RelayLimits(**{field: 0})


def test_reservation_is_estimated_input_plus_capped_output() -> None:
    assert estimate_input_tokens(b"") == 0
    assert estimate_input_tokens(b"abc") == 1
    assert estimate_input_tokens(b"abcd") == 2
    assert reservation_tokens(b"x" * 10, capped_output=100) == 4 + 100


def test_reserve_and_settle_to_usage() -> None:
    state = LimitState(_limits())
    reservation = state.reserve("s-1", 1000, stream=False, now=_MIDNIGHT)
    assert isinstance(reservation, Reservation)
    assert state.relay_committed(_MIDNIGHT) == 1000
    assert state.session_committed("s-1", _MIDNIGHT) == 1000
    state.settle(reservation, usage_total=300, now=_MIDNIGHT + 1)
    assert state.relay_committed(_MIDNIGHT + 1) == 300
    assert state.session_committed("s-1", _MIDNIGHT + 1) == 300


def test_settle_without_usage_keeps_full_reservation() -> None:
    state = LimitState(_limits())
    reservation = state.reserve("s-1", 1000, stream=True, now=_MIDNIGHT)
    assert isinstance(reservation, Reservation)
    state.settle(reservation, usage_total=None, now=_MIDNIGHT + 1)
    assert state.relay_committed(_MIDNIGHT + 1) == 1000


def test_settle_twice_counts_once() -> None:
    state = LimitState(_limits())
    reservation = state.reserve("s-1", 1000, stream=True, now=_MIDNIGHT)
    assert isinstance(reservation, Reservation)
    state.settle(reservation, usage_total=10, now=_MIDNIGHT)
    state.settle(reservation, usage_total=10, now=_MIDNIGHT)
    assert state.relay_committed(_MIDNIGHT) == 10
    assert state.open_streams("s-1") == 0


def test_relay_budget_refuses_with_seconds_to_utc_midnight() -> None:
    state = LimitState(_limits(relay_tokens_per_day=1000))
    now = _MIDNIGHT + _DAY - 100.5
    assert isinstance(state.reserve("s-1", 600, stream=False, now=now), Reservation)
    refusal = state.reserve("s-2", 600, stream=False, now=now)
    assert not isinstance(refusal, Reservation)
    assert refusal.code == RefusalCode.RELAY_BUDGET_REACHED
    assert refusal.retry_after_s == 101


def test_budget_resets_on_the_next_utc_day() -> None:
    state = LimitState(_limits(relay_tokens_per_day=1000))
    first = state.reserve("s-1", 900, stream=False, now=_MIDNIGHT + 10)
    assert isinstance(first, Reservation)
    state.settle(first, usage_total=None, now=_MIDNIGHT + 20)
    assert not isinstance(state.reserve("s-1", 900, stream=False, now=_MIDNIGHT + 30), Reservation)
    assert isinstance(state.reserve("s-1", 900, stream=False, now=_MIDNIGHT + _DAY), Reservation)


def test_yesterdays_reservation_settles_without_charging_today() -> None:
    state = LimitState(_limits())
    late = state.reserve("s-1", 1000, stream=True, now=_MIDNIGHT - 1)
    assert isinstance(late, Reservation)
    state.settle(late, usage_total=None, now=_MIDNIGHT + 1)
    assert state.relay_committed(_MIDNIGHT + 1) == 0
    assert state.open_streams("s-1") == 0


def test_session_budget() -> None:
    state = LimitState(_limits(session_tokens_per_day=500))
    assert isinstance(state.reserve("s-1", 400, stream=False, now=_MIDNIGHT), Reservation)
    refusal = state.reserve("s-1", 200, stream=False, now=_MIDNIGHT)
    assert not isinstance(refusal, Reservation)
    assert refusal.code == RefusalCode.SESSION_BUDGET_REACHED
    assert refusal.retry_after_s == _DAY
    assert isinstance(state.reserve("s-2", 200, stream=False, now=_MIDNIGHT), Reservation)


def test_session_rate_window_and_retry_after() -> None:
    state = LimitState(_limits(session_requests_per_minute=3))
    for offset in (0.0, 10.0, 20.0):
        assert isinstance(
            state.reserve("s-1", 1, stream=False, now=_MIDNIGHT + offset), Reservation
        )
    refusal = state.reserve("s-1", 1, stream=False, now=_MIDNIGHT + 30.0)
    assert not isinstance(refusal, Reservation)
    assert refusal.code == RefusalCode.RELAY_RATE_LIMITED
    assert refusal.retry_after_s == 30
    assert isinstance(state.reserve("s-2", 1, stream=False, now=_MIDNIGHT + 30.0), Reservation)
    assert isinstance(state.reserve("s-1", 1, stream=False, now=_MIDNIGHT + 60.0), Reservation)


def test_relay_rate_window() -> None:
    state = LimitState(_limits(relay_requests_per_minute=2))
    assert isinstance(state.reserve("s-1", 1, stream=False, now=_MIDNIGHT), Reservation)
    assert isinstance(state.reserve("s-2", 1, stream=False, now=_MIDNIGHT + 0.5), Reservation)
    refusal = state.reserve("s-3", 1, stream=False, now=_MIDNIGHT + 0.5)
    assert not isinstance(refusal, Reservation)
    assert refusal.code == RefusalCode.RELAY_RATE_LIMITED
    assert refusal.retry_after_s == 60


def test_refused_requests_do_not_fill_the_window() -> None:
    state = LimitState(_limits(session_requests_per_minute=1))
    assert isinstance(state.reserve("s-1", 1, stream=False, now=_MIDNIGHT), Reservation)
    for offset in range(1, 50):
        state.reserve("s-1", 1, stream=False, now=_MIDNIGHT + offset)
    assert isinstance(state.reserve("s-1", 1, stream=False, now=_MIDNIGHT + 60), Reservation)


def test_fifth_concurrent_stream_is_refused_until_one_settles() -> None:
    state = LimitState(_limits())
    streams = [state.reserve("s-1", 1, stream=True, now=_MIDNIGHT) for _ in range(4)]
    assert all(isinstance(item, Reservation) for item in streams)
    refusal = state.reserve("s-1", 1, stream=True, now=_MIDNIGHT)
    assert not isinstance(refusal, Reservation)
    assert refusal.code == RefusalCode.RELAY_RATE_LIMITED
    assert refusal.retry_after_s > 0
    assert isinstance(state.reserve("s-1", 1, stream=False, now=_MIDNIGHT), Reservation)
    first = streams[0]
    assert isinstance(first, Reservation)
    state.settle(first, usage_total=1, now=_MIDNIGHT + 1)
    assert isinstance(state.reserve("s-1", 1, stream=True, now=_MIDNIGHT + 1), Reservation)
