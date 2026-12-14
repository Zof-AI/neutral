from __future__ import annotations

import json
from collections.abc import Callable

from hypothesis import event, given, settings
from hypothesis import strategies as st

from tests.model_relay.test_core import (
    ALIAS_FAST,
    DEPLOY_DEEP,
    DEPLOY_FAST,
    counter_bytes,
    make_config,
)
from zof_neutral.model_relay.codes import Refuse
from zof_neutral.model_relay.core import (
    CoreConfig,
    Forward,
    RegisterRequest,
    RelayRequest,
    new_limit_state,
    new_token_table,
    plan_request,
    register_session,
    resolve_model,
)
from zof_neutral.model_relay.limits import Reservation
from zof_neutral.model_relay.tokens import IssuedToken, SessionEntry, TokenTable

_START = 1_767_225_600.0
_MODEL_NAMES = [DEPLOY_FAST, DEPLOY_DEEP, ALIAS_FAST, "not-on-relay", ""]
_PATHS = ["/v1/responses", "/v1/chat/completions", "/v1/models", "/v1/other"]
_FAKE_FOREIGN_TOKEN = "zrt_" + "Q" * 43

_numbers = st.one_of(
    st.none(),
    st.integers(-5, 10**12),
    st.text(max_size=3),
    st.booleans(),
    st.floats(allow_nan=False, allow_infinity=False),
)


@st.composite
def _bodies(draw: st.DrawFn) -> bytes:
    body: dict[str, object] = {}
    if draw(st.booleans()):
        body["model"] = draw(st.sampled_from(_MODEL_NAMES))
    for name in ("max_output_tokens", "max_completion_tokens", "max_tokens"):
        if draw(st.booleans()):
            body[name] = draw(_numbers)
    if draw(st.booleans()):
        body["stream"] = draw(st.one_of(st.booleans(), st.none(), st.just("yes")))
    if draw(st.booleans()):
        body["n"] = draw(st.one_of(st.none(), st.integers(-1, 200), st.booleans()))
    if draw(st.booleans()):
        body["stream_options"] = draw(st.one_of(st.none(), st.just({}), st.just(3)))
    if draw(st.integers(0, 9)) == 0:
        return draw(st.binary(max_size=16))
    return json.dumps(body).encode()


_MUTATIONS = [
    "none",
    "token_foreign",
    "token_garbage",
    "token_missing",
    "token_revoked",
    "token_idle_expired",
    "token_hard_expired",
    "model_not_granted",
    "model_unknown",
    "route_other",
    "method_other",
]


@st.composite
def _mutated_requests(draw: st.DrawFn) -> tuple[str, str, float, RelayRequest, TokenTable]:
    """A live, allowed request with exactly one of token, expiry, model or route broken."""
    cfg = make_config()
    table = new_token_table(cfg.limits)
    issued = register_session(
        RegisterRequest("s-1", "codex", (DEPLOY_FAST,)), table, cfg, _START, counter_bytes()
    )
    assert isinstance(issued, IssuedToken)
    # Half the cases stay valid so the Forward side is exercised as much as the refusals.
    mutation = draw(st.one_of(st.just("none"), st.sampled_from(_MUTATIONS[1:])))
    path = draw(st.sampled_from(["/v1/responses", "/v1/chat/completions"]))
    body: dict[str, object] = {"model": draw(st.sampled_from([DEPLOY_FAST, ALIAS_FAST]))}
    if draw(st.booleans()):
        body["stream"] = draw(st.booleans())
    if draw(st.booleans()):
        body["max_output_tokens" if path == "/v1/responses" else "max_tokens"] = draw(
            st.integers(1, 10**6)
        )
    now = _START + draw(st.floats(0, cfg.limits.token_idle_s))
    token: str | None = issued.token
    method = "POST"
    if mutation == "token_foreign":
        token = _FAKE_FOREIGN_TOKEN
    elif mutation == "token_garbage":
        token = draw(st.text(max_size=50))
    elif mutation == "token_missing":
        token = None
    elif mutation == "token_revoked":
        table.revoke_session("s-1")
    elif mutation == "token_idle_expired":
        now = _START + cfg.limits.token_idle_s + draw(st.floats(0.001, 10**6))
    elif mutation == "token_hard_expired":
        # Steady use keeps the idle window open; the hard maximum still ends the token.
        step = cfg.limits.token_idle_s - 1
        used_at = _START
        while used_at < _START + cfg.limits.token_hard_max_s:
            used_at += step
            table.touch(issued.entry.token_hash, used_at)
        now = _START + cfg.limits.token_hard_max_s + draw(st.floats(0.001, step - 1))
    elif mutation == "model_not_granted":
        body["model"] = DEPLOY_DEEP
    elif mutation == "model_unknown":
        body["model"] = draw(st.text(max_size=12).filter(lambda name: name not in _MODEL_NAMES))
    elif mutation == "route_other":
        path = draw(st.sampled_from(["/v1/embeddings", "/v1/responses/", "/v1/files", "/"]))
    elif mutation == "method_other":
        method = draw(st.sampled_from(["GET", "PUT", "DELETE", "PATCH"]))
    headers = (("authorization", f"Bearer {token}"),) if token is not None else ()
    request = RelayRequest(method, path, headers, json.dumps(body).encode())
    return mutation, path, now, request, table


