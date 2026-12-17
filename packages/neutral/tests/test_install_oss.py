from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "install_oss.sh"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX installer")


def _stub(path: Path, body: str) -> None:
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def _run_install(tmp_path: Path, *args: str) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the installer against stub uv/zof-neutral/databricks; return the uv calls."""
    fake_bin = tmp_path / "bin"
    tool_bin = tmp_path / "tool-bin"
    fake_bin.mkdir()
    tool_bin.mkdir()
    uv_log = tmp_path / "uv.log"
    _stub(
        fake_bin / "uv",
        f'printf "%s\\n" "$*" >> {uv_log}\n'
        f'if [ "$1 $2 $3" = "tool dir --bin" ]; then echo {tool_bin}; fi\n'
        f'if [ "$1 $2" = "python find" ]; then command -v python3; fi',
    )
    for name in ("tmux", "bwrap", "databricks"):
        _stub(fake_bin / name, "exit 0")
    _stub(tool_bin / "zof-neutral", "exit 0")
    env = {
        "HOME": str(tmp_path / "home"),
        "PATH": f"{fake_bin}:{tool_bin}:/usr/bin:/bin",
        "TMPDIR": str(tmp_path),
    }
    result = subprocess.run(
        ["sh", str(SCRIPT), "--non-interactive", *args],
        check=False,
        text=True,
        capture_output=True,
        env=env,
    )
    calls = uv_log.read_text().splitlines() if uv_log.exists() else []
    return result, calls


def _install_target(calls: list[str]) -> str:
    installs = [c for c in calls if c.startswith("tool install")]
    assert len(installs) == 1, calls
    return installs[0].rsplit(" ", 1)[-1]


def test_default_installs_zof_neutral_without_databricks(tmp_path: Path) -> None:
    result, calls = _run_install(tmp_path)
    assert result.returncode == 0, result.stderr
    assert _install_target(calls) == "zof-neutral"
    assert "Databricks" not in result.stdout


def test_extra_databricks_opts_in(tmp_path: Path) -> None:
    result, calls = _run_install(tmp_path, "--extra", "databricks")
    assert result.returncode == 0, result.stderr
    assert _install_target(calls) == "zof-neutral[databricks]"
    assert "Databricks CLI is available" in result.stdout


def test_version_and_extras_pin_the_release(tmp_path: Path) -> None:
    result, calls = _run_install(tmp_path, "--version", "0.25.0", "--extra", "slack")
    assert result.returncode == 0, result.stderr
    assert _install_target(calls) == "zof-neutral[slack]==0.25.0"


def test_no_databricks_flag_still_accepted(tmp_path: Path) -> None:
    result, calls = _run_install(tmp_path, "--no-databricks")
    assert result.returncode == 0, result.stderr
    assert _install_target(calls) == "zof-neutral"
