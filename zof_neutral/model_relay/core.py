"""Pure request planning: route, token, body, model and limit checks before any forward."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from zof_neutral.model_relay.codes import RefusalCode, Refuse
from zof_neutral.model_relay.limits import (
    LimitState,
    RelayLimits,
    Reservation,
    reservation_tokens,
)
from zof_neutral.model_relay.tokens import (
    IssuedToken,
    RandomBytes,
    SessionEntry,
    TokenTable,
)


class Route(StrEnum):
    RESPONSES = "/v1/responses"
    CHAT_COMPLETIONS = "/v1/chat/completions"
    MODELS = "/v1/models"


# A runner registers a session title as ``<session>:title:<n>``; it counts under its session.
TITLE_SESSION_MARK: Final = ":title:"
# Titles are a convenience, so a few at a time relay-wide and never at a session's expense.
MAX_LIVE_TITLES: Final = 2
TITLE_RETRY_AFTER_S: Final = 5


def is_title_session(session_id: str) -> bool:
    return TITLE_SESSION_MARK in session_id


def parent_session_id(session_id: str) -> str:
    return session_id.partition(TITLE_SESSION_MARK)[0]


_ALLOWED_ROUTES: Final[dict[tuple[str, str], Route]] = {
    ("POST", Route.RESPONSES.value): Route.RESPONSES,
    ("POST", Route.CHAT_COMPLETIONS.value): Route.CHAT_COMPLETIONS,
    ("GET", Route.MODELS.value): Route.MODELS,
}


@dataclass(frozen=True)
class CoreConfig:
    """Relay-side model list, aliases and limits; never built from anything an agent can write."""

    models: frozenset[str]
    aliases: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    limits: RelayLimits = field(default_factory=RelayLimits)

    def __post_init__(self) -> None:
        if not self.models:
            raise ValueError("the relay needs at least one model")
        for alias, target in self.aliases.items():
            if target not in self.models:
                raise ValueError(f"alias {alias!r} points at a model the relay does not serve")


@dataclass(frozen=True)
class RegisterRequest:
    session_id: str
    harness: str
    requested_models: tuple[str, ...]


@dataclass(frozen=True)
class RelayRequest:
    method: str
    path: str
    headers: tuple[tuple[str, str], ...] = field(repr=False)
    body: bytes = field(repr=False)


@dataclass(frozen=True)
class Forward:
    session_id: str
    harness: str
    token_id: str
    route: Route
    model: str
    stream: bool
    reservation: Reservation
    body: bytes = field(repr=False)


@dataclass(frozen=True)
class LocalModels:
    session_id: str
    token_id: str
    model_ids: tuple[str, ...]


def new_token_table(limits: RelayLimits) -> TokenTable:
    return TokenTable(idle_s=limits.token_idle_s, hard_max_s=limits.token_hard_max_s)


def new_limit_state(limits: RelayLimits) -> LimitState:
    return LimitState(limits)


def resolve_model(name: object, cfg: CoreConfig) -> str | None:
    if not isinstance(name, str):
        return None
    target = cfg.aliases.get(name, name)
    return target if target in cfg.models else None


def register_session(
    request: RegisterRequest,
    table: TokenTable,
    cfg: CoreConfig,
    now: float,
    random_bytes: RandomBytes,
) -> IssuedToken | Refuse:
    if not request.session_id or not request.harness:
        return Refuse(RefusalCode.BODY_INVALID)
    # Intersect with the relay's own list: a registration can narrow it, never widen it.
    allowed = frozenset(
        model
        for model in (resolve_model(name, cfg) for name in request.requested_models)
        if model is not None
    )
    if not allowed:
        return Refuse(RefusalCode.MODEL_NOT_ALLOWED)
    live = table.live_entries(now)
    if is_title_session(request.session_id):
        titles = {
            entry.session_id
            for entry in live
            if is_title_session(entry.session_id) and entry.session_id != request.session_id
        }
        if len(titles) >= MAX_LIVE_TITLES:
            return Refuse(RefusalCode.RELAY_SESSIONS_FULL, TITLE_RETRY_AFTER_S)
    parent = parent_session_id(request.session_id)
    others = {parent_session_id(entry.session_id) for entry in live} - {parent}
    if len(others) >= cfg.limits.max_live_sessions:
        wait = table.seconds_until_next_expiry(now) or 1.0
        return Refuse(RefusalCode.RELAY_SESSIONS_FULL, max(1, math.ceil(wait)))
    return table.add(request.session_id, request.harness, allowed, now, random_bytes)


def _header_values(headers: tuple[tuple[str, str], ...], name: str) -> list[str]:
    return [value for key, value in headers if key.lower() == name]


def _extract_token(headers: tuple[tuple[str, str], ...]) -> str | RefusalCode:
    candidates: set[str] = set()
    for value in _header_values(headers, "authorization"):
        parts = value.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return RefusalCode.RELAY_TOKEN_MALFORMED
        candidates.add(parts[1])
    candidates.update(value.strip() for value in _header_values(headers, "api-key"))
    if not candidates:
        return RefusalCode.RELAY_TOKEN_MISSING
    if len(candidates) > 1:
        return RefusalCode.RELAY_TOKEN_MALFORMED
    return candidates.pop()


def _reject_constant(_: str) -> object:
    raise ValueError("NaN and Infinity are not JSON")


def _parse_object(body: bytes) -> dict[str, object] | None:
    try:
        parsed = json.loads(body, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _bound_output(body: dict[str, object], route: Route, cap: int) -> int | None:
    """Sets the route's output field to ``min(asked, cap)``; ``None`` means an invalid field."""
    names = (
        ("max_output_tokens",)
        if route is Route.RESPONSES
        else ("max_completion_tokens", "max_tokens")
    )
    asked: list[int] = []
    for name in names:
        value = body.get(name)
        if value is None:
            continue
        number = _positive_int(value)
        if number is None:
            return None
        asked.append(number)
    bounded = min([*asked, cap])
    if route is Route.RESPONSES:
        body["max_output_tokens"] = bounded
    else:
        # GPT-5 and o-series deployments reject max_tokens, so only max_completion_tokens goes up.
        body.pop("max_tokens", None)
        body["max_completion_tokens"] = bounded
    return bounded


