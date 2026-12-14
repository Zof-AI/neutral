from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any

import pytest

from tests.model_relay.conftest import (
    UPSTREAM_HOST,
    FakeCredential,
    FakeUpstream,
    RunningRelay,
    fake_jwt,
    json_handler,
)
from zof_neutral.model_relay import server

pytestmark = pytest.mark.posix_only

type RelayFactory = Callable[..., Awaitable[RunningRelay]]

_UNKNOWN_TOKEN = "zrt_" + "A" * 43


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _refusal(running: RelayFactory, case: str) -> tuple[int, str, str | None]:
    relay = await running(
        max_body_bytes=2048,
        session_requests_per_minute=2,
        session_tokens_per_day=2500,
        max_output_tokens=2000,
    )
    token = await relay.register("s-1", ["gpt-main"])
    body: dict[str, object] = {"model": "gpt-main", "input": "hi"}
    headers = _auth(token)
    method, path, content = "POST", "/v1/responses", json.dumps(body).encode()
    if case == "route_not_allowed":
        method, path = "GET", "/v1/files"
    elif case == "upgrade":
        headers = {**headers, "Upgrade": "websocket", "Connection": "Upgrade"}
    elif case == "relay_token_missing":
        headers = {}
    elif case == "relay_token_malformed":
        headers = _auth("not-a-relay-token")
    elif case == "relay_token_unknown":
        headers = _auth(_UNKNOWN_TOKEN)
    elif case == "relay_token_revoked":
        await relay.control.delete("/sessions/s-1")
    elif case == "relay_token_expired":
        relay.clock.now += 7201
    elif case == "model_not_allowed":
        content = json.dumps({"model": "gpt-other", "input": "hi"}).encode()
    elif case == "body_too_large":
        content = json.dumps({"model": "gpt-main", "input": "x" * 4096}).encode()
    elif case == "body_invalid":
        content = b"{not json"
    elif case == "relay_rate_limited":
        for _ in range(2):
            await relay.data.post(path, headers=headers, content=content)
    elif case == "session_budget_reached":
        # About 510 input tokens plus the 2000 output cap passes the 2500 session budget.
        content = json.dumps({"model": "gpt-main", "input": "x" * 1500}).encode()
    response = await relay.data.request(method, path, headers=headers, content=content)
    return (
        response.status_code,
        response.json()["error"]["code"],
        response.headers.get("retry-after"),
    )


@pytest.mark.parametrize(
    ("case", "status", "code", "retry_after"),
    [
        ("route_not_allowed", 404, "route_not_allowed", False),
        ("upgrade", 404, "route_not_allowed", False),
        ("relay_token_missing", 401, "relay_token_missing", False),
        ("relay_token_malformed", 401, "relay_token_malformed", False),
        ("relay_token_unknown", 401, "relay_token_unknown", False),
        ("relay_token_revoked", 401, "relay_token_revoked", False),
        ("relay_token_expired", 401, "relay_token_expired", False),
        ("model_not_allowed", 403, "model_not_allowed", False),
        ("body_too_large", 413, "body_too_large", False),
        ("body_invalid", 400, "body_invalid", False),
        ("relay_rate_limited", 429, "relay_rate_limited", True),
        ("session_budget_reached", 429, "session_budget_reached", True),
    ],
)
async def test_each_refusal_answers_its_status_code_and_retry_after(
    relay_factory: RelayFactory,
    upstream: FakeUpstream,
    case: str,
    status: int,
    code: str,
    retry_after: bool,
) -> None:
    seen_status, seen_code, seen_retry = await _refusal(relay_factory, case)

    assert (seen_status, seen_code) == (status, code)
    assert (seen_retry is not None) is retry_after
    if seen_retry is not None:
        assert int(seen_retry) > 0
    if case != "relay_rate_limited":
        assert upstream.calls == []


async def test_models_lists_only_the_sessions_models(relay_factory: RelayFactory) -> None:
    running = await relay_factory()
    token = await running.register("s-1", ["zof-fast"])

    response = await running.data.get("/v1/models", headers=_auth(token))

    assert response.status_code == 200
    assert [item["id"] for item in response.json()["data"]] == ["gpt-main", "zof-fast"]


