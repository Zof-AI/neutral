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
