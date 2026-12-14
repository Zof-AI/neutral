from __future__ import annotations

import itertools
import json
from collections.abc import Callable
from types import MappingProxyType

import pytest

from zof_neutral.model_relay.codes import RefusalCode, Refuse
from zof_neutral.model_relay.core import (
    MAX_LIVE_TITLES,
    TITLE_RETRY_AFTER_S,
    CoreConfig,
    Forward,
    LocalModels,
    RegisterRequest,
    RelayRequest,
    Route,
    new_limit_state,
    new_token_table,
    plan_request,
    register_session,
    resolve_model,
)
from zof_neutral.model_relay.limits import LimitState, RelayLimits, Reservation
from zof_neutral.model_relay.tokens import IssuedToken, TokenTable

_NOW = 1_767_225_600.0

# Made-up deployment names and alias; nothing here names a real deployment.
DEPLOY_FAST = "deploy-fast"
DEPLOY_DEEP = "deploy-deep"
ALIAS_FAST = "relay-fast"


def make_config(**limit_overrides: int) -> CoreConfig:
    return CoreConfig(
        models=frozenset({DEPLOY_FAST, DEPLOY_DEEP}),
        aliases=MappingProxyType({ALIAS_FAST: DEPLOY_FAST}),
        limits=RelayLimits(**limit_overrides),
    )


def counter_bytes() -> Callable[[int], bytes]:
    counter = itertools.count(1)
    return lambda size: next(counter).to_bytes(size, "big")


def post(
    path: str,
    body: dict[str, object] | bytes,
    token: str | None,
    extra_headers: tuple[tuple[str, str], ...] = (),
) -> RelayRequest:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    headers = (("authorization", f"Bearer {token}"),) if token is not None else ()
    return RelayRequest(method="POST", path=path, headers=headers + extra_headers, body=raw)


class _Relay:
    def __init__(self, cfg: CoreConfig | None = None) -> None:
        self.cfg = cfg or make_config()
        self.table: TokenTable = new_token_table(self.cfg.limits)
        self.limits: LimitState = new_limit_state(self.cfg.limits)
        self.rng = counter_bytes()

    def register(self, session_id: str = "s-1", models: tuple[str, ...] = (DEPLOY_FAST,)) -> str:
        result = register_session(
            RegisterRequest(session_id=session_id, harness="codex", requested_models=models),
            self.table,
            self.cfg,
            _NOW,
            self.rng,
        )
        assert isinstance(result, IssuedToken)
        return result.token

    def plan(self, request: RelayRequest, now: float = _NOW) -> Refuse | Forward | LocalModels:
        return plan_request(request, self.table, self.limits, self.cfg, now)


def _code(result: object) -> RefusalCode:
    assert isinstance(result, Refuse), result
    return result.code


def _forward(result: object) -> Forward:
    assert isinstance(result, Forward), result
    return result


# --- registration -------------------------------------------------------------------


def test_registration_intersects_with_relay_models_after_aliases() -> None:
    relay = _Relay()
    result = register_session(
        RegisterRequest("s-1", "codex", (ALIAS_FAST, "not-on-relay")),
        relay.table,
        relay.cfg,
        _NOW,
        relay.rng,
    )
    assert isinstance(result, IssuedToken)
    assert result.entry.models == frozenset({DEPLOY_FAST})


@pytest.mark.parametrize("models", [(), ("not-on-relay",), ("other", "unknown")])
def test_registration_with_no_relay_model_is_refused(models: tuple[str, ...]) -> None:
    relay = _Relay()
    result = register_session(
        RegisterRequest("s-1", "codex", models), relay.table, relay.cfg, _NOW, relay.rng
    )
    assert _code(result) == RefusalCode.MODEL_NOT_ALLOWED
    assert relay.table.live_count(_NOW) == 0


def test_registration_never_adds_a_model() -> None:
    relay = _Relay()
    token = relay.register(models=(DEPLOY_FAST,))
    result = relay.plan(post("/v1/responses", {"model": DEPLOY_DEEP}, token))
    assert _code(result) == RefusalCode.MODEL_NOT_ALLOWED


