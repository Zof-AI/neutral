"""The host tells the server when Codex's own command sandbox can't start on it."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from zof_neutral.host import codex_sandbox_probe
from zof_neutral.host.frames import CAP_CODEX_SANDBOX_UNAVAILABLE, HOST_CAPABILITIES


@pytest.fixture(autouse=True)
def _fresh_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    codex_sandbox_probe.codex_sandbox_unavailable.cache_clear()
    monkeypatch.setattr(codex_sandbox_probe.sys, "platform", "linux")


def _probe_exits(monkeypatch: pytest.MonkeyPatch, returncode: int) -> None:
    def run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(args[0], returncode, b"", b"")

    monkeypatch.setattr(codex_sandbox_probe.subprocess, "run", run)


def test_refused_user_namespace_means_codex_sandbox_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _probe_exits(monkeypatch, codex_sandbox_probe.NAMESPACE_REFUSED_EXIT_CODE)
    assert codex_sandbox_probe.codex_sandbox_unavailable() is True
    assert CAP_CODEX_SANDBOX_UNAVAILABLE in codex_sandbox_probe.host_capabilities()


def test_created_user_namespace_leaves_capabilities_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _probe_exits(monkeypatch, 0)
    assert codex_sandbox_probe.codex_sandbox_unavailable() is False
    assert codex_sandbox_probe.host_capabilities() == HOST_CAPABILITIES


@pytest.mark.parametrize("returncode", [1, -9])
def test_probe_that_fails_for_another_reason_is_not_a_flag(
    monkeypatch: pytest.MonkeyPatch, returncode: int
) -> None:
    _probe_exits(monkeypatch, returncode)
    assert codex_sandbox_probe.codex_sandbox_unavailable() is False


@pytest.mark.parametrize(
    "error", [OSError("no python"), subprocess.TimeoutExpired(["python"], 10)]
)
def test_probe_that_cannot_run_is_not_a_flag(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def run(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(codex_sandbox_probe.subprocess, "run", run)
    assert codex_sandbox_probe.codex_sandbox_unavailable() is False


def test_non_linux_host_is_never_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_sandbox_probe.sys, "platform", "darwin")
    _probe_exits(monkeypatch, codex_sandbox_probe.NAMESPACE_REFUSED_EXIT_CODE)
    assert codex_sandbox_probe.codex_sandbox_unavailable() is False
