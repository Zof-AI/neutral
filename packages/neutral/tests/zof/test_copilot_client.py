import asyncio
import json
import logging
import traceback
from dataclasses import replace
from functools import partial
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest

from zof_neutral.server import zof_instance_credential as instance
from zof_neutral.server import zof_repository_binding as binding
from zof_neutral.zof import copilot_client as copilot

SETTINGS = copilot.ZofCopilotSettings("https://copilot.example.test")
_real_lookup_from_env = binding.lookup_from_env
CONTROL_PLANE = "https://cp.example.test"
CREDENTIAL = "zni_" + "a1B-" * 10 + "c3D"
TURN = {
    "conversation_id": "neutral:abc",
    "actor_id": "user-1",
    "message": "hello",
    "context": {"source": "zof-neutral"},
}
SSE = {"content-type": "text/event-stream; charset=utf-8"}
NOT_CONFIGURED = "Zof isn't set up on this server yet."
NOT_BOUND = (
    "This workspace isn't connected to Zof yet. "
    "A workspace admin can connect it in the Zof Console."
)
UNAUTHORIZED = (
    "Zof couldn't sign in to the Zof service. "
    "An admin needs to check this server's Zof connection."
)
UNAVAILABLE = "Zof is unavailable right now. Try again in a minute."


def minted(token: str, *, audience: str = "zof-copilot", expires_in: int = 600) -> dict:
    return {
        "schema_version": 1,
        "token": token,
        "token_type": "Bearer",
        "audience": audience,
        "expires_at": "2026-12-12T00:10:00Z",
        "expires_in": expires_in,
        "jti": "fixture-jti",
        "kid": "fixture-kid",
    }


@pytest.fixture(autouse=True)
def control_plane(monkeypatch):
    """A Control Plane that mints fixture-token-1, fixture-token-2, ... unless told otherwise."""
    copilot.clear_token_cache()
    instance.configure(None)
    monkeypatch.setattr(copilot, "_warned_off", False)
    mints: list[httpx.Request] = []
    answers: list[httpx.Response | Exception] = []

    def handler(request):
        mints.append(request)
        if answers:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return httpx.Response(201, json=minted(f"fixture-token-{len(mints)}"))

    async def lookup():
        return binding.ControlPlaneRepositories(
            CONTROL_PLANE, CREDENTIAL, transport=httpx.MockTransport(handler)
        )

    monkeypatch.setattr(binding, "lookup_from_env", lookup)
    yield SimpleNamespace(mints=mints, answers=answers)
    copilot.clear_token_cache()


@pytest.fixture
def serve(monkeypatch):
    client = httpx.AsyncClient

    def install(handler):
        monkeypatch.setattr(
            httpx, "AsyncClient", partial(client, transport=httpx.MockTransport(handler))
        )

    return install


@pytest.fixture
def copilot_env(monkeypatch):
    for name in (
        "ZOF_CONTROL_PLANE_TOKEN",
        "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL",
        "ZOF_COPILOT_SERVICE_TOKEN",
        "ZOF_TENANT_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ZOF_COPILOT_URL", SETTINGS.url)
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", CONTROL_PLANE)
    return monkeypatch


def test_load_settings_none_when_url_unset(copilot_env):
    copilot_env.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", CREDENTIAL)
    copilot_env.delenv("ZOF_COPILOT_URL")
    assert copilot.load_settings() is None
    copilot_env.setenv("ZOF_COPILOT_URL", SETTINGS.url)
    assert copilot.load_settings() == SETTINGS
    assert SETTINGS.url not in repr(SETTINGS)


def test_load_settings_needs_no_tenant_or_shared_token(copilot_env):
    copilot_env.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", CREDENTIAL)
    assert copilot.load_settings() == SETTINGS