async def test_client_auth_cookie_and_hop_headers_never_reach_upstream(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    credential = FakeCredential([fake_jwt("real")])
    running = await relay_factory(credential=credential)
    token = await running.register()

    response = await running.data.post(
        "/v1/responses?api-version=preview",
        headers={
            "Authorization": f"Bearer {token}",
            "api-key": token,
            "Cookie": "session=abc",
            "Proxy-Authorization": "Basic Zm9vOmJhcg==",
            "Keep-Alive": "timeout=5",
            "TE": "trailers",
            "Trailer": "X-Thing",
            "X-Forwarded-Host": "evil.example.com",
            "Host": "evil.example.com",
            "Accept": "application/json",
        },
        json={"model": "zof-fast", "input": "hi"},
    )

    assert response.status_code == 200
    (call,) = upstream.calls
    assert call.method == "POST"
    assert call.path == "/openai/v1/responses"
    assert call.query == b""
    assert call.headers["host"] == UPSTREAM_HOST
    assert call.headers["authorization"] == f"Bearer {fake_jwt('real')}"
    for name in (
        "api-key",
        "cookie",
        "proxy-authorization",
        "keep-alive",
        "te",
        "trailer",
        "x-forwarded-host",
    ):
        assert name not in call.headers
    assert token not in json.dumps(call.headers)
    assert json.loads(call.body)["model"] == "gpt-main"
    assert json.loads(call.body)["max_output_tokens"] == 32_768


async def test_api_key_upstream_auth_uses_the_api_key_header(
    socket_dir: Path, upstream: FakeUpstream
) -> None:
    from dataclasses import replace

    from tests.model_relay.conftest import relay_config, start_relay
    from zof_neutral.model_relay.config import UpstreamConfig

    base = relay_config(socket_dir)
    config = replace(base, upstream=UpstreamConfig(base.upstream.base_url, "api-key"))
    key = "sk-test-NOTREALabcdefghijklmnopqrstuvwxyz0123"
    running = await start_relay(config, FakeCredential([key]), upstream_port=upstream.port)
    try:
        token = await running.register()
        await running.data.post(
            "/v1/chat/completions",
            headers=_auth(token),
            json={"model": "gpt-main", "messages": []},
        )
    finally:
        await running.stop()

    (call,) = upstream.calls
    assert call.path == "/openai/v1/chat/completions"
    assert call.headers["api-key"] == key
    assert "authorization" not in call.headers


async def test_absolute_form_target_cannot_pick_the_upstream(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    running = await relay_factory()
    token = await running.register()
    body = json.dumps({"model": "gpt-main", "input": "hi"}).encode()
    reader, writer = await asyncio.open_unix_connection(str(running.config.sockets.data))
    writer.write(
        b"POST http://evil.example.com/v1/responses HTTP/1.1\r\n"
        b"Host: evil.example.com\r\n"
        + f"Authorization: Bearer {token}\r\nContent-Length: {len(body)}\r\n".encode()
        + b"Connection: close\r\n\r\n"
        + body
    )
    await writer.drain()
    reply = await reader.read()
    writer.close()

    # Either refused as an unknown route or sent to the configured URL; never to the client's.
    assert reply.startswith(b"HTTP/1.1 404")
    assert upstream.calls == []


async def test_relay_budget_holds_against_many_sessions(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    budget = 3_000
    running = await relay_factory(
        relay_tokens_per_day=budget, max_output_tokens=100, max_live_sessions=20
    )
    # Upstream reports more than reserved would never pass the check; report the cap exactly.
    upstream.handler = json_handler(200, {"usage": {"total_tokens": 100}})
    tokens: list[str] = []
    refused_sessions = 0
    for index in range(25):
        response = await running.control.post(
            "/sessions",
            json={"session_id": f"s-{index}", "harness": "codex", "models": ["gpt-main"]},
        )
        if response.status_code == 429:
            assert response.json()["error"]["code"] == "relay_sessions_full"
            refused_sessions += 1
        else:
            tokens.append(response.json()["token"])
    codes: list[str] = []
    for round_ in range(3):
        for token in tokens:
            response = await running.data.post(
                "/v1/responses",
                headers=_auth(token),
                json={"model": "gpt-main", "input": f"round {round_}"},
            )
            if response.status_code != 200:
                codes.append(response.json()["error"]["code"])

    assert refused_sessions == 5
    assert codes and set(codes) == {"relay_budget_reached"}
    assert running.relay.limits.relay_committed(running.clock.now) <= budget
    assert len(upstream.calls) * 100 <= budget


async def test_one_log_line_per_request_with_only_allowed_fields(
    relay_factory: RelayFactory, caplog: pytest.LogCaptureFixture
) -> None:
    key = fake_jwt("real")
    running = await relay_factory(credential=FakeCredential([key]))
    token = await running.register("s-log")
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="zof_neutral.model_relay"):
        ok = await running.data.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {token}", "api-key": token},
            json={"model": "gpt-main", "input": f"secret prompt {token} {key}"},
        )
        refused = await running.data.post(
            "/v1/responses",
            headers={"Authorization": f"Bearer {_UNKNOWN_TOKEN}"},
            json={"model": "gpt-main", "input": "hi"},
        )

    assert ok.status_code == 200 and refused.status_code == 401
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("relay_request")]
    assert len(lines) == 2
    fields = [dict(item.split("=", 1) for item in line.split()[1:]) for line in lines]
    expected = {
        "token_id",
        "session_id",
        "harness",
        "model",
        "route",
        "status",
        "latency_ms",
        "usage",
        "code",
    }
    assert all(set(item) == expected for item in fields)
    assert fields[0]["session_id"] == "s-log"
    assert fields[0]["model"] == "gpt-main"
    assert fields[0]["usage"] == "7"
    assert fields[0]["status"] == "200"
    assert fields[1]["code"] == "relay_token_unknown"
    text = caplog.text
    assert "zrt_" not in text
    assert "Bearer" not in text
    assert key not in text
    assert "secret prompt" not in text
    assert re.search(r"eyJ[\w-]+\.[\w-]+\.[\w-]+", text) is None


