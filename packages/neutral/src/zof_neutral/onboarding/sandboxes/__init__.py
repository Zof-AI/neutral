"""Sandbox launchers: run Zof Neutral hosts in server-managed sandboxes.

Core Zof Neutral ships docker, kubernetes and agent_sandbox; other packages add
providers through the ``zof_neutral.sandbox_providers`` entry point group.
"""

from __future__ import annotations

import click

from zof_neutral.onboarding.sandboxes.base import (
    OwnerCredentialMissingError,
    RemoteCommandResult,
    RemoteProcess,
    SandboxCapabilityError,
    SandboxGoneError,
    SandboxHostLauncher,
    SandboxLauncher,
)
from zof_neutral.onboarding.sandboxes.registry import (
    COMMUNITY_MODULE_PREFIX,
    SandboxProviderContribution,
    SandboxProviderMetadata,
    SandboxProviderPluginState,
    SandboxRegistryError,
    available_providers,
    get_provider_metadata,
    instantiate,
    plugin_state,
    reset_plugin_state_for_tests,
    unknown_provider_message,
)
from zof_neutral.onboarding.sandboxes.types import (
    GitCloneOptions,
    HostContext,
    RepoWorkspace,
    SandboxCapabilities,
    SandboxCommandError,
    SandboxConfigError,
    SandboxError,
    SandboxInfo,
    SandboxSpec,
)

__all__ = [
    "COMMUNITY_MODULE_PREFIX",
    "GitCloneOptions",
    "HostContext",
    "OwnerCredentialMissingError",
    "RemoteCommandResult",
    "RemoteProcess",
    "RepoWorkspace",
    "SandboxCapabilities",
    "SandboxCapabilityError",
    "SandboxCommandError",
    "SandboxConfigError",
    "SandboxError",
    "SandboxGoneError",
    "SandboxHostLauncher",
    "SandboxInfo",
    "SandboxLauncher",
    "SandboxProviderContribution",
    "SandboxProviderMetadata",
    "SandboxProviderPluginState",
    "SandboxRegistryError",
    "SandboxSpec",
    "available_providers",
    "get_launcher",
    "get_provider_metadata",
    "plugin_state",
    "reset_plugin_state_for_tests",
    "unknown_provider_message",
]


def get_launcher(provider: str) -> SandboxHostLauncher:
    """
    Resolve a provider name to a launcher instance.

    :param provider: Provider name, e.g. ``"docker"``.
    :returns: A fresh launcher for the provider.
    :raises click.ClickException: If the provider is unknown, removed, or its
        launcher module is not present in this build.
    """
    if provider not in plugin_state():
        raise click.ClickException(unknown_provider_message(provider))
    try:
        return instantiate(provider)
    except SandboxRegistryError as exc:
        raise click.ClickException(str(exc)) from exc