def test_no_instance_credential_turns_copilot_off(copilot_env, caplog):
    caplog.set_level(logging.WARNING)
    assert copilot.load_settings() is None
    # The shared Control Plane bearer never gets workspace tokens, so it doesn't count.
    copilot_env.setenv("ZOF_CONTROL_PLANE_TOKEN", "shared-fixture-value")
    copilot_env.setenv("ZOF_COPILOT_SERVICE_TOKEN", "legacy-fixture-value")
    assert copilot.load_settings() is None
    copilot_env.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", "zni_not-a-credential")
    assert copilot.load_settings() is None
    assert "ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL" in caplog.text
    assert "zni_not" not in caplog.text and "shared-fixture-value" not in caplog.text


async def test_no_control_plane_url_answers_not_configured(copilot_env, serve):
    # A credential without a Control Plane to mint from is a setup gap, reported per turn.
    copilot_env.setenv("ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL", CREDENTIAL)
    copilot_env.delenv("ZOF_CONTROL_PLANE_URL")
    copilot_env.setattr(binding, "lookup_from_env", _real_lookup_from_env)
    settings = copilot.load_settings()
    assert settings == SETTINGS
    serve(lambda request: pytest.fail("sent a request without a Control Plane"))
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(settings, **TURN)
    assert (caught.value.kind, caught.value.user_message) == ("not_configured", NOT_CONFIGURED)


def test_stored_instance_credential_turns_copilot_on(copilot_env, monkeypatch):
    monkeypatch.setattr(instance, "_state", instance._Stored(CREDENTIAL))
    assert copilot.load_settings() == SETTINGS


def test_trim_message_marks_trim():
    assert copilot.trim_message("short text") == "short text"
    message = "á" * 9000
    trimmed = copilot.trim_message(message)
    prefix, note = trimmed.split("\n")
    assert len(trimmed) == 8000
    assert (
        note == f"[Trimmed: {len(message) - len(prefix)} characters left out to fit Zof's limit.]"
    )


async def test_headers_and_body_and_sync_answer(serve, control_plane):
    captured = []

    def handler(request):
        captured.append(request)
        return httpx.Response(
            200, json={"content": "Hello", "toolCalls": [], "messageId": "sample"}
        )

    serve(handler)
    for _ in range(2):
        assert await copilot.chat_sync(SETTINGS, **TURN) == "Hello"
    for request in captured:
        assert request.method == "POST"
        assert str(request.url) == SETTINGS.url + "/api/v1/chat/sync"
        assert json.loads(request.content) == {
            "conversationId": "neutral:abc",
            "message": "hello",
            "context": TURN["context"],
        }
        assert request.headers["authorization"] == "Bearer fixture-token-1"
        assert request.headers["x-zof-service"] == "neutral"
        assert UUID(hex=request.headers["x-zof-correlation-id"]).version == 4
        for header in (
            "x-zof-service-token",
            "x-zof-tenant-id",
            "x-zof-actor-id",
            "x-zof-actor-role",
            "x-zof-permissions",
        ):
            assert header not in request.headers
    assert (
        captured[0].headers["x-zof-correlation-id"] != captured[1].headers["x-zof-correlation-id"]
    )


@pytest.mark.parametrize(
    ("status", "body", "kind", "message"),
    [
        (401, {"code": "invalid_token"}, "unauthorized", UNAUTHORIZED),
        (403, {"code": "service_mismatch"}, "unavailable", UNAVAILABLE),
        (404, {"code": "conversation_not_found"}, "unavailable", UNAVAILABLE),
        (503, {"code": "not_configured"}, "not_configured", NOT_CONFIGURED),
        (503, {"code": "unavailable"}, "unavailable", UNAVAILABLE),
        (500, {}, "unavailable", UNAVAILABLE),
        (502, {}, "unavailable", UNAVAILABLE),
        (200, {"answer": "wrong wire field"}, "unavailable", UNAVAILABLE),
    ],
)
async def test_status_mapping(serve, status, body, kind, message):
    serve(lambda request: httpx.Response(status, json=body))
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert (caught.value.kind, caught.value.user_message, str(caught.value)) == (
        kind,
        message,
        message,
    )


