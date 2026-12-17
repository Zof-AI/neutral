from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from zof_neutral.inner.credential_lifecycle import CredentialUnavailableError
from zof_neutral.model_relay.config import (
    EnvCredentialConfig,
    FileCredentialConfig,
    ImdsCredentialConfig,
)
from zof_neutral.model_relay.credentials import (
    IMDS_TOKEN_URL,
    MIN_REMAINING_S,
    EnvSource,
    FileSource,
    ImdsSource,
    RelayCredential,
    build_source,
)

_RESOURCE = "https://cognitiveservices.example.com"
_START = 1_767_225_600.0
_FAKE_KEY = "sk-test-NOTREALabcdefghijklmnopqrstuvwxyz0123"


def _jwt(exp: float) -> str:
    def part(data: dict[str, object]) -> str:
        raw = json.dumps(data, separators=(",", ":")).encode()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    return f"{part({'alg': 'none'})}.{part({'exp': exp, 'sub': 'NOTREAL'})}.c2lnbmF0dXJl"


class _Clock:
    def __init__(self) -> None:
        self.now = _START

    def __call__(self) -> float:
        return self.now


class _Sleeper:
    """Advances the fake clock instead of waiting; parks after a few calls to stop the loop."""

    def __init__(self, clock: _Clock, max_calls: int = 2) -> None:
        self.clock = clock
        self.max_calls = max_calls
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if len(self.delays) > self.max_calls:
            await asyncio.Future()
        self.clock.now += max(delay, 0.001)
        await asyncio.sleep(0)


class _ParkedSleep:
    async def __call__(self, delay: float) -> None:
        await asyncio.Future()


def _imds_route(router: respx.MockRouter) -> respx.Route:
    return router.get(
        IMDS_TOKEN_URL,
        params={"api-version": "2018-02-01", "resource": _RESOURCE},
        headers={"Metadata": "true"},
    )


async def test_imds_source_asks_for_the_configured_resource() -> None:
    token = _jwt(_START + 3600)
    with respx.mock(assert_all_called=True) as router:
        route = _imds_route(router).respond(200, json={"access_token": token})
        source = ImdsSource(_RESOURCE)
        assert await source.fetch() == token
        await source.close()
    request = route.calls.last.request
    assert request.url.host == "169.254.169.254"
    assert request.url.scheme == "http"
    assert request.headers["Metadata"] == "true"


async def test_imds_client_ignores_proxy_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict[str, Any]] = []
    real_client = httpx.AsyncClient

    def recording_client(**kwargs: Any) -> httpx.AsyncClient:
        created.append(kwargs)
        return real_client(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", recording_client)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.com:3128")
    with respx.mock() as router:
        _imds_route(router).respond(200, json={"access_token": _jwt(_START + 3600)})
        source = ImdsSource(_RESOURCE)
        await source.fetch()
        await source.close()
    assert [kwargs.get("trust_env") for kwargs in created] == [False]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500, json={"error": "down"}),
        httpx.Response(200, json={"no_token": "x"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"access_token": "has space"}),
    ],
)
async def test_imds_failures_are_unavailable(response: httpx.Response) -> None:
    with respx.mock() as router:
        _imds_route(router).mock(return_value=response)
        source = ImdsSource(_RESOURCE)
        with pytest.raises(CredentialUnavailableError):
            await source.fetch()
        await source.close()


async def test_imds_connection_error_is_unavailable() -> None:
    with respx.mock() as router:
        _imds_route(router).mock(side_effect=httpx.ConnectError("refused"))
        source = ImdsSource(_RESOURCE)
        with pytest.raises(CredentialUnavailableError):
            await source.fetch()
        await source.close()