@pytest.mark.parametrize(("session_id", "harness"), [("", "codex"), ("s-1", "")])
def test_registration_needs_session_and_harness(session_id: str, harness: str) -> None:
    relay = _Relay()
    result = register_session(
        RegisterRequest(session_id, harness, (DEPLOY_FAST,)),
        relay.table,
        relay.cfg,
        _NOW,
        relay.rng,
    )
    assert _code(result) == RefusalCode.BODY_INVALID


def test_twenty_first_live_session_is_refused_with_retry_after() -> None:
    relay = _Relay()
    for index in range(20):
        relay.register(session_id=f"s-{index}")
    result = register_session(
        RegisterRequest("s-extra", "codex", (DEPLOY_FAST,)),
        relay.table,
        relay.cfg,
        _NOW,
        relay.rng,
    )
    assert _code(result) == RefusalCode.RELAY_SESSIONS_FULL
    assert isinstance(result, Refuse)
    assert result.retry_after_s is not None and result.retry_after_s > 0
    relay.register(session_id="s-0")
    assert relay.table.live_count(_NOW) == 20


def _try_register(relay: _Relay, session_id: str) -> IssuedToken | Refuse:
    return register_session(
        RegisterRequest(session_id, "codex", (DEPLOY_FAST,)),
        relay.table,
        relay.cfg,
        _NOW,
        relay.rng,
    )


def test_a_title_in_flight_never_takes_a_real_session_slot() -> None:
    relay = _Relay()
    for index in range(19):
        relay.register(session_id=f"s-{index}")
    relay.register(session_id="s-0:title:1")

    assert isinstance(_try_register(relay, "s-19"), IssuedToken)
    assert _code(_try_register(relay, "s-20")) == RefusalCode.RELAY_SESSIONS_FULL


def test_a_leaked_title_counts_under_its_parent() -> None:
    # A title whose revoke failed stays live, but only as part of its own session.
    relay = _Relay()
    for index in range(19):
        relay.register(session_id=f"s-{index}")
        if index < MAX_LIVE_TITLES:
            relay.register(session_id=f"s-{index}:title:1")

    assert isinstance(_try_register(relay, "s-19"), IssuedToken)


def test_the_title_cap_refuses_only_titles_with_a_short_retry() -> None:
    relay = _Relay()
    for index in range(MAX_LIVE_TITLES):
        relay.register(session_id=f"s-{index}")
        relay.register(session_id=f"s-{index}:title:{index}")

    refused = _try_register(relay, "s-0:title:99")
    assert _code(refused) == RefusalCode.RELAY_SESSIONS_FULL
    assert isinstance(refused, Refuse) and refused.retry_after_s == TITLE_RETRY_AFTER_S
    assert isinstance(_try_register(relay, "s-new"), IssuedToken)
    # Re-registering a title that is already live replaces it rather than counting twice.
    assert isinstance(_try_register(relay, "s-0:title:0"), IssuedToken)


def test_alias_target_must_be_a_relay_model() -> None:
    with pytest.raises(ValueError, match="alias"):
        CoreConfig(models=frozenset({DEPLOY_FAST}), aliases=MappingProxyType({"a": "missing"}))
    with pytest.raises(ValueError, match="model"):
        CoreConfig(models=frozenset(), aliases=MappingProxyType({}))


def test_resolve_model() -> None:
    cfg = make_config()
    assert resolve_model(ALIAS_FAST, cfg) == DEPLOY_FAST
    assert resolve_model(DEPLOY_DEEP, cfg) == DEPLOY_DEEP
    assert resolve_model("unknown", cfg) is None