async def test_token_minted_for_the_current_workspace_with_the_copilot_audience(
    serve, control_plane
):
    from zof_neutral.db.db_models import workspace_scope

    serve(lambda request: httpx.Response(200, json={"content": "ok"}))
    with workspace_scope(17):
        assert await copilot.chat_sync(SETTINGS, **TURN) == "ok"
    [mint] = control_plane.mints
    assert mint.method == "POST"
    assert str(mint.url) == CONTROL_PLANE + "/internal/neutral/workspaces/17/tokens"
    assert mint.headers["authorization"] == f"Bearer {CREDENTIAL}"
    assert json.loads(mint.content) == {"audience": "zof-copilot", "neutral_user_id": "user-1"}


async def test_token_cached_per_workspace_and_refreshed_before_expiry(
    serve, control_plane, monkeypatch
):
    from zof_neutral.db.db_models import workspace_scope

    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"content": "ok"})

    serve(handler)
    now = [1000.0]
    monkeypatch.setattr(copilot.time, "monotonic", lambda: now[0])
    await copilot.chat_sync(SETTINGS, **TURN)
    now[0] += 600 - 61  # still more than a minute left
    await copilot.chat_sync(SETTINGS, **TURN)
    with workspace_scope(5):
        await copilot.chat_sync(SETTINGS, **TURN)
    now[0] += 2  # within a minute of expiry
    await copilot.chat_sync(SETTINGS, **TURN)
    assert seen == [
        "Bearer fixture-token-1",
        "Bearer fixture-token-1",
        "Bearer fixture-token-2",
        "Bearer fixture-token-3",
    ]
    assert len(control_plane.mints) == 3


async def test_each_person_gets_their_own_token(serve, control_plane):
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(200, json={"content": "ok"})

    serve(handler)
    await copilot.chat_sync(SETTINGS, **TURN)
    await copilot.chat_sync(SETTINGS, **{**TURN, "actor_id": "user-2"})
    await copilot.chat_sync(SETTINGS, **TURN)
    assert seen == ["Bearer fixture-token-1", "Bearer fixture-token-2", "Bearer fixture-token-1"]
    assert [json.loads(m.content)["neutral_user_id"] for m in control_plane.mints] == [
        "user-1",
        "user-2",
    ]


async def test_expired_token_minted_again_and_retried_once(serve, control_plane):
    seen = []

    def handler(request):
        seen.append(request.headers["authorization"])
        if len(seen) == 1:
            return httpx.Response(401, json={"code": "invalid_token"})
        return httpx.Response(200, json={"content": "ok"})

    serve(handler)
    assert await copilot.chat_sync(SETTINGS, **TURN) == "ok"
    assert seen == ["Bearer fixture-token-1", "Bearer fixture-token-2"]


async def test_second_refusal_is_unauthorized(serve, control_plane):
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(401, json={"code": "invalid_token"})

    serve(handler)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert (caught.value.kind, caught.value.user_message) == ("unauthorized", UNAUTHORIZED)
    assert len(calls) == 2 and len(control_plane.mints) == 2


@pytest.mark.parametrize(
    ("answer", "kind", "message"),
    [
        (httpx.Response(404, json={"code": "workspace_not_bound"}), "not_bound", NOT_BOUND),
        (
            httpx.Response(403, json={"code": "instance_credential_required"}),
            "unauthorized",
            UNAUTHORIZED,
        ),
        (httpx.Response(401, json={"code": "unauthorized"}), "unauthorized", UNAUTHORIZED),
        (httpx.Response(422, json={"code": "invalid_request"}), "unavailable", UNAVAILABLE),
        (
            httpx.Response(503, json={"code": "not_configured"}, headers={"Retry-After": "30"}),
            "unavailable",
            UNAVAILABLE,
        ),
        (httpx.Response(429, json={}), "unavailable", UNAVAILABLE),
        (httpx.Response(500, text="upstream-private"), "unavailable", UNAVAILABLE),
        (
            httpx.Response(201, json=minted("fixture", audience="zof-console-mcp")),
            "unavailable",
            UNAVAILABLE,
        ),
        (httpx.Response(201, json=minted("fixture", expires_in=0)), "unavailable", UNAVAILABLE),
        (httpx.Response(201, json=minted("bad\nvalue")), "unavailable", UNAVAILABLE),
        (
            httpx.Response(201, json={**minted("fixture"), "token_type": "Basic"}),
            "unavailable",
            UNAVAILABLE,
        ),
        (httpx.ConnectError("upstream-private"), "unavailable", UNAVAILABLE),
    ],
)
async def test_control_plane_refusal_is_a_handled_error(
    serve, control_plane, answer, kind, message
):
    control_plane.answers.append(answer)
    serve(lambda request: pytest.fail("called Copilot without a token"))
    for call in (
        lambda: copilot.chat_sync(SETTINGS, **TURN),
        lambda: anext(copilot.stream_chat(SETTINGS, **TURN)),
    ):
        control_plane.answers[:] = [answer]
        copilot.clear_token_cache()
        with pytest.raises(copilot.ZofCopilotError) as caught:
            await call()
        assert (caught.value.kind, caught.value.user_message) == (kind, message)
        assert "upstream-private" not in "".join(traceback.format_exception(caught.value))


