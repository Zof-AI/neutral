"""Inside a box our launcher started, Codex runs without its own sandbox, keeping approvals.

``IS_SANDBOX=1`` alone is not enough: Claude Code devcontainers set it on a person's own repo.
"""

from __future__ import annotations

import pytest

from zof_neutral.harnesses.codex_native.app_server import (
    _codex_resume_permission_params,
    build_codex_remote_args,
    normalize_codex_permission_launch_args,
)

FULL_ACCESS = 'sandbox_mode="danger-full-access"'

MODES = [
    pytest.param([], id="codex-default"),
    pytest.param(["--ask-for-approval", "untrusted", "--sandbox", "read-only"], id="read-only"),
    pytest.param(["-a", "on-request", "-s", "workspace-write"], id="ask-for-approval"),
    pytest.param(["--sandbox=workspace-write", "-a=never"], id="attached-values"),
    pytest.param(["--approve-for-me"], id="approve-for-me"),
    pytest.param(
        ["-c", 'approval_policy="on-request"', "-c", 'default_permissions=":workspace"'],
        id="permissions-profile",
    ),
    pytest.param(["-c", 'sandbox_mode="read-only"'], id="config-sandbox"),
]


def _approvals(params: dict[str, object]) -> dict[str, object]:
    return {key: params[key] for key in ("approvalPolicy", "approvalsReviewer") if key in params}


BOX = {"IS_SANDBOX": "1", "ZOF_NEUTRAL_MANAGED_BOX": "1"}


def _enter_box(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in BOX.items():
        monkeypatch.setenv(name, value)


def _leave_box(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in BOX:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def in_box(monkeypatch: pytest.MonkeyPatch) -> None:
    _enter_box(monkeypatch)


@pytest.mark.parametrize("args", MODES)
def test_outside_a_managed_box_codex_keeps_its_own_sandbox(
    args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _leave_box(monkeypatch)

    normalized = normalize_codex_permission_launch_args(args)

    assert FULL_ACCESS not in normalized
    assert _codex_resume_permission_params(args).get("sandbox") != "danger-full-access"


@pytest.mark.parametrize("args", MODES)
def test_inside_a_managed_box_only_the_sandbox_changes(
    args: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _leave_box(monkeypatch)
    outside = _codex_resume_permission_params(args)
    _enter_box(monkeypatch)

    inside = _codex_resume_permission_params(args)

    assert inside["sandbox"] == "danger-full-access"
    assert "permissions" not in inside
    assert _approvals(inside) == _approvals(outside)


@pytest.mark.usefixtures("in_box")
@pytest.mark.parametrize("args", MODES)
def test_the_box_terminal_starts_codex_without_its_sandbox(args: list[str]) -> None:
    argv = build_codex_remote_args(
        codex_args=tuple(args), thread_id=None, remote_url="ws://127.0.0.1:4500"
    )

    assert argv[argv.index("--remote") - 1] == FULL_ACCESS
    assert not {"--sandbox", "-s", "--approve-for-me"} & set(argv)
    assert not any(arg.startswith(("--sandbox=", "-s=")) for arg in argv)


@pytest.mark.usefixtures("in_box")
def test_approve_for_me_keeps_its_reviewer_and_approval_in_the_box() -> None:
    normalized = normalize_codex_permission_launch_args(["--approve-for-me"])

    assert normalized[:4] == ["-c", 'approvals_reviewer="auto_review"', "-a", "on-request"]
    assert normalized[-2:] == ["-c", FULL_ACCESS]


@pytest.mark.parametrize("args", MODES)
@pytest.mark.parametrize(
    "env",
    [{"IS_SANDBOX": "1"}, {"ZOF_NEUTRAL_MANAGED_BOX": "1"}],
    ids=["devcontainer", "flag-without-sandbox-image"],
)
def test_a_devcontainer_keeps_codexs_own_sandbox(
    args: list[str], env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person's devcontainer sets IS_SANDBOX=1 too; their mounted repo keeps Codex's sandbox."""
    _leave_box(monkeypatch)
    plain = normalize_codex_permission_launch_args(args)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert normalize_codex_permission_launch_args(args) == plain
    assert FULL_ACCESS not in build_codex_remote_args(
        codex_args=tuple(args), thread_id=None, remote_url="ws://127.0.0.1:4500"
    )