def _stream_flag(body: dict[str, object], route: Route) -> bool | None:
    stream = body.get("stream")
    if stream is None:
        return False
    if not isinstance(stream, bool):
        return None
    if stream and route is Route.CHAT_COMPLETIONS:
        options = body.get("stream_options")
        if options is None:
            options = {}
        if not isinstance(options, dict):
            return None
        # Without usage on the stream, settlement would have to keep the full reservation.
        body["stream_options"] = {**options, "include_usage": True}
    return stream


def _single_choice(body: dict[str, object]) -> bool:
    """Chat ``n`` multiplies output past the reservation, so only one choice is allowed."""
    choices = body.get("n")
    return choices is None or (type(choices) is int and choices == 1)


def _local_models(entry: SessionEntry, cfg: CoreConfig) -> tuple[str, ...]:
    aliases = {alias for alias, target in cfg.aliases.items() if target in entry.models}
    return tuple(sorted(entry.models | aliases))


def plan_request(
    request: RelayRequest,
    table: TokenTable,
    limits: LimitState,
    cfg: CoreConfig,
    now: float,
) -> Refuse | Forward | LocalModels:
    route = _ALLOWED_ROUTES.get((request.method.upper(), request.path))
    if route is None or _header_values(request.headers, "upgrade"):
        return Refuse(RefusalCode.ROUTE_NOT_ALLOWED)

    token = _extract_token(request.headers)
    if isinstance(token, RefusalCode):
        return Refuse(token)
    entry = table.lookup(token, now)
    if isinstance(entry, RefusalCode):
        return Refuse(entry)

    if route is Route.MODELS:
        # Only answered requests count as use, so a refused retry loop can't keep a token alive.
        table.touch(entry.token_hash, now)
        return LocalModels(entry.session_id, entry.token_id, _local_models(entry, cfg))

    if len(request.body) > cfg.limits.max_body_bytes:
        return Refuse(RefusalCode.BODY_TOO_LARGE)
    body = _parse_object(request.body)
    if body is None:
        return Refuse(RefusalCode.BODY_INVALID)
    model = resolve_model(body.get("model"), cfg)
    if model is None or model not in entry.models:
        return Refuse(RefusalCode.MODEL_NOT_ALLOWED)
    body["model"] = model

    capped_output = _bound_output(body, route, cfg.limits.max_output_tokens)
    stream = _stream_flag(body, route)
    if capped_output is None or stream is None or not _single_choice(body):
        return Refuse(RefusalCode.BODY_INVALID)

    reservation = limits.reserve(
        entry.session_id, reservation_tokens(request.body, capped_output), stream, now
    )
    if isinstance(reservation, Refuse):
        return reservation
    table.touch(entry.token_hash, now)
    return Forward(
        session_id=entry.session_id,
        harness=entry.harness,
        token_id=entry.token_id,
        route=route,
        model=model,
        stream=stream,
        reservation=reservation,
        body=json.dumps(body, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(),
    )