async def test_no_control_plane_connection_sends_nothing(serve, monkeypatch):
    async def unconfigured():
        return binding.FixedRepositories(None, binding.CouldntCheck("not_configured"))

    monkeypatch.setattr(binding, "lookup_from_env", unconfigured)
    serve(lambda request: pytest.fail("sent a request without a Control Plane connection"))
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert (caught.value.kind, caught.value.user_message) == ("not_configured", NOT_CONFIGURED)


async def test_token_never_logged_or_in_errors(serve, control_plane, caplog):
    caplog.set_level(logging.DEBUG)
    serve(lambda request: httpx.Response(401, json={"code": "invalid_token"}))
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    rendered = "".join(traceback.format_exception(caught.value))
    for value in ("fixture-token-1", "fixture-token-2", CREDENTIAL):
        assert value not in caplog.text and value not in rendered


@pytest.mark.parametrize(
    "settings",
    [
        replace(SETTINGS, url="http://copilot.example.test"),
        replace(SETTINGS, url="https://user:private@copilot.example.test"),
        replace(SETTINGS, url=SETTINGS.url + "?key=private"),
        replace(SETTINGS, url=SETTINGS.url + "#private"),
    ],
)
async def test_bad_settings_send_nothing(serve, control_plane, settings):
    serve(lambda request: pytest.fail("sent a request with invalid settings"))
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(settings, **TURN)
    assert (caught.value.kind, caught.value.user_message) == ("not_configured", NOT_CONFIGURED)
    assert not control_plane.mints


async def test_no_forwarding_token_on_redirect(serve):
    calls = []

    def redirect(request):
        calls.append(request.url)
        return httpx.Response(307, headers={"location": "https://second.example.test/other"})

    serve(redirect)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert len(calls) == 1
    assert caught.value.kind == "unavailable"


async def test_connection_error_is_safe(serve):
    def fail(request):
        raise httpx.ConnectError("upstream-private", request=request)

    serve(fail)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert (caught.value.kind, caught.value.user_message) == ("unavailable", UNAVAILABLE)
    assert "upstream-private" not in "".join(traceback.format_exception(caught.value))


def test_advisory_notice():
    assert copilot.ADVISORY_NOTICE == "_This is advice from Zof, not a recorded test result._"


async def test_stream_chat_yields_deltas(serve):
    def handler(request):
        assert request.url.path == "/api/v1/chat"
        assert request.headers["accept"] == "text/event-stream"
        return httpx.Response(
            200,
            headers=SSE,
            content=(
                ': heartbeat\r\n\r\nid: 1\r\nevent: token\r\ndata: {"text":"Hel"}\r\n\r\n'
                'event: tool_call_result\ndata: {"output":"not answer text"}\n\n'
                'event: token\ndata: {"text":"lo"}\n\n'
                'event: message_complete\ndata: {"fullText":"Hello"}\n\n'
                "event: done\ndata: {}\n\n"
            ),
        )

    serve(handler)
    assert [delta async for delta in copilot.stream_chat(SETTINGS, **TURN)] == ["Hel", "lo"]


