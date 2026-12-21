"""A Codex sub-agent never starts in a looser permission mode than its parent's."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.host.frames import CAP_CODEX_SANDBOX_UNAVAILABLE
from zof_neutral.native.permission_modes import PERMISSION_LAUNCH_ARGS
from zof_neutral.server.routes._sessions import helpers
from zof_neutral.server.routes._sessions.orchestration import (
    _asking_parent_overrides_headless,
    _child_on_parents_codex_sandboxless_host,
)

_CODEX = PERMISSION_LAUNCH_ARGS["codex-native"]
_READ_ONLY = _CODEX["read-only"]
_HEADLESS = ["--dangerously-bypass-approvals-and-sandbox"]


def _spec(**config: Any) -> Any:
    return SimpleNamespace(
        executor=SimpleNamespace(type="native", config={"harness": "codex-native", **config})
    )


def _parent(monkeypatch: pytest.MonkeyPatch, harness: str | None, args: list[str]) -> Any:
    agent = None if harness is None else SimpleNamespace(harness=harness)
    monkeypatch.setattr(helpers, "_native_coding_agent_for_session", lambda conv: agent)
    return SimpleNamespace(id="parent", labels={}, terminal_launch_args=args)


def test_codex_default_parent_starts_child_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _parent(monkeypatch, "codex-native", [])
    assert _asking_parent_overrides_headless(parent, _spec(), list(_HEADLESS)) == _READ_ONLY


def test_child_without_parent_row_starts_read_only() -> None:
    assert _asking_parent_overrides_headless(None, _spec(), list(_HEADLESS)) == _READ_ONLY


@pytest.mark.parametrize(
    ("harness", "args", "expected"),
    [
        ("claude-native", ["--permission-mode", "auto"], _CODEX["approve-for-me"]),
        ("claude-native", ["--permission-mode", "acceptEdits"], _CODEX["ask-for-approval"]),
        ("codex-native", _CODEX["approve-for-me"], _CODEX["approve-for-me"]),
    ],
)
def test_automatic_parent_child_matches_parent_mode(
    monkeypatch: pytest.MonkeyPatch, harness: str, args: list[str], expected: list[str]
) -> None:
    parent = _parent(monkeypatch, harness, args)
    assert _asking_parent_overrides_headless(parent, _spec(), list(_HEADLESS)) == expected


def test_full_access_parent_keeps_child_args(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _parent(monkeypatch, "claude-native", ["--permission-mode", "bypassPermissions"])
    assert _asking_parent_overrides_headless(parent, _spec(), list(_HEADLESS)) == _HEADLESS


@pytest.mark.parametrize(
    ("config", "args", "mode"),
    [
        ({"yolo": True}, _HEADLESS, "bypass"),
        ({"permission_mode": "ask-for-approval"}, _CODEX["ask-for-approval"], "ask-for-approval"),
        ({"permission_mode": "approve-for-me"}, _CODEX["approve-for-me"], "approve-for-me"),
    ],
)
def test_spec_mode_looser_than_manual_parent_is_refused(
    monkeypatch: pytest.MonkeyPatch, config: dict[str, Any], args: list[str], mode: str
) -> None:
    parent = _parent(monkeypatch, "claude-native", ["--permission-mode", "default"])
    with pytest.raises(ZofNeutralError) as refused:
        _asking_parent_overrides_headless(parent, _spec(**config), list(args))
    assert mode in str(refused.value)
    assert "parent" in str(refused.value)


def test_spec_read_only_under_manual_parent_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _parent(monkeypatch, "claude-native", ["--permission-mode", "default"])
    spec = _spec(permission_mode="read-only")
    assert _asking_parent_overrides_headless(parent, spec, list(_READ_ONLY)) == _READ_ONLY


def test_spec_mode_within_automatic_parent_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _parent(monkeypatch, "claude-native", ["--permission-mode", "auto"])
    spec = _spec(permission_mode="ask-for-approval")
    args = _CODEX["ask-for-approval"]
    assert _asking_parent_overrides_headless(parent, spec, list(args)) == args


def test_spec_mode_under_unreadable_parent_keeps_its_choice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _parent(monkeypatch, None, [])
    spec = _spec(yolo=True)
    assert _asking_parent_overrides_headless(parent, spec, list(_HEADLESS)) == _HEADLESS


def test_dont_ask_parent_starts_child_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _parent(monkeypatch, "claude-native", ["--permission-mode", "dontAsk"])
    assert _asking_parent_overrides_headless(parent, _spec(), list(_HEADLESS)) == _READ_ONLY


def test_spec_that_keeps_prompting_starts_read_only(monkeypatch: pytest.MonkeyPatch) -> None:
    parent = _parent(monkeypatch, "claude-native", ["--permission-mode", "auto"])
    assert _asking_parent_overrides_headless(parent, _spec(yolo=False), None) == _READ_ONLY


# A host whose Codex sandbox can't start (no user namespaces, e.g. inside gVisor).
def test_codex_default_parent_on_sandboxless_host_gives_child_the_parents_own_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _parent(monkeypatch, "codex-native", [])
    args = _asking_parent_overrides_headless(
        parent, _spec(), list(_HEADLESS), codex_sandbox_unavailable=True
    )
    assert args == _CODEX["default"]


def test_spec_that_keeps_prompting_on_sandboxless_host_matches_codex_default_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _parent(monkeypatch, "codex-native", [])
    args = _asking_parent_overrides_headless(
        parent, _spec(yolo=False), None, codex_sandbox_unavailable=True
    )
    assert args == _CODEX["default"]


@pytest.mark.parametrize(
    ("harness", "parent_args", "config", "args"),
    [
        ("claude-native", ["--permission-mode", "default"], {}, _HEADLESS),
        ("codex-native", _READ_ONLY, {}, _HEADLESS),
        ("codex-native", [], {"permission_mode": "read-only"}, _READ_ONLY),
        ("claude-native", ["--permission-mode", "auto"], {}, _HEADLESS),
    ],
    ids=["claude-manual", "codex-read-only", "spec-read-only", "claude-auto"],
)
def test_child_that_needs_codex_sandbox_on_sandboxless_host_is_refused_with_reason(
    monkeypatch: pytest.MonkeyPatch,
    harness: str,
    parent_args: list[str],
    config: dict[str, Any],
    args: list[str],
) -> None:
    parent = _parent(monkeypatch, harness, parent_args)
    with pytest.raises(ZofNeutralError) as refused:
        _asking_parent_overrides_headless(
            parent, _spec(**config), list(args), codex_sandbox_unavailable=True
        )
    assert refused.value.code == ErrorCode.RUNNER_CAPABILITY_MISMATCH
    assert "sandbox can't start on this host" in str(refused.value)


def test_full_access_parent_on_sandboxless_host_keeps_child_args(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = _parent(monkeypatch, "codex-native", _CODEX["full-access"])
    args = _asking_parent_overrides_headless(
        parent, _spec(), list(_HEADLESS), codex_sandbox_unavailable=True
    )
    assert args == _HEADLESS


class _Registry:
    def __init__(self, capabilities: list[str] | None) -> None:
        self._capabilities = capabilities

    def get(self, host_id: str, workspace_id: int | None = None) -> Any:
        if self._capabilities is None or host_id != "host_parent":
            return None
        return SimpleNamespace(hello=SimpleNamespace(capabilities=self._capabilities))


@pytest.mark.parametrize(
    ("capabilities", "child_host_id", "child_runner_id", "expected"),
    [
        ([CAP_CODEX_SANDBOX_UNAVAILABLE], None, "runner_parent", True),
        ([CAP_CODEX_SANDBOX_UNAVAILABLE], "host_parent", None, True),
        ([CAP_CODEX_SANDBOX_UNAVAILABLE], "host_other", None, False),
        ([CAP_CODEX_SANDBOX_UNAVAILABLE], None, None, False),
        ([CAP_CODEX_SANDBOX_UNAVAILABLE], None, "runner_other", False),
        ([], None, "runner_parent", False),
        (None, None, "runner_parent", False),
    ],
    ids=[
        "same-runner",
        "same-host",
        "other-host",
        "unbound",
        "other-runner",
        "no-flag",
        "offline",
    ],
)
def test_child_shares_parents_sandboxless_host(
    monkeypatch: pytest.MonkeyPatch,
    capabilities: list[str] | None,
    child_host_id: str | None,
    child_runner_id: str | None,
    expected: bool,
) -> None:
    from zof_neutral.runner import routing

    monkeypatch.setattr(routing, "routing_host_id", lambda conv, store: "host_parent")
    parent = SimpleNamespace(id="parent", runner_id="runner_parent")
    assert (
        _child_on_parents_codex_sandboxless_host(
            _Registry(capabilities),
            parent,
            object(),
            child_host_id=child_host_id,
            child_runner_id=child_runner_id,
        )
        is expected
    )


@pytest.mark.parametrize("sandboxless", [False, True])
def test_spec_asking_for_approval_under_codex_default_parent_is_refused(
    monkeypatch: pytest.MonkeyPatch, sandboxless: bool
) -> None:
    parent = _parent(monkeypatch, "codex-native", [])
    spec = _spec(permission_mode="ask-for-approval")
    with pytest.raises(ZofNeutralError) as refused:
        _asking_parent_overrides_headless(
            parent,
            spec,
            list(_CODEX["ask-for-approval"]),
            codex_sandbox_unavailable=sandboxless,
        )
    assert refused.value.code == ErrorCode.FORBIDDEN
    assert "ask-for-approval" in str(refused.value)
