"""Local backstop limits: daily token budgets, rate windows and stream concurrency."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, fields
from typing import Final

from zof_neutral.model_relay.codes import RefusalCode, Refuse
from zof_neutral.model_relay.tokens import TOKEN_HARD_MAX_S, TOKEN_IDLE_S

_DAY_S: Final = 86_400
_WINDOW_S: Final = 60.0
_INPUT_BYTES_PER_TOKEN: Final = 3


@dataclass(frozen=True)
class RelayLimits:
    """Defaults are the owner's numbers; the relay config may override each one."""

    relay_tokens_per_day: int = 5_000_000
    # No separate owner number; defaults to the relay-wide budget so the relay-wide one binds.
    session_tokens_per_day: int = 5_000_000
    max_live_sessions: int = 20
    relay_requests_per_minute: int = 240
    session_requests_per_minute: int = 60
    session_concurrent_streams: int = 4
    max_output_tokens: int = 32_768
    max_body_bytes: int = 8 * 1024 * 1024
    token_idle_s: int = TOKEN_IDLE_S
    token_hard_max_s: int = TOKEN_HARD_MAX_S

    def __post_init__(self) -> None:
        for spec in fields(self):
            value = getattr(self, spec.name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{spec.name} must be a positive integer")


@dataclass(frozen=True)
class Reservation:
    reservation_id: int
    session_id: str
    tokens: int
    day: int
    stream: bool


def estimate_input_tokens(body: bytes) -> int:
    return math.ceil(len(body) / _INPUT_BYTES_PER_TOKEN)


def reservation_tokens(body: bytes, capped_output: int) -> int:
    return estimate_input_tokens(body) + capped_output


def _utc_day(now: float) -> int:
    return int(now // _DAY_S)


def _seconds_to_utc_midnight(now: float) -> int:
    return max(1, math.ceil((_utc_day(now) + 1) * _DAY_S - now))


class LimitState:
    """Mutable counters; every method takes ``now`` so behaviour is reproducible in tests."""

    def __init__(self, limits: RelayLimits) -> None:
        self.limits = limits
        self._day: int | None = None
        self._relay_used = 0
        self._relay_reserved = 0
        self._session_used: dict[str, int] = {}
        self._session_reserved: dict[str, int] = {}
        self._relay_hits: deque[float] = deque()
        self._session_hits: dict[str, deque[float]] = {}
        self._streams: dict[str, int] = {}
        self._open: dict[int, Reservation] = {}
        self._next_id = 1

    def _roll(self, now: float) -> None:
        day = _utc_day(now)
        if day != self._day:
            # Reservations from the previous day stay open but no longer count against today.
            self._day = day
            self._relay_used = 0
            self._relay_reserved = 0
            self._session_used = {}
            self._session_reserved = {}

    def _prune_hits(self, hits: deque[float], now: float) -> None:
        while hits and hits[0] <= now - _WINDOW_S:
            hits.popleft()

    def _window_retry(self, hits: deque[float], now: float) -> int:
        return max(1, math.ceil(hits[0] + _WINDOW_S - now))

    def relay_committed(self, now: float) -> int:
        self._roll(now)
        return self._relay_used + self._relay_reserved

    def session_committed(self, session_id: str, now: float) -> int:
        self._roll(now)
        return self._session_used.get(session_id, 0) + self._session_reserved.get(session_id, 0)

    def open_streams(self, session_id: str) -> int:
        return self._streams.get(session_id, 0)

    def reserve(
        self, session_id: str, tokens: int, stream: bool, now: float
    ) -> Reservation | Refuse:
        self._roll(now)
        limits = self.limits
        self._prune_hits(self._relay_hits, now)
        session_hits = self._session_hits.get(session_id, deque())
        self._prune_hits(session_hits, now)
        if len(self._relay_hits) >= limits.relay_requests_per_minute:
            return Refuse(
                RefusalCode.RELAY_RATE_LIMITED, self._window_retry(self._relay_hits, now)
            )
        if len(session_hits) >= limits.session_requests_per_minute:
            return Refuse(RefusalCode.RELAY_RATE_LIMITED, self._window_retry(session_hits, now))
        if stream and self.open_streams(session_id) >= limits.session_concurrent_streams:
            return Refuse(RefusalCode.RELAY_RATE_LIMITED, 1)
        if self._relay_used + self._relay_reserved + tokens > limits.relay_tokens_per_day:
            return Refuse(RefusalCode.RELAY_BUDGET_REACHED, _seconds_to_utc_midnight(now))
        if self.session_committed(session_id, now) + tokens > limits.session_tokens_per_day:
            return Refuse(RefusalCode.SESSION_BUDGET_REACHED, _seconds_to_utc_midnight(now))

        assert self._day is not None
        reservation = Reservation(self._next_id, session_id, tokens, self._day, stream)
        self._next_id += 1
        self._open[reservation.reservation_id] = reservation
        self._relay_hits.append(now)
        session_hits.append(now)
        self._session_hits[session_id] = session_hits
        self._relay_reserved += tokens
        self._session_reserved[session_id] = self._session_reserved.get(session_id, 0) + tokens
        if stream:
            self._streams[session_id] = self.open_streams(session_id) + 1
        self._drop_idle_windows(now)
        return reservation

    def settle(self, reservation: Reservation, usage_total: int | None, now: float) -> None:
        """Charges real usage; missing usage (aborted stream) keeps the full reservation."""
        if self._open.pop(reservation.reservation_id, None) is None:
            return
        session_id = reservation.session_id
        if reservation.stream:
            remaining = self.open_streams(session_id) - 1
            if remaining > 0:
                self._streams[session_id] = remaining
            else:
                self._streams.pop(session_id, None)
        self._roll(now)
        if reservation.day != self._day:
            return
        charge = reservation.tokens if usage_total is None else max(0, usage_total)
        self._relay_reserved -= reservation.tokens
        self._session_reserved[session_id] = (
            self._session_reserved.get(session_id, 0) - reservation.tokens
        )
        self._relay_used += charge
        self._session_used[session_id] = self._session_used.get(session_id, 0) + charge

    def _drop_idle_windows(self, now: float) -> None:
        for session_id, hits in list(self._session_hits.items()):
            self._prune_hits(hits, now)
            if not hits:
                del self._session_hits[session_id]