@pytest.mark.parametrize("ending", ["disconnect", "eof", "error", "bad-token"])
async def test_stream_chat_midstream_disconnect_raises_unavailable(serve, ending):
    async def chunks():
        yield b'event: token\ndata: {"text":"Hel"}\n\n'
        if ending == "disconnect":
            raise httpx.ReadError("upstream-private")
        if ending == "error":
            yield b'event: error\ndata: {"message":"upstream-private"}\n\n'
            yield b"event: done\ndata: {}\n\n"
        if ending == "bad-token":
            yield b"event: token\ndata: {}\n\nevent: done\ndata: {}\n\n"

    serve(lambda request: httpx.Response(200, headers=SSE, content=chunks()))
    stream = copilot.stream_chat(SETTINGS, **TURN)
    assert await anext(stream) == "Hel"
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await anext(stream)
    assert (caught.value.kind, caught.value.user_message) == ("unavailable", UNAVAILABLE)


async def test_whole_turn_deadline_survives_partial_progress(serve, monkeypatch):
    monkeypatch.setattr(copilot, "TURN_TIMEOUT_S", 0.05)

    async def chunks():
        yield b'event: token\ndata: {"text":"first"}\n\n'
        # Heartbeats can satisfy every socket read timeout without finishing the turn.
        while True:
            await asyncio.sleep(0.005)
            yield b": heartbeat\n\n"

    serve(lambda request: httpx.Response(200, headers=SSE, content=chunks()))
    stream = copilot.stream_chat(SETTINGS, **TURN)
    assert await anext(stream) == "first"
    async with asyncio.timeout(2):
        with pytest.raises(copilot.ZofCopilotError) as caught:
            await anext(stream)
    assert caught.value.kind == "unavailable"


async def test_sync_deadline(serve, monkeypatch):
    monkeypatch.setattr(copilot, "TURN_TIMEOUT_S", 0.01)

    async def stall(request):
        await asyncio.sleep(0.2)
        return httpx.Response(200, json={"content": "late"})

    serve(stall)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert caught.value.kind == "unavailable"


@pytest.mark.parametrize("stream", [False, True])
async def test_wire_limit_counts_utf16_and_note_counts_characters(serve, stream):
    original = "😀" * 4300
    captured = []

    def handler(request):
        captured.append(json.loads(request.content)["message"])
        if stream:
            return httpx.Response(200, headers=SSE, content="event: done\ndata: {}\n\n")
        return httpx.Response(200, json={"content": "ok"})

    serve(handler)
    turn = {**TURN, "message": original}
    if stream:
        assert [chunk async for chunk in copilot.stream_chat(SETTINGS, **turn)] == []
    else:
        await copilot.chat_sync(SETTINGS, **turn)
    assert len(captured[0].encode("utf-16-le")) // 2 <= 8000
    prefix, note = captured[0].split("\n")
    assert prefix == original[: len(prefix)]
    assert (
        note == f"[Trimmed: {len(original) - len(prefix)} characters left out to fit Zof's limit.]"
    )
    assert copilot.message_units("😀a") == 3


async def test_done_finishes_before_http_eof(serve):
    async def chunks():
        yield b"event: done\ndata: {}\n\n"
        pytest.fail("read beyond terminal event")

    response = httpx.Response(200, headers=SSE, content=chunks())
    serve(lambda request: response)
    assert [chunk async for chunk in copilot.stream_chat(SETTINGS, **TURN)] == []
    assert response.is_closed


async def test_deadline_does_not_cancel_consumer_or_restart_per_delta(serve, monkeypatch):
    monkeypatch.setattr(copilot, "TURN_TIMEOUT_S", 0.05)
    body = (
        'event: token\ndata: {"text":"one"}\n\n'
        'event: token\ndata: {"text":"two"}\n\n'
        "event: done\ndata: {}\n\n"
    )
    serve(lambda request: httpx.Response(200, headers=SSE, content=body))
    stream = copilot.stream_chat(SETTINGS, **TURN)
    assert await anext(stream) == "one"
    deadline_elapsed = asyncio.Event()
    asyncio.get_running_loop().call_later(copilot.TURN_TIMEOUT_S, deadline_elapsed.set)
    await asyncio.wait_for(deadline_elapsed.wait(), timeout=1.0)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await anext(stream)
    assert caught.value.kind == "unavailable"


