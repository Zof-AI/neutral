"""Regression tests for managed host image CLI availability."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT

_ROOT = REPO_ROOT


@pytest.mark.parametrize(
    "dockerfile",
    [
        _ROOT / "deploy/docker/Dockerfile",
        _ROOT / "deploy/docker/Dockerfile.ubi",
    ],
)
def test_host_images_install_pinned_kiro_cli(dockerfile: Path) -> None:
    """Managed host images must preinstall a *pinned* Kiro CLI binary.

    The public npm package named ``kiro-cli`` is unrelated and exposes no
    ``kiro-cli`` binary. Kiro's ``curl …/install`` script has no version flag
    (it always fetches ``latest``), so the images instead pull the immutable,
    versioned per-arch zip from the CDN, verify its sha256, and copy the binary
    onto the global PATH (see the pinning rationale in the Dockerfiles). This
    guards both that the pin stays in place and that the old unpinned installer
    never creeps back.
    """
    text = dockerfile.read_text()

    # Pinned to an explicit version, fetched from the immutable versioned CDN
    # path — not the unpinned ``cli.kiro.dev/install`` script, not ``…/latest/``.
    assert "ARG KIRO_CLI_VERSION=" in text
    assert "https://prod.download.cli.kiro.dev/stable/${KIRO_CLI_VERSION}/" in text
    assert "https://cli.kiro.dev/install" not in text
    # Integrity-checked, then copied onto the global PATH for all sandbox users.
    assert "sha256sum -c" in text
    assert "install -m 0755 /root/.local/bin/kiro-cli /usr/local/bin/kiro-cli" in text
    # kiro-cli is not an npm package, so it must not appear in the npm install list.
    assert "      kiro-cli \\" not in text


@pytest.mark.parametrize(
    "dockerfile",
    [
        _ROOT / "deploy/docker/Dockerfile",
        _ROOT / "deploy/docker/Dockerfile.ubi",
    ],
)
def test_host_images_include_kiro_installer_dependency(dockerfile: Path) -> None:
    """Kiro's installer needs ``unzip`` on Linux."""
    text = dockerfile.read_text()
    assert "unzip" in text


def test_extra_cli_rows_match_harness_install_table() -> None:
    """install-harness-cli.sh's npm + goose rows stay in sync with _HARNESS_INSTALL.

    The script resolves ``EXTRA_HARNESS_CLIS`` names to the same npm package
    and default pin the runtime installs via ``zof-neutral setup``, behind a
    "keep in sync" comment. A drift would bake a package or pin the runtime
    then rejects (opencode's runtime gate bounds 2.x), so assert the two
    tables agree instead of trusting the comment.
    """
    from zof_neutral.onboarding import harness_install as hi

    script = (_ROOT / "deploy/docker/install-harness-cli.sh").read_text()

    opencode = hi._HARNESS_INSTALL[hi.OPENCODE_KEY]
    assert opencode.package == "@opencode/cli@2.0.32"
    pkg, _, pin = opencode.package.rpartition("@")
    assert f"{pkg}@${{version:-{pin}}}" in script
    # v1 opencode-ai owns the same global `opencode` bin (npm EEXIST); this
    # script doesn't remove it, it checks and fails loudly instead.
    assert "npm rm -g opencode-ai >" not in script
    assert "npm ls -g opencode-ai" in script

    qwen = hi._HARNESS_INSTALL[hi.QWEN_KEY]
    assert qwen.package == "@qwen-code/qwen-code"
    assert f"{qwen.package}${{version:+@$version}}" in script

    # goose's default pin mirrors the runtime's minimum supported goose.
    assert f"${{1:-{hi._GOOSE_MIN_VERSION}}}" in script


def test_host_image_installs_ripgrep() -> None:
    """Workspace content search shells out to ``rg`` on the host, so the host image ships it."""
    text = (_ROOT / "deploy/docker/Dockerfile").read_text()
    host_stage = text.split("AS host", 1)[1].split("AS server-runtime", 1)[0]
    assert " ripgrep " in host_stage


def test_host_image_puts_codex_apply_patch_on_system_path() -> None:
    """Codex's ``apply_patch`` PATH alias is lost to ``bash -lc``, as /etc/profile resets PATH."""
    text = (_ROOT / "deploy/docker/Dockerfile").read_text()
    host_stage = text.split("AS host", 1)[1].split("AS server-runtime", 1)[0]
    assert 'ln -s "$codex_bin" /usr/local/bin/apply_patch' in host_stage
    assert 'ln -s "$codex_bin" /usr/local/bin/applypatch' in host_stage
    # The build applies a real patch, so a changed Codex layout fails the build, not a session.
    assert "*** Add File: apply-patch-check.txt" in host_stage


def test_host_image_bakes_pinned_opencode() -> None:
    """opencode-native needs ``opencode`` on a read-only host, pinned like the runtime."""
    from zof_neutral.onboarding import harness_install as hi

    text = (_ROOT / "deploy/docker/Dockerfile").read_text()
    host_stage = text.split("AS host", 1)[1].split("AS server-runtime", 1)[0]
    pin = hi._HARNESS_INSTALL[hi.OPENCODE_KEY].package.rpartition("@")[2]
    assert f"ARG OPENCODE_CLI_VERSION={pin}\n" in host_stage
    assert 'echo "${sha}  /tmp/opencode.tgz" | sha256sum -c -' in host_stage
    assert "install -m 0755 /tmp/package/bin/opencode /usr/local/bin/opencode" in host_stage
    # The build runs the binary and compares its version, so a bad pin fails the build.
    assert '[ "$installed" != "$OPENCODE_CLI_VERSION" ]' in host_stage


def _run_opencode_row(tmp_path: Path, spec: str) -> subprocess.CompletedProcess[str]:
    """Run the script's opencode row against a fake baked ``opencode`` binary."""
    fake = tmp_path / "opencode"
    fake.write_text("#!/bin/sh\necho 2.0.32\n")
    fake.chmod(0o755)
    return subprocess.run(
        ["bash", str(_ROOT / "deploy/docker/install-harness-cli.sh"), spec],
        env={**os.environ, "BIN_DIR": str(tmp_path), "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_opencode_row_skips_the_baked_binary(tmp_path: Path) -> None:
    """``EXTRA_HARNESS_CLIS=opencode`` still builds now the image bakes it (no npm EEXIST)."""
    result = _run_opencode_row(tmp_path, "opencode")
    assert result.returncode == 0, result.stderr
    assert "already baked into the image; skipping" in result.stdout


def test_opencode_row_refuses_a_different_version_over_the_baked_binary(tmp_path: Path) -> None:
    result = _run_opencode_row(tmp_path, "opencode@2.0.31")
    assert result.returncode != 0
    assert "OPENCODE_CLI_VERSION" in result.stderr