# --- routes and tokens --------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/responses"),
        ("POST", "/v1/models"),
        ("POST", "/v1/embeddings"),
        ("POST", "/v1/responses/"),
        ("POST", "/v1/responses?x=1"),
        ("DELETE", "/v1/chat/completions"),
        ("POST", "/openai/deployments/x/chat/completions"),
    ],
)
def test_only_three_routes_pass(method: str, path: str) -> None:
    relay = _Relay()
    token = relay.register()
    request = RelayRequest(method, path, (("authorization", f"Bearer {token}"),), b"{}")
    assert _code(relay.plan(request)) == RefusalCode.ROUTE_NOT_ALLOWED


def test_route_is_checked_before_the_token() -> None:
    relay = _Relay()
    assert _code(relay.plan(RelayRequest("POST", "/v1/files", (), b"{}"))) == (
        RefusalCode.ROUTE_NOT_ALLOWED
    )


def test_upgrade_header_is_refused() -> None:
    relay = _Relay()
    token = relay.register()
    request = post("/v1/responses", {"model": DEPLOY_FAST}, token, (("Upgrade", "websocket"),))
    assert _code(relay.plan(request)) == RefusalCode.ROUTE_NOT_ALLOWED


def test_token_from_bearer_or_api_key() -> None:
    relay = _Relay()
    token = relay.register()
    _forward(relay.plan(post("/v1/responses", {"model": DEPLOY_FAST}, token)))
    request = RelayRequest(
        "POST", "/v1/responses", (("Api-Key", token),), json.dumps({"model": DEPLOY_FAST}).encode()
    )
    _forward(relay.plan(request))
    same_in_both = post("/v1/responses", {"model": DEPLOY_FAST}, token, (("api-key", token),))
    _forward(relay.plan(same_in_both))


def test_missing_token() -> None:
    relay = _Relay()
    relay.register()
    assert _code(relay.plan(post("/v1/responses", {"model": DEPLOY_FAST}, None))) == (
        RefusalCode.RELAY_TOKEN_MISSING
    )


def test_two_different_tokens_are_malformed() -> None:
    relay = _Relay()
    first = relay.register("s-1")
    second = relay.register("s-2")
    request = post("/v1/responses", {"model": DEPLOY_FAST}, first, (("api-key", second),))
    assert _code(relay.plan(request)) == RefusalCode.RELAY_TOKEN_MALFORMED


@pytest.mark.parametrize("value", ["Basic abc", "Bearer", "Bearer a b", "zrt_raw"])
def test_non_bearer_authorization_is_malformed(value: str) -> None:
    relay = _Relay()
    relay.register()
    request = RelayRequest("POST", "/v1/responses", (("authorization", value),), b"{}")
    assert _code(relay.plan(request)) == RefusalCode.RELAY_TOKEN_MALFORMED


def test_unknown_revoked_and_expired_tokens() -> None:
    relay = _Relay()
    token = relay.register()
    stranger = "zrt_" + "Q" * 43
    body = {"model": DEPLOY_FAST}
    assert (
        _code(relay.plan(post("/v1/responses", body, stranger))) == RefusalCode.RELAY_TOKEN_UNKNOWN
    )
    expired_at = _NOW + relay.cfg.limits.token_idle_s + 1
    assert _code(relay.plan(post("/v1/responses", body, token), now=expired_at)) == (
        RefusalCode.RELAY_TOKEN_EXPIRED
    )
    relay.table.revoke_session("s-1")
    assert _code(relay.plan(post("/v1/responses", body, token))) == RefusalCode.RELAY_TOKEN_REVOKED


def test_use_keeps_the_token_alive() -> None:
    relay = _Relay()
    token = relay.register()
    idle = relay.cfg.limits.token_idle_s
    _forward(relay.plan(post("/v1/responses", {"model": DEPLOY_FAST}, token), now=_NOW + idle - 1))
    _forward(
        relay.plan(post("/v1/responses", {"model": DEPLOY_FAST}, token), now=_NOW + idle + 10)
    )


def test_models_route_lists_the_session_models_and_their_aliases() -> None:
    relay = _Relay()
    token = relay.register(models=(DEPLOY_FAST,))
    request = RelayRequest("GET", "/v1/models", (("authorization", f"Bearer {token}"),), b"")
    result = relay.plan(request)
    assert isinstance(result, LocalModels)
    assert result.model_ids == (DEPLOY_FAST, ALIAS_FAST)


