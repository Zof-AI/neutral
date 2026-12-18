"""``zof-neutral upgrade`` only re-pulls a Zof Neutral source install."""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from zof_neutral.cli import _upstream_upgrade_refusal, cli
from zof_neutral.update_check import _InstalledWheelInfo


def _info(vcs_url: str | None) -> _InstalledWheelInfo:
    return _InstalledWheelInfo(
        install_time_epoch=0.0,
        installer="uv",
        vcs_url=vcs_url,
        commit_sha=None,
        is_editable=False,
        package_version="0.1.0",
        detected_installer="uv",
    )


@pytest.mark.parametrize(
    ("vcs_url", "nightly", "refused"),
    [
        (None, False, True),
        ("git+https://github.com/example/other.git", False, True),
        ("git+https://github.com/Zof-AI/zof-neutral.git@dev", True, True),
        ("git+https://github.com/Zof-AI/zof-neutral.git@dev", False, False),
    ],
)
def test_only_a_zof_neutral_git_install_may_upgrade(
    vcs_url: str | None, nightly: bool, refused: bool
) -> None:
    assert (_upstream_upgrade_refusal(vcs_url, nightly=nightly) is not None) is refused


def test_registry_install_refuses_with_source_install_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("zof_neutral.update_check._find_repo_root", lambda: None)
    monkeypatch.setattr("zof_neutral.update_check._read_installed_wheel_info", lambda: _info(None))
    monkeypatch.setattr(
        "zof_neutral.update_check._uv_tool_receipt_path", lambda: Path("/dev/null/uv-receipt.toml")
    )

    def _must_not_run(*_a: object, **_k: object) -> int:
        raise AssertionError("upgrade must not run an installer for a registry install")

    monkeypatch.setattr("zof_neutral.update_check._run_upgrade_command", _must_not_run)

    result = CliRunner().invoke(cli, ["upgrade"])

    assert result.exit_code != 0
    assert "git clone https://github.com/Zof-AI/zof-neutral.git" in result.output
    assert "can't update it" in result.output


def test_source_checkout_shows_the_update_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "zof_neutral.update_check._find_repo_root", lambda: Path("/src/zof-neutral")
    )

    result = CliRunner().invoke(cli, ["upgrade"])

    assert result.exit_code != 0
    assert "git pull" in result.output
    assert "uv sync --extra all --group dev" in result.output