def _relay(
    source: ImdsSource | EnvSource | FileSource,
    clock: _Clock,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> RelayCredential:
    return RelayCredential(source, clock=clock, sleep=sleep or _ParkedSleep())


async def test_expiry_comes_from_jwt_exp_and_refresh_starts_300_s_before() -> None:
    clock = _Clock()
    tokens = [_jwt(_START + 1000), _jwt(_START + 5000)]
    with respx.mock() as router:
        route = _imds_route(router).mock(
            side_effect=[httpx.Response(200, json={"access_token": t}) for t in tokens]
        )
        relay = _relay(ImdsSource(_RESOURCE), clock)
        await relay.start()
        assert await relay.current() == tokens[0]

        clock.now = _START + 699
        assert await relay.current() == tokens[0]
        assert route.call_count == 1

        clock.now = _START + 701
        assert await relay.current() == tokens[1]
        assert route.call_count == 2
        await relay.close()


async def test_near_expiry_token_is_refused_after_failed_refresh() -> None:
    clock = _Clock()
    token = _jwt(_START + 1000)
    with respx.mock() as router:
        _imds_route(router).mock(
            side_effect=[
                httpx.Response(200, json={"access_token": token}),
                *[httpx.Response(503) for _ in range(10)],
            ]
        )
        relay = _relay(ImdsSource(_RESOURCE), clock)
        await relay.start()

        # Refresh fails but the token still has 100 s, so the lifecycle may hand it out.
        clock.now = _START + 900
        assert await relay.current() == token

        clock.now = _START + 1000 - MIN_REMAINING_S + 1
        with pytest.raises(CredentialUnavailableError):
            await relay.current()
        assert not await relay.is_ready()
        await relay.close()


async def test_imds_down_backs_off_between_2_and_30_seconds() -> None:
    clock = _Clock()
    token = _jwt(_START + 3600)
    with respx.mock() as router:
        route = _imds_route(router).mock(
            side_effect=[
                httpx.Response(200, json={"access_token": token}),
                *[httpx.Response(500) for _ in range(8)],
            ]
        )
        relay = _relay(ImdsSource(_RESOURCE), clock)
        await relay.start()
        clock.now = _START + 3600 - 300
        waits: list[float] = []
        for _ in range(6):
            assert await relay.current() == token
            before = route.call_count
            # Step forward a second at a time until the next attempt is made.
            waited = 0
            while route.call_count == before and waited < 60:
                clock.now += 1
                waited += 1
                await relay.current()
            waits.append(waited)
        await relay.close()
    assert waits == [2, 4, 8, 16, 30, 30]


async def test_unauthorized_forces_one_refresh() -> None:
    clock = _Clock()
    with respx.mock() as router:
        route = _imds_route(router).mock(
            side_effect=[
                httpx.Response(200, json={"access_token": _jwt(_START + 3600)}),
                httpx.Response(200, json={"access_token": _jwt(_START + 3601)}),
            ]
        )
        relay = _relay(ImdsSource(_RESOURCE), clock)
        await relay.start()
        first = await relay.current()
        relay.invalidate_after_unauthorized()
        second = await relay.current()
        assert second != first
        assert await relay.current() == second
        assert route.call_count == 2
        await relay.close()


async def test_imds_down_at_start_does_not_raise_and_recovers() -> None:
    clock = _Clock()
    sleeper = _Sleeper(clock)
    token = _jwt(_START + 7200)
    with respx.mock() as router:
        _imds_route(router).mock(
            side_effect=[
                httpx.ConnectError("refused"),
                httpx.Response(500),
                httpx.Response(200, json={"access_token": token}),
            ]
        )
        relay = _relay(ImdsSource(_RESOURCE), clock, sleeper)
        await relay.start()
        for _ in range(200):
            if await relay.is_ready():
                break
            await asyncio.sleep(0)
        assert await relay.is_ready()
        assert await relay.current() == token
        await relay.close()
    assert sleeper.delays[:2] == [2.0, 4.0]


async def test_not_ready_before_first_success() -> None:
    clock = _Clock()
    with respx.mock() as router:
        _imds_route(router).mock(return_value=httpx.Response(500))
        relay = _relay(ImdsSource(_RESOURCE), clock)
        await relay.start()
        assert not await relay.is_ready()
        with pytest.raises(CredentialUnavailableError):
            await relay.current()
        await relay.close()


async def test_env_source_reads_only_its_named_key() -> None:
    environ = {"EXAMPLE_RELAY_KEY": _FAKE_KEY, "OTHER_KEY": "sk-test-other"}
    source = EnvSource("EXAMPLE_RELAY_KEY", environ=environ)
    assert await source.fetch() == _FAKE_KEY
    with pytest.raises(CredentialUnavailableError):
        await EnvSource("MISSING_KEY", environ=environ).fetch()
    with pytest.raises(CredentialUnavailableError):
        await EnvSource("EMPTY_KEY", environ={"EMPTY_KEY": "  "}).fetch()


def _atomic_write(path: Path, value: str) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(value, encoding="utf-8")
    os.replace(temporary, path)


async def test_file_source_rereads_after_atomic_rename(tmp_path: Path) -> None:
    clock = _Clock()
    key_path = tmp_path / "key"
    _atomic_write(key_path, "sk-test-NOTREAL-first\n")
    relay = _relay(FileSource(key_path), clock)
    await relay.start()
    assert await relay.current() == "sk-test-NOTREAL-first"

    _atomic_write(key_path, "sk-test-NOTREAL-second\n")
    assert await relay.current() == "sk-test-NOTREAL-second"
    await relay.close()


@pytest.mark.parametrize("content", ["", "   \n", "two words\n"])
async def test_file_source_empty_or_bad_is_unavailable(tmp_path: Path, content: str) -> None:
    key_path = tmp_path / "key"
    key_path.write_text(content, encoding="utf-8")
    with pytest.raises(CredentialUnavailableError):
        await FileSource(key_path).fetch()


async def test_file_source_unreadable_is_unavailable(tmp_path: Path) -> None:
    with pytest.raises(CredentialUnavailableError):
        await FileSource(tmp_path / "absent").fetch()
    with pytest.raises(CredentialUnavailableError):
        await FileSource(tmp_path).fetch()


async def test_file_removed_after_start_makes_relay_unavailable(tmp_path: Path) -> None:
    clock = _Clock()
    key_path = tmp_path / "key"
    _atomic_write(key_path, "sk-test-NOTREAL-first")
    relay = _relay(FileSource(key_path), clock)
    await relay.start()
    assert await relay.current() == "sk-test-NOTREAL-first"
    key_path.unlink()
    with pytest.raises(CredentialUnavailableError):
        await relay.current()
    await relay.close()


def test_build_source_matches_config(tmp_path: Path) -> None:
    assert isinstance(build_source(ImdsCredentialConfig(resource=_RESOURCE)), ImdsSource)
    assert isinstance(build_source(EnvCredentialConfig(name="EXAMPLE_KEY")), EnvSource)
    assert isinstance(build_source(FileCredentialConfig(path=tmp_path / "key")), FileSource)


async def test_no_source_logs_the_value(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    clock = _Clock()
    jwt = _jwt(_START + 100)
    with respx.mock() as router:
        _imds_route(router).mock(
            side_effect=[
                httpx.Response(200, json={"access_token": jwt}),
                httpx.Response(500, json={"access_token": jwt}),
                httpx.Response(500, json={"access_token": jwt}),
            ]
        )
        relay = _relay(ImdsSource(_RESOURCE), clock)
        await relay.start()
        clock.now = _START + 50
        with pytest.raises(CredentialUnavailableError):
            await relay.current()
        await relay.close()

    file_path = tmp_path / "key"
    _atomic_write(file_path, _FAKE_KEY)
    for source in (
        FileSource(file_path),
        EnvSource("EXAMPLE_KEY", environ={"EXAMPLE_KEY": _FAKE_KEY}),
    ):
        relay = _relay(source, _Clock())
        await relay.start()
        await relay.current()
        relay.invalidate_after_unauthorized()
        await relay.close()

    text = caplog.text + "".join(repr(record.__dict__) for record in caplog.records)
    assert "NOTREAL" not in text
    assert jwt.split(".")[1] not in text