async def test_non_ascii_client_header_is_dropped_not_a_500(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    running = await relay_factory()
    token = await running.register()

    response = await running.data.post(
        "/v1/responses",
        headers=[
            (b"authorization", f"Bearer {token}".encode()),
            (b"user-agent", "caf\xe9".encode("latin-1")),
        ],
        json={"model": "gpt-main", "input": "hi"},
    )

    assert response.status_code == 200
    (call,) = upstream.calls
    assert "caf" not in call.headers.get("user-agent", "")


async def test_unexpected_error_before_the_answer_is_a_coded_refusal(
    relay_factory: RelayFactory, upstream: FakeUpstream, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = await relay_factory()
    token = await running.register()

    def broken(*_: object) -> None:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(server, "plan_request", broken)
    response = await running.data.post(
        "/v1/responses", headers=_auth(token), json={"model": "gpt-main", "input": "hi"}
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"
    assert upstream.calls == []


class _BrokenCredential(FakeCredential):
    async def current(self) -> str:
        raise RuntimeError("unexpected")

    async def is_ready(self) -> bool:
        raise RuntimeError("unexpected")


async def test_unexpected_credential_error_is_coded_and_keeps_the_reservation(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    running = await relay_factory(credential=_BrokenCredential())
    token = await running.register()
    body = {"model": "gpt-main", "input": "hi"}

    response = await running.data.post("/v1/responses", headers=_auth(token), json=body)
    health = await running.control.get("/health")

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_unavailable"
    assert upstream.calls == []
    reserved = math.ceil(len(json.dumps(body, separators=(",", ":"))) / 3) + 32_768
    assert running.relay.limits.relay_committed(running.clock.now) == reserved
    assert health.status_code == 200
    assert health.json() == {"ok": False, "credential": "unavailable"}


async def test_client_gone_before_the_body_is_complete_is_not_forwarded(
    relay_factory: RelayFactory, upstream: FakeUpstream
) -> None:
    running = await relay_factory()
    token = await running.register()
    messages: list[MutableMapping[str, Any]] = [
        {
            "type": "http.request",
            "body": json.dumps({"model": "gpt-main", "input": "hi"}).encode(),
            "more_body": True,
        },
        {"type": "http.disconnect"},
    ]
    sent: list[MutableMapping[str, Any]] = []

    async def receive() -> MutableMapping[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/v1/responses",
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    }
    await running.relay.data_app(scope, receive, send)

    assert upstream.calls == []
    assert running.relay.limits.relay_committed(running.clock.now) == 0
