"""Managed launches hand proxied launchers a git token source, never a token."""

from __future__ import annotations

import asyncio
import contextvars
import threading
from dataclasses import dataclass
from typing import Any

import pytest

from zof_neutral.inner.git_token_sources import ControlPlaneGitTokens, OwnerGitTokens
from zof_neutral.server import managed_hosts
from zof_neutral.server import zof_repository_binding as binding

_SCOPE: contextvars.ContextVar[str] = contextvars.ContextVar("scope", default="none")


@dataclass(frozen=True)
class _Caps:
    uses_credential_proxy: bool


class _Launcher:
    provider = "fake"

    def __init__(self, *, proxied: bool) -> None:
        self.capabilities = _Caps(proxied)
        self.calls: list[dict[str, Any]] = []

    def start_host(self, sandbox_id: str, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "/sandbox/workspace"


async def test_unproxied_launchers_get_no_source() -> None:
    source = await managed_hosts._git_token_source(
        _Launcher(proxied=False),  # type: ignore[arg-type]
        "alice@example.com",
        {"github": lambda _owner: {"token": "gho_x"}},
    )
    assert source is None


async def test_a_zof_connected_server_mints_through_the_control_plane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def control_plane() -> binding.ControlPlaneRepositories:
        return binding.ControlPlaneRepositories("https://cp.example", "zni_fake")

    monkeypatch.setattr(binding, "lookup_from_env", control_plane)
    source = await managed_hosts._git_token_source(
        _Launcher(proxied=True),  # type: ignore[arg-type]
        "alice@example.com",
        {"github": lambda _owner: {"token": "gho_x"}},
    )
    assert isinstance(source, ControlPlaneGitTokens)


async def test_a_self_hosted_server_uses_the_owner_connection_in_the_launch_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_control_plane() -> binding.FixedRepositories:
        return binding.FixedRepositories(None)

    monkeypatch.setattr(binding, "lookup_from_env", no_control_plane)
    seen: list[tuple[str, str]] = []

    def resolve(owner: str) -> dict[str, object]:
        seen.append((owner, _SCOPE.get()))
        return {"token": "gho_owner_fake"}

    _SCOPE.set("workspace-7")
    source = await managed_hosts._git_token_source(
        _Launcher(proxied=True),  # type: ignore[arg-type]
        "alice@example.com",
        {"github": resolve},
    )
    assert isinstance(source, OwnerGitTokens)
    tokens: list[str] = []
    # The proxy runs on its own thread with no context of its own.
    thread = threading.Thread(
        target=lambda: tokens.append(asyncio.run(source.token("acme/widgets")).token)
    )
    thread.start()
    thread.join()
    assert tokens == ["gho_owner_fake"]
    assert seen == [("alice@example.com", "workspace-7")]


async def test_without_any_source_a_proxied_launcher_gets_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_control_plane() -> binding.FixedRepositories:
        return binding.FixedRepositories(None)

    monkeypatch.setattr(binding, "lookup_from_env", no_control_plane)
    source = await managed_hosts._git_token_source(
        _Launcher(proxied=True),  # type: ignore[arg-type]
        "alice@example.com",
        {},
    )
    assert source is None


async def test_start_passes_the_source_to_a_proxied_launcher_only() -> None:
    source = OwnerGitTokens(lambda: None)
    proxied, plain = _Launcher(proxied=True), _Launcher(proxied=False)
    for launcher in (proxied, plain):
        await managed_hosts._start_sandbox_host(
            launcher,  # type: ignore[arg-type]
            "sb-1",
            token="launch",
            host_id="host_1",
            host_name="managed-1",
            server_url="http://zof-neutral:8000",
            repos=(),
            host_config=None,
            git_tokens=source,
        )
    assert proxied.calls[0]["git_tokens"] is source
    assert "git_tokens" not in plain.calls[0]


async def test_a_configured_but_unusable_control_plane_refuses_instead_of_the_owner_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zof_neutral.onboarding.sandboxes.credential_proxy_sessions import (
        CredentialProxyUnavailableError,
    )
    from zof_neutral.onboarding.sandboxes.types import RepoWorkspace

    async def not_configured() -> binding.FixedRepositories:
        return binding.FixedRepositories(None, binding.CouldntCheck("not_configured"))

    monkeypatch.setattr(binding, "lookup_from_env", not_configured)
    monkeypatch.setenv(binding.CONTROL_PLANE_URL_ENV, "https://cp.example")
    asked: list[str] = []

    def owner_token(owner: str) -> dict[str, object]:
        asked.append(owner)
        return {"token": "gho_owner_full_scope_fake"}

    repo = RepoWorkspace(url="https://github.com/acme/widgets.git", branch=None, repo_name="w")
    with pytest.raises(CredentialProxyUnavailableError) as caught:
        await managed_hosts._git_token_source(
            _Launcher(proxied=True),  # type: ignore[arg-type]
            "alice@example.com",
            {"github": owner_token},
            [repo],
        )
    assert "credential_proxy_unavailable" in str(caught.value)
    assert asked == []
    # A launch with no GitHub repo needs no token, so it is not refused.
    assert (
        await managed_hosts._git_token_source(
            _Launcher(proxied=True),  # type: ignore[arg-type]
            "alice@example.com",
            {"github": owner_token},
            [],
        )
        is None
    )
    assert asked == []


async def test_the_claude_key_source_reads_only_the_session_owner_key_off_the_loop() -> None:
    asked: list[tuple[str, int]] = []
    keys = {"alice@example.com": "sk-ant-api03-alice-fake", "bob@example.com": "sk-ant-bob"}

    def resolve(owner: str) -> dict[str, object] | None:
        asked.append((owner, threading.get_ident()))
        key = keys.get(owner)
        return {"api_key": key} if key else None

    source = await managed_hosts._claude_key_source(
        _Launcher(proxied=True),  # type: ignore[arg-type]
        "alice@example.com",
        {"anthropic": resolve},
    )
    assert source is not None
    assert await source() == "sk-ant-api03-alice-fake"
    assert {owner for owner, _ in asked} == {"alice@example.com"}
    # The database read never runs on the proxy's event loop, which every box shares.
    assert threading.get_ident() not in {thread for _, thread in asked}


async def test_the_claude_key_source_caches_for_a_minute_then_sees_a_removal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zof_neutral.onboarding.sandboxes import credential_proxy_sessions as sessions

    now = [1000.0]
    monkeypatch.setattr(sessions, "_monotonic", lambda: now[0])
    reads: list[str] = []
    keys = {"alice@example.com": "sk-ant-api03-alice-fake"}

    def resolve(owner: str) -> dict[str, object] | None:
        reads.append(owner)
        key = keys.get(owner)
        return {"api_key": key} if key else None

    source = await managed_hosts._claude_key_source(
        _Launcher(proxied=True),  # type: ignore[arg-type]
        "alice@example.com",
        {"anthropic": resolve},
    )
    assert source is not None
    launch_reads = len(reads)
    for _ in range(5):
        assert await source() == "sk-ant-api03-alice-fake"
    assert len(reads) == launch_reads  # model calls inside the window don't touch the store
    del keys["alice@example.com"]  # removed, or the admin switch turned off
    now[0] += sessions.CLAUDE_KEY_CACHE_S - 1
    assert await source() == "sk-ant-api03-alice-fake"
    now[0] += 1
    assert await source() is None
    keys["alice@example.com"] = "sk-ant-api03-alice-new"
    assert await source() is None  # a miss is cached too, so a refused box can't hammer the store
    now[0] += sessions.CLAUDE_KEY_CACHE_S
    assert await source() == "sk-ant-api03-alice-new"


async def test_a_failed_key_read_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    from zof_neutral.onboarding.sandboxes import credential_proxy_sessions as sessions

    now = [1000.0]
    monkeypatch.setattr(sessions, "_monotonic", lambda: now[0])
    broken = [False]

    def resolve(_owner: str) -> dict[str, object] | None:
        if broken[0]:
            raise RuntimeError("store down")
        return {"api_key": "sk-ant-api03-alice-fake"}

    source = await managed_hosts._claude_key_source(
        _Launcher(proxied=True),  # type: ignore[arg-type]
        "alice@example.com",
        {"anthropic": resolve},
    )
    assert source is not None
    now[0] += sessions.CLAUDE_KEY_CACHE_S
    broken[0] = True
    with pytest.raises(RuntimeError):
        await source()
    broken[0] = False
    assert await source() == "sk-ant-api03-alice-fake"


@pytest.mark.parametrize(
    ("proxied", "resolvers"),
    [
        (False, {"anthropic": lambda _owner: {"api_key": "sk-ant-x"}}),
        (True, {}),
        (True, {"anthropic": lambda _owner: None}),
    ],
    ids=["unproxied-box", "feature-unavailable", "no-key-saved"],
)
async def test_no_claude_key_source_without_a_proxied_box_and_a_saved_key(
    proxied: bool, resolvers: dict[str, Any]
) -> None:
    source = await managed_hosts._claude_key_source(
        _Launcher(proxied=proxied),  # type: ignore[arg-type]
        "alice@example.com",
        resolvers,
    )
    assert source is None


async def test_a_failing_key_store_launches_without_a_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(_owner: str) -> dict[str, object]:
        raise RuntimeError("store said sk-ant-secret-fake")

    source = await managed_hosts._claude_key_source(
        _Launcher(proxied=True),  # type: ignore[arg-type]
        "alice@example.com",
        {"anthropic": broken},
    )
    assert source is None
    assert "sk-ant-secret-fake" not in caplog.text


async def test_start_passes_the_claude_key_only_when_there_is_one() -> None:
    with_key, without = _Launcher(proxied=True), _Launcher(proxied=True)

    async def key_source() -> str | None:
        return "sk-ant-x"

    for launcher, key in ((with_key, key_source), (without, None)):
        await managed_hosts._start_sandbox_host(
            launcher,  # type: ignore[arg-type]
            "sb-1",
            token="launch",
            host_id="host_1",
            host_name="managed-1",
            server_url="http://zof-neutral:8000",
            repos=(),
            host_config=None,
            claude_key=key,
        )
    assert await with_key.calls[0]["claude_key"]() == "sk-ant-x"
    assert "claude_key" not in without.calls[0]


@pytest.mark.parametrize(
    ("provider", "env", "host_config", "key", "lacks"),
    [
        ("docker", [], None, None, True),
        ("docker", [], None, "sk-ant-fake", False),
        ("docker", ["ANTHROPIC_BASE_URL"], None, None, False),
        ("docker", [], {"providers": {"gw": {"anthropic": {}}}}, None, False),
        # Boxes that hold their own credentials aren't ours to judge.
        ("other", [], None, None, False),
    ],
    ids=["nothing", "own-or-server-key", "env-setup", "config-setup", "unproxied"],
)
async def test_a_box_without_any_claude_setup_is_known_before_it_exists(
    provider: str, env: list[str], host_config: dict[str, Any] | None, key: str | None, lacks: bool
) -> None:
    launcher = _Launcher(proxied=True)
    launcher.passthrough_env_names = lambda: env  # type: ignore[attr-defined]
    entry = managed_hosts.ManagedSandboxConfig(
        server_url="https://test.example.com",
        launcher_factory=lambda: launcher,  # type: ignore[arg-type,return-value]
        token_ttl_s=3600,
        host_config=host_config,
        provider=provider,
    )
    deployment = managed_hosts.ManagedSandboxDeployment.single(entry)
    deployment.owner_credentials = {
        "anthropic": lambda _owner: {"api_key": key} if key else None,
    }
    assert await managed_hosts.box_lacks_claude(entry, deployment, "alice@example.com") is lacks