# --- body and model -----------------------------------------------------------------


def test_body_over_eight_mib_is_too_large() -> None:
    relay = _Relay()
    token = relay.register()
    huge = b'{"model":"deploy-fast","input":"' + b"x" * (8 * 1024 * 1024) + b'"}'
    assert _code(relay.plan(post("/v1/responses", huge, token))) == RefusalCode.BODY_TOO_LARGE


@pytest.mark.parametrize(
    "raw",
    [b"", b"not json", b"[1, 2]", b'"text"', b"\xff\xfe\x00", b'{"model": NaN}', b"[" * 100_000],
)
def test_body_must_be_a_json_object(raw: bytes) -> None:
    relay = _Relay()
    token = relay.register()
    assert _code(relay.plan(post("/v1/responses", raw, token))) == RefusalCode.BODY_INVALID


@pytest.mark.parametrize("body", [{}, {"model": None}, {"model": 3}, {"model": "unknown"}])
def test_missing_or_unknown_model(body: dict[str, object]) -> None:
    relay = _Relay()
    token = relay.register()
    assert _code(relay.plan(post("/v1/responses", body, token))) == RefusalCode.MODEL_NOT_ALLOWED


def test_alias_is_replaced_by_the_deployment_name() -> None:
    relay = _Relay()
    token = relay.register(models=(ALIAS_FAST,))
    forward = _forward(relay.plan(post("/v1/chat/completions", {"model": ALIAS_FAST}, token)))
    assert forward.model == DEPLOY_FAST
    assert forward.route is Route.CHAT_COMPLETIONS
    assert json.loads(forward.body)["model"] == DEPLOY_FAST
    assert forward.body not in repr(forward).encode()


# --- output bounding ----------------------------------------------------------------


@pytest.mark.parametrize(("asked", "expected"), [(None, 32_768), (100, 100), (10**9, 32_768)])
def test_responses_output_is_capped(asked: int | None, expected: int) -> None:
    relay = _Relay()
    token = relay.register()
    body: dict[str, object] = {"model": DEPLOY_FAST}
    if asked is not None:
        body["max_output_tokens"] = asked
    forward = _forward(relay.plan(post("/v1/responses", body, token)))
    assert json.loads(forward.body)["max_output_tokens"] == expected


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, 32_768),
        ({"max_completion_tokens": 50}, 50),
        ({"max_tokens": 70}, 70),
        ({"max_tokens": 70, "max_completion_tokens": 90}, 70),
        ({"max_tokens": 10**8}, 32_768),
        ({"max_tokens": None}, 32_768),
    ],
)
def test_chat_output_uses_max_completion_tokens(fields: dict[str, object], expected: int) -> None:
    relay = _Relay()
    token = relay.register()
    forward = _forward(
        relay.plan(post("/v1/chat/completions", {"model": DEPLOY_FAST, **fields}, token))
    )
    sent = json.loads(forward.body)
    assert sent["max_completion_tokens"] == expected
    assert "max_tokens" not in sent


@pytest.mark.parametrize("bad", [0, -1, "100", 1.5, True])
def test_invalid_output_limits_are_refused(bad: object) -> None:
    relay = _Relay()
    token = relay.register()
    assert (
        _code(
            relay.plan(
                post("/v1/responses", {"model": DEPLOY_FAST, "max_output_tokens": bad}, token)
            )
        )
        == RefusalCode.BODY_INVALID
    )
    assert (
        _code(
            relay.plan(
                post("/v1/chat/completions", {"model": DEPLOY_FAST, "max_tokens": bad}, token)
            )
        )
        == RefusalCode.BODY_INVALID
    )


