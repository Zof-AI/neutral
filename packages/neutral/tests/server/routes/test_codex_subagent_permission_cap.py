"""A Codex sub-agent never starts in a looser permission mode than its parent's."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from zof_neutral.errors import ZofNeutralError
from zof_neutral.native.permission_modes import PERMISSION_LAUNCH_ARGS
from zof_neutral.server.routes._sessions import helpers
from zof_neutral.server.routes._sessions.orchestration import _asking_parent_overrides_headless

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