async def test_copilot_requests_are_untraced_but_stream_consumer_is_traced(monkeypatch):
    instrumentation = pytest.importorskip("opentelemetry.instrumentation.httpx")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    requests = []

    async def local_send(_transport, request):
        requests.append(request)
        if request.url.path == "/api/v1/chat":
            return httpx.Response(
                200,
                headers=SSE,
                content='event: token\ndata: {"text":"ok"}\n\nevent: done\ndata: {}\n\n',
            )
        return httpx.Response(200, json={"content": "ok"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", local_send)
    monkeypatch.setenv(
        "OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_CLIENT_REQUEST",
        "authorization,x-zof-actor-id",
    )
    instrumentor = instrumentation.HTTPXClientInstrumentor()
    instrumentor.instrument(tracer_provider=provider)
    try:
        assert await copilot.chat_sync(SETTINGS, **TURN) == "ok"
        async for delta in copilot.stream_chat(SETTINGS, **TURN):
            assert delta == "ok"
            async with httpx.AsyncClient(trust_env=False) as caller:
                await caller.get(
                    "https://example.test/control", headers={"x-zof-actor-id": "control"}
                )
    finally:
        instrumentor.uninstrument()

    assert [request.url.path for request in requests] == [
        "/api/v1/chat/sync",
        "/api/v1/chat",
        "/control",
    ]
    assert ["traceparent" in request.headers for request in requests] == [False, False, True]
    [control] = exporter.get_finished_spans()
    assert control.attributes is not None
    assert control.attributes["http.request.header.x_zof_actor_id"] == ("control",)
    assert "fixture-token" not in str(control.attributes)


@pytest.mark.parametrize("mode", ["sync", "503", "stream"])
async def test_response_limit_stops_before_reading_another_chunk(serve, monkeypatch, mode):
    monkeypatch.setattr(copilot, "MAX_RESPONSE_BYTES", 128, raising=False)
    first = b'event: token\ndata: {"text":"ok"}\n\n' if mode == "stream" else b'{"content":"'
    second = b"event: tool_call_result\ndata: " if mode == "stream" else b""
    consumed = []

    async def chunks():
        yield first
        consumed.append("second")
        # An ignored SSE event can be oversized before it even has a full data line.
        yield second + b"x" * (128 - len(first) - len(second) + 1)
        pytest.fail("read past the response limit")

    response = httpx.Response(503 if mode == "503" else 200, headers=SSE, content=chunks())
    serve(lambda request: response)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        if mode == "stream":
            stream = copilot.stream_chat(SETTINGS, **TURN)
            assert await anext(stream) == "ok"
            await anext(stream)
        else:
            await copilot.chat_sync(SETTINGS, **TURN)
    assert caught.value.kind == "unavailable" and str(caught.value) == UNAVAILABLE
    assert consumed == ["second"] and response.is_closed


@pytest.mark.parametrize("headers", [{"content-encoding": "gzip"}, {"content-length": "129"}])
async def test_response_headers_can_refuse_before_the_body(serve, monkeypatch, headers):
    monkeypatch.setattr(copilot, "MAX_RESPONSE_BYTES", 128, raising=False)

    async def chunks():
        pytest.fail("read a refused body")
        yield b""

    response = httpx.Response(200, headers=headers, content=chunks())

    def local_send(request):
        assert request.headers["accept-encoding"] == "identity"
        return response

    serve(local_send)
    with pytest.raises(copilot.ZofCopilotError) as caught:
        await copilot.chat_sync(SETTINGS, **TURN)
    assert caught.value.kind == "unavailable" and response.is_closed


async def test_complete_response_at_limit(serve, monkeypatch):
    payload = b'{"content":"ok"}'
    monkeypatch.setattr(copilot, "MAX_RESPONSE_BYTES", len(payload), raising=False)
    serve(lambda request: httpx.Response(200, content=payload))
    assert await copilot.chat_sync(SETTINGS, **TURN) == "ok"