@settings(max_examples=300, deadline=None)
@given(case=_mutated_requests())
def test_forward_only_with_a_live_token_and_an_allowed_model(
    case: tuple[str, str, float, RelayRequest, TokenTable],
) -> None:
    mutation, _, now, request, table = case
    cfg = make_config()
    result = plan_request(request, table, new_limit_state(cfg.limits), cfg, now)
    event(f"{mutation} -> {type(result).__name__}")
    if mutation == "none":
        assert isinstance(result, Forward)
        assert result.model == DEPLOY_FAST
        assert json.loads(result.body)["model"] == DEPLOY_FAST
    else:
        assert isinstance(result, Refuse)


@settings(max_examples=300, deadline=None)
@given(
    requested=st.lists(st.sampled_from(_MODEL_NAMES), max_size=3),
    revoke=st.booleans(),
    token_choice=st.sampled_from(["issued", "issued", "issued", "foreign", "garbage", "none"]),
    path=st.sampled_from(_PATHS),
    method=st.sampled_from(["POST", "GET"]),
    elapsed=st.floats(0, 200_000),
    body=_bodies(),
)
def test_no_forward_from_arbitrary_input_without_a_live_token_and_allowed_model(
    requested: list[str],
    revoke: bool,
    token_choice: str,
    path: str,
    method: str,
    elapsed: float,
    body: bytes,
) -> None:
    cfg = make_config()
    table = new_token_table(cfg.limits)
    limits = new_limit_state(cfg.limits)
    issued = register_session(
        RegisterRequest("s-1", "codex", tuple(requested)), table, cfg, _START, counter_bytes()
    )
    token: str | None = {
        "issued": issued.token if isinstance(issued, IssuedToken) else None,
        "foreign": _FAKE_FOREIGN_TOKEN,
        "garbage": "zrt_short",
        "none": None,
    }[token_choice]
    if revoke:
        table.revoke_session("s-1")
    now = _START + elapsed
    before = table.lookup(token, now) if token is not None else None
    headers = (("authorization", f"Bearer {token}"),) if token is not None else ()
    result = plan_request(RelayRequest(method, path, headers, body), table, limits, cfg, now)
    live = isinstance(before, SessionEntry)
    model = resolve_model(_body_model(body), cfg)
    allowed = live and isinstance(before, SessionEntry) and model in before.models
    if not allowed:
        assert not isinstance(result, Forward)
    if isinstance(result, Forward):
        assert isinstance(before, SessionEntry)
        assert result.model in before.models
        assert json.loads(result.body)["model"] == result.model


def _body_model(body: bytes) -> object:
    try:
        parsed = json.loads(body)
    except ValueError:
        return None
    return parsed.get("model") if isinstance(parsed, dict) else None


_SESSIONS = 25
_ops = st.lists(
    st.one_of(
        st.tuples(
            st.just("request"),
            st.integers(0, _SESSIONS - 1),
            st.one_of(st.integers(0, 1000), st.integers(500_000, 3_000_000)),
            st.booleans(),
        ),
        st.tuples(
            st.just("request"),
            st.integers(0, 19),
            st.integers(1_000_000, 3_000_000),
            st.just(False),
        ),
        st.tuples(st.just("settle"), st.integers(0, 50), st.one_of(st.none(), st.floats(0, 3))),
        st.tuples(st.just("advance"), st.integers(1, 600)),
        st.tuples(st.just("register"), st.integers(0, _SESSIONS - 1)),
        st.tuples(st.just("revoke"), st.integers(0, _SESSIONS - 1)),
    ),
    min_size=5,
    max_size=60,
)
# A burst of large requests from many sessions so most sequences meet the relay-wide budget.
_burst = st.lists(
    st.tuples(
        st.just("request"), st.integers(0, 19), st.integers(2_000_000, 3_000_000), st.just(False)
    ),
    min_size=3,
    max_size=8,
)


def _seed_sessions(
    table: TokenTable, cfg: CoreConfig, now: float, rng: Callable[[int], bytes]
) -> dict[int, str]:
    tokens: dict[int, str] = {}
    for index in range(_SESSIONS):
        issued = register_session(
            RegisterRequest(f"s-{index}", "codex", (DEPLOY_FAST,)), table, cfg, now, rng
        )
        if isinstance(issued, IssuedToken):
            tokens[index] = issued.token
    return tokens


