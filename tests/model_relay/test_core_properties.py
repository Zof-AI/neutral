from __future__ import annotations

import json

from hypothesis import given, settings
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
from zof_neutral.model_relay.tokens import IssuedToken, SessionEntry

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
        body["stream_options"] = draw(st.one_of(st.none(), st.just({}), st.just(3)))
    if draw(st.integers(0, 9)) == 0:
        return draw(st.binary(max_size=16))
    return json.dumps(body).encode()


@settings(max_examples=300, deadline=None)
@given(
    requested=st.lists(st.sampled_from(_MODEL_NAMES), max_size=3),
    revoke=st.booleans(),
    token_choice=st.sampled_from(["issued", "foreign", "garbage", "none"]),
    path=st.sampled_from(_PATHS),
    method=st.sampled_from(["POST", "GET"]),
    elapsed=st.floats(0, 200_000),
    body=_bodies(),
)
def test_forward_only_with_a_live_token_and_an_allowed_model(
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

    if isinstance(result, Forward):
        assert isinstance(before, SessionEntry)
        sent_model = json.loads(body)["model"]
        assert resolve_model(sent_model, cfg) in before.models
        assert result.model in before.models
        assert json.loads(result.body)["model"] == result.model


_ops = st.lists(
    st.one_of(
        st.tuples(st.just("register"), st.integers(0, 24)),
        st.tuples(
            st.just("request"), st.integers(0, 24), st.integers(0, 3_000_000), st.booleans()
        ),
        st.tuples(st.just("settle"), st.integers(0, 50), st.one_of(st.none(), st.floats(0, 1))),
        st.tuples(st.just("advance"), st.integers(1, 4000)),
        st.tuples(st.just("revoke"), st.integers(0, 24)),
    ),
    max_size=60,
)


@settings(max_examples=150, deadline=None)
@given(ops=_ops)
def test_relay_wide_budget_and_session_cap_hold_over_any_sequence(
    ops: list[tuple[object, ...]],
) -> None:
    cfg = make_config()
    table = new_token_table(cfg.limits)
    limits = new_limit_state(cfg.limits)
    rng = counter_bytes()
    tokens: dict[int, str] = {}
    open_reservations: list[Reservation] = []
    now = _START
    for op in ops:
        kind = op[0]
        if kind == "register":
            index = int(str(op[1]))
            issued = register_session(
                RegisterRequest(f"s-{index}", "codex", (DEPLOY_FAST,)), table, cfg, now, rng
            )
            if isinstance(issued, IssuedToken):
                tokens[index] = issued.token
        elif kind == "request":
            index, pad, stream = int(str(op[1])), int(str(op[2])), op[3] is True
            token = tokens.get(index)
            if token is None:
                continue
            raw = (
                b'{"model":"deploy-fast","stream":'
                + (b"true" if stream else b"false")
                + b',"input":"'
                + b"x" * pad
                + b'"}'
            )
            request = RelayRequest(
                "POST", "/v1/responses", (("authorization", f"Bearer {token}"),), raw
            )
            result = plan_request(request, table, limits, cfg, now)
            if isinstance(result, Forward):
                open_reservations.append(result.reservation)
            else:
                assert isinstance(result, Refuse)
        elif kind == "settle":
            if open_reservations:
                reservation = open_reservations.pop(int(str(op[1])) % len(open_reservations))
                fraction = op[2]
                usage = (
                    None if fraction is None else int(reservation.tokens * float(str(fraction)))
                )
                limits.settle(reservation, usage, now)
        elif kind == "advance":
            now += int(str(op[1]))
        else:
            table.revoke_session(f"s-{op[1]}")
        assert limits.relay_committed(now) <= cfg.limits.relay_tokens_per_day
        assert table.live_count(now) <= cfg.limits.max_live_sessions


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
        if sent.get("stream") is True:
            assert sent["stream_options"]["include_usage"] is True