def test_chat_stream_forces_include_usage() -> None:
    relay = _Relay()
    token = relay.register()
    forward = _forward(
        relay.plan(
            post(
                "/v1/chat/completions",
                {"model": DEPLOY_FAST, "stream": True, "stream_options": {"include_usage": False}},
                token,
            )
        )
    )
    assert forward.stream is True
    assert json.loads(forward.body)["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("body_extra", [{"stream": "yes"}, {"stream": True, "stream_options": 1}])
def test_bad_stream_fields_are_refused(body_extra: dict[str, object]) -> None:
    relay = _Relay()
    token = relay.register()
    body = {"model": DEPLOY_FAST, **body_extra}
    assert _code(relay.plan(post("/v1/chat/completions", body, token))) == RefusalCode.BODY_INVALID


# --- limits through plan_request ----------------------------------------------------


def test_forward_reserves_estimated_input_plus_capped_output() -> None:
    relay = _Relay()
    token = relay.register()
    request = post("/v1/responses", {"model": DEPLOY_FAST, "max_output_tokens": 100}, token)
    forward = _forward(relay.plan(request))
    assert isinstance(forward.reservation, Reservation)
    assert forward.reservation.tokens == -(-len(request.body) // 3) + 100
    assert relay.limits.relay_committed(_NOW) == forward.reservation.tokens


def test_fifth_concurrent_stream_is_rate_limited() -> None:
    relay = _Relay()
    token = relay.register()
    body = {"model": DEPLOY_FAST, "stream": True}
    for _ in range(4):
        _forward(relay.plan(post("/v1/responses", body, token)))
    result = relay.plan(post("/v1/responses", body, token))
    assert _code(result) == RefusalCode.RELAY_RATE_LIMITED
    assert isinstance(result, Refuse) and result.retry_after_s is not None


def test_relay_budget_refusal_reaches_the_caller() -> None:
    relay = _Relay(make_config(relay_tokens_per_day=40_000))
    token = relay.register()
    _forward(relay.plan(post("/v1/responses", {"model": DEPLOY_FAST}, token)))
    result = relay.plan(post("/v1/responses", {"model": DEPLOY_FAST}, token))
    assert _code(result) == RefusalCode.RELAY_BUDGET_REACHED
    assert isinstance(result, Refuse) and result.retry_after_s == 86_400


@pytest.mark.parametrize("n", [2, 128, 0, -1, "2", True, 1.0])
def test_chat_n_other_than_one_is_refused(n: object) -> None:
    relay = _Relay()
    token = relay.register()
    body = {"model": DEPLOY_FAST, "n": n}
    assert _code(relay.plan(post("/v1/chat/completions", body, token))) == RefusalCode.BODY_INVALID


@pytest.mark.parametrize("extra", [{}, {"n": 1}, {"n": None}])
def test_chat_n_absent_or_one_passes(extra: dict[str, object]) -> None:
    relay = _Relay()
    token = relay.register()
    _forward(relay.plan(post("/v1/chat/completions", {"model": DEPLOY_FAST, **extra}, token)))


def test_refused_requests_do_not_keep_the_token_alive() -> None:
    relay = _Relay()
    token = relay.register()
    idle = relay.cfg.limits.token_idle_s
    refused = relay.plan(post("/v1/responses", {"model": "unknown"}, token), now=_NOW + idle - 1)
    assert _code(refused) == RefusalCode.MODEL_NOT_ALLOWED
    late = relay.plan(post("/v1/responses", {"model": DEPLOY_FAST}, token), now=_NOW + idle + 1)
    assert _code(late) == RefusalCode.RELAY_TOKEN_EXPIRED


def test_models_listing_keeps_the_token_alive() -> None:
    relay = _Relay()
    token = relay.register()
    idle = relay.cfg.limits.token_idle_s
    listing = RelayRequest("GET", "/v1/models", (("authorization", f"Bearer {token}"),), b"")
    assert isinstance(relay.plan(listing, now=_NOW + idle - 1), LocalModels)
    _forward(relay.plan(post("/v1/responses", {"model": DEPLOY_FAST}, token), now=_NOW + idle + 1))