def _padded_request(token: str, pad: int, stream: bool) -> RelayRequest:
    raw = (
        b'{"model":"deploy-fast","stream":'
        + (b"true" if stream else b"false")
        + b',"input":"'
        + b"x" * pad
        + b'"}'
    )
    return RelayRequest("POST", "/v1/responses", (("authorization", f"Bearer {token}"),), raw)


@settings(max_examples=150, deadline=None)
@given(burst=_burst, ops=_ops)
def test_relay_wide_budget_and_session_cap_hold_over_any_sequence(
    burst: list[tuple[object, ...]],
    ops: list[tuple[object, ...]],
) -> None:
    cfg = make_config()
    budget = cfg.limits.relay_tokens_per_day
    table = new_token_table(cfg.limits)
    limits = new_limit_state(cfg.limits)
    rng = counter_bytes()
    now = _START
    tokens = _seed_sessions(table, cfg, now, rng)
    assert table.live_count(now) == cfg.limits.max_live_sessions
    open_reservations: list[Reservation] = []
    overspent = False
    for op in [*burst, *ops]:
        kind = op[0]
        if kind == "request":
            token = tokens.get(int(str(op[1])))
            if token is None:
                continue
            committed = limits.relay_committed(now)
            result = plan_request(
                _padded_request(token, int(str(op[2])), op[3] is True), table, limits, cfg, now
            )
            if isinstance(result, Forward):
                event("forward")
                # A reservation is only granted when it fits under the budget.
                assert committed + result.reservation.tokens <= budget
                open_reservations.append(result.reservation)
            else:
                assert isinstance(result, Refuse)
                event(result.code.value)
        elif kind == "settle":
            if open_reservations:
                reservation = open_reservations.pop(int(str(op[1])) % len(open_reservations))
                fraction = op[2]
                usage = None
                if fraction is not None:
                    usage = int(reservation.tokens * float(str(fraction)))
                    overspent = overspent or usage > reservation.tokens
                limits.settle(reservation, usage, now)
        elif kind == "advance":
            now += int(str(op[1]))
        elif kind == "register":
            index = int(str(op[1]))
            issued = register_session(
                RegisterRequest(f"s-{index}", "codex", (DEPLOY_FAST,)), table, cfg, now, rng
            )
            if isinstance(issued, IssuedToken):
                tokens[index] = issued.token
        else:
            table.revoke_session(f"s-{op[1]}")
        if not overspent:
            assert limits.relay_committed(now) <= budget
        assert table.live_count(now) <= cfg.limits.max_live_sessions


def test_relay_budget_is_reached_by_many_sessions_and_then_holds() -> None:
    cfg = make_config()
    table = new_token_table(cfg.limits)
    limits = new_limit_state(cfg.limits)
    tokens = _seed_sessions(table, cfg, _START, counter_bytes())
    codes: list[str] = []
    for index in range(10):
        token = tokens[index]
        result = plan_request(_padded_request(token, 3_000_000, False), table, limits, cfg, _START)
        codes.append("forward" if isinstance(result, Forward) else str(result.code))
        assert limits.relay_committed(_START) <= cfg.limits.relay_tokens_per_day
    assert codes[:4] == ["forward"] * 4
    assert set(codes[4:]) == {"relay_budget_reached"}


def test_property_generators_reach_both_answers() -> None:
    seen: set[str] = set()

    @settings(max_examples=200, database=None, derandomize=True)
    @given(case=_mutated_requests())
    def collect(case: tuple[str, str, float, RelayRequest, TokenTable]) -> None:
        mutation, _, now, request, table = case
        cfg = make_config()
        result = plan_request(request, table, new_limit_state(cfg.limits), cfg, now)
        seen.add(f"{mutation}:{type(result).__name__}")

    collect()
    assert "none:Forward" in seen
    assert {entry.split(":")[0] for entry in seen} == set(_MUTATIONS)


@settings(max_examples=400, deadline=None)
@given(path=st.sampled_from(["/v1/responses", "/v1/chat/completions"]), body=_bodies())
def test_forward_bodies_never_ask_above_the_output_cap(path: str, body: bytes) -> None:
    cfg = make_config()
    table = new_token_table(cfg.limits)
    limits = new_limit_state(cfg.limits)
    issued = register_session(
        RegisterRequest("s-1", "codex", (DEPLOY_FAST, DEPLOY_DEEP)),
        table,
        cfg,
        _START,
        counter_bytes(),
    )
    assert isinstance(issued, IssuedToken)
    request = RelayRequest("POST", path, (("authorization", f"Bearer {issued.token}"),), body)
    result = plan_request(request, table, limits, cfg, _START)
    if not isinstance(result, Forward):
        return
    sent = json.loads(result.body)
    cap = cfg.limits.max_output_tokens
    if path == "/v1/responses":
        assert 0 < sent["max_output_tokens"] <= cap
    else:
        assert 0 < sent["max_completion_tokens"] <= cap
        assert "max_tokens" not in sent
        assert sent.get("n") in (None, 1)
        if sent.get("stream") is True:
            assert sent["stream_options"]["include_usage"] is True
