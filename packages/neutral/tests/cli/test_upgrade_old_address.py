"""Copies installed from the repository's old address keep upgrading after it moved."""

from __future__ import annotations

import pytest

from zof_neutral.cli import _upstream_upgrade_refusal


@pytest.mark.parametrize(
    "vcs_url",
    [
        "git+https://github.com/Zof-AI/zof-neutral.git@main",
        "git+ssh://git@github.com/Zof-AI/zof-neutral.git@dev",
        "git+https://github.com/Zof-AI/neutral.git@main",
        "git+https://github.com/zof-ai/neutral@main",
    ],
)
def test_old_and_new_addresses_may_upgrade(vcs_url: str) -> None:
    assert _upstream_upgrade_refusal(vcs_url, nightly=False) is None


@pytest.mark.parametrize(
    "vcs_url",
    [
        "git+https://github.com/Zof-AI/neutral-fork.git@main",
        "git+https://github.com/example/neutral.git@main",
        "git+https://github.com/Zof-AI/zof-neutral-board.git@main",
    ],
)
def test_other_repositories_are_refused(vcs_url: str) -> None:
    assert _upstream_upgrade_refusal(vcs_url, nightly=False) is not None
