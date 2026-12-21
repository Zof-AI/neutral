"""The credential proxy core is provider-neutral; providers plug in."""

from __future__ import annotations

import inspect

import pytest

from zof_neutral.inner import credential_proxy
from zof_neutral.inner.credential_proxy import (
    CredentialProxyRuntime,
    CredentialRewriteRule,
    default_credential_plugins,
    prepare_credential_proxy_runtime,
)
from zof_neutral.inner.credential_proxy_databricks import DatabricksCliPlugin
from zof_neutral.inner.datamodel import (
    CredentialProxyEntry,
    CredentialProxySpec,
    CredentialSourceSpec,
)


class _RecordingPlugin:
    def __init__(self, host: str) -> None:
        self.host = host
        self.calls: list[CredentialProxySpec] = []

    def prepare(self, spec: CredentialProxySpec, runtime: CredentialProxyRuntime) -> None:
        self.calls.append(spec)
        runtime.rewrites.append(
            CredentialRewriteRule(host=self.host, scheme="bearer", secret_provider=lambda: "s")
        )


class _FailingPlugin:
    def prepare(self, spec: CredentialProxySpec, runtime: CredentialProxyRuntime) -> None:
        raise ValueError("plugin source unavailable")


def _entry(host: str) -> CredentialProxyEntry:
    return CredentialProxyEntry(
        host=host,
        scheme="bearer",
        source=CredentialSourceSpec(kind="env", env="UPSTREAM_KEY"),
    )


def test_core_module_names_no_provider() -> None:
    """Provider specifics live in plug-ins, so the core can lose one without edits."""
    source = inspect.getsource(credential_proxy).lower()
    assert "databricks" not in source


def test_plugins_run_before_entries_in_order() -> None:
    first, second = _RecordingPlugin("a.test"), _RecordingPlugin("b.test")
    spec = CredentialProxySpec(entries=[_entry("c.test")])

    runtime = prepare_credential_proxy_runtime(
        spec, parent_env={"UPSTREAM_KEY": "k"}, plugins=(first, second)
    )

    assert [rule.host for rule in runtime.rewrites] == ["a.test", "b.test", "c.test"]
    assert first.calls == [spec] and second.calls == [spec]


def test_a_failing_plugin_fails_the_whole_runtime() -> None:
    """No partial runtime: a plug-in that cannot resolve its source stops the launch."""
    spec = CredentialProxySpec(entries=[_entry("c.test")])
    with pytest.raises(ValueError, match="plugin source unavailable"):
        prepare_credential_proxy_runtime(
            spec, parent_env={"UPSTREAM_KEY": "k"}, plugins=(_FailingPlugin(),)
        )


def test_no_spec_runs_no_plugin() -> None:
    plugin = _RecordingPlugin("a.test")
    runtime = prepare_credential_proxy_runtime(None, parent_env={}, plugins=(plugin,))
    assert runtime == CredentialProxyRuntime() and plugin.calls == []


def test_default_plugins_keep_the_databricks_cli_provider() -> None:
    assert any(isinstance(p, DatabricksCliPlugin) for p in default_credential_plugins())


def test_databricks_plugin_ignores_specs_without_profiles() -> None:
    runtime = CredentialProxyRuntime()
    DatabricksCliPlugin().prepare(CredentialProxySpec(entries=[]), runtime)
    assert runtime == CredentialProxyRuntime()
