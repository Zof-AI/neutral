"""Which root a Codex-native bridge lives in, and that it is found again.

Sessions without a provider key keep the persistent data-dir root, so Codex
resume history survives restarts. Only a provider-key session whose workspace
holds the data dir moves its bridge to the out-of-workspace key root.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT
from zof_neutral.harnesses.codex_native import bridge as codex_native_bridge
from zof_neutral.harnesses.codex_native.bridge import (
    CODEX_NATIVE_KEY_BRIDGE_ROOT_ENV_VAR,
    CodexNativeBridgeState,
    bridge_dir_for_bridge_id,
    codex_home_for_bridge_dir,
    prepare_bridge_dir,
    read_bridge_state,
    write_bridge_state,
)


@pytest.fixture()
def hosted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A host whose workspace is HOME, which holds the data dir; the production key root."""
    data_dir = tmp_path / ".zof-neutral"
    monkeypatch.setenv("ZOF_NEUTRAL_DATA_DIR", str(data_dir))
    monkeypatch.delenv(CODEX_NATIVE_KEY_BRIDGE_ROOT_ENV_VAR)
    key_root = codex_native_bridge._default_key_bridge_root()
    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", data_dir / "codex-native")
    monkeypatch.setattr(codex_native_bridge, "_KEY_BRIDGE_ROOT", key_root)
    yield tmp_path
    shutil.rmtree(key_root, ignore_errors=True)


def _write_rollout(bridge_dir: Path) -> Path:
    rollout = codex_home_for_bridge_dir(bridge_dir) / "sessions" / "2026" / "rollout-t.jsonl"
    rollout.parent.mkdir(parents=True)
    rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
    return rollout


def _bridge_dir_after_restart(data_dir: Path, bridge_id: str) -> Path:
    """Look the bridge up from a fresh interpreter, as a restarted host does."""
    env = {
        **os.environ,
        "ZOF_NEUTRAL_DATA_DIR": str(data_dir),
        "PYTHONPATH": str(REPO_ROOT),
    }
    env.pop(CODEX_NATIVE_KEY_BRIDGE_ROOT_ENV_VAR, None)
    found = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys\n"
            "from zof_neutral.harnesses.codex_native import bridge\n"
            "print(bridge.bridge_dir_for_bridge_id(sys.argv[1]))",
            bridge_id,
        ],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return Path(found.stdout.strip())


def test_session_without_a_key_keeps_its_history_across_a_restart(hosted: Path) -> None:
    bridge_dir = prepare_bridge_dir("conv-plain", workspace=hosted)
    rollout = _write_rollout(bridge_dir)

    after_restart = _bridge_dir_after_restart(hosted / ".zof-neutral", "conv-plain")

    assert bridge_dir.parent == hosted / ".zof-neutral" / "codex-native"
    assert after_restart == bridge_dir
    assert prepare_bridge_dir("conv-plain", workspace=hosted) == bridge_dir
    assert rollout.read_text(encoding="utf-8") == '{"type":"session_meta"}\n'


def test_session_without_a_key_writes_nothing_under_var_tmp(hosted: Path) -> None:
    """The hosted sandbox's /var/tmp is a small noexec tmpfs that a restart empties."""
    bridge_dir = prepare_bridge_dir("conv-plain", workspace=hosted)
    _write_rollout(bridge_dir)

    assert not bridge_dir.resolve().is_relative_to(Path("/var/tmp").resolve())
    assert (
        not codex_home_for_bridge_dir(bridge_dir)
        .resolve()
        .is_relative_to(Path("/var/tmp").resolve())
    )
    assert not (codex_native_bridge.key_bridge_root() / bridge_dir.name).exists()


def test_bridge_written_before_the_key_root_is_still_read(hosted: Path) -> None:
    """A bridge an older version left in ``~/.zof-neutral/codex-native`` is found as is."""
    old_dir = hosted / ".zof-neutral" / "codex-native" / bridge_dir_for_bridge_id("conv-old").name
    old_dir.mkdir(parents=True)
    state = CodexNativeBridgeState(
        session_id="conv-old",
        socket_path="ws://127.0.0.1:4500",
        thread_id="thread-old",
        codex_home=str(old_dir / "codex-home"),
    )
    write_bridge_state(old_dir, state)
    rollout = _write_rollout(old_dir)

    assert bridge_dir_for_bridge_id("conv-old") == old_dir
    assert _bridge_dir_after_restart(hosted / ".zof-neutral", "conv-old") == old_dir
    assert read_bridge_state(bridge_dir_for_bridge_id("conv-old")) == state
    assert prepare_bridge_dir("conv-old", workspace=hosted) == old_dir
    assert rollout.exists()


def test_key_session_bridge_is_outside_every_writable_root(hosted: Path) -> None:
    bridge_dir = prepare_bridge_dir("conv-key", provider_key=True, workspace=hosted)
    codex_home = codex_home_for_bridge_dir(bridge_dir)

    assert bridge_dir.parent == codex_native_bridge.key_bridge_root()
    assert codex_native_bridge.codex_home_writable_root(codex_home, hosted, [], os.environ) is None
    assert bridge_dir_for_bridge_id("conv-key") == bridge_dir
    assert _bridge_dir_after_restart(hosted / ".zof-neutral", "conv-key") == bridge_dir


def test_session_that_drops_its_key_returns_to_the_persistent_root(hosted: Path) -> None:
    key_dir = prepare_bridge_dir("conv-switch", provider_key=True, workspace=hosted)

    plain_dir = prepare_bridge_dir("conv-switch", workspace=hosted)

    assert plain_dir.parent == hosted / ".zof-neutral" / "codex-native"
    assert not key_dir.exists()
    assert bridge_dir_for_bridge_id("conv-switch") == plain_dir


def test_configured_key_root_holds_key_sessions(
    hosted: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An operator's persistent mount outside the workspace takes key sessions."""
    mount = tmp_path_factory.mktemp("mount") / "codex-native-key"
    monkeypatch.setenv(CODEX_NATIVE_KEY_BRIDGE_ROOT_ENV_VAR, str(mount))
    monkeypatch.setattr(
        codex_native_bridge, "_KEY_BRIDGE_ROOT", codex_native_bridge._default_key_bridge_root()
    )

    bridge_dir = prepare_bridge_dir("conv-key", provider_key=True, workspace=hosted)

    assert bridge_dir.parent == mount
    assert bridge_dir_for_bridge_id("conv-key") == bridge_dir


def test_executor_spawned_before_a_key_launch_reads_the_key_bridge(hosted: Path) -> None:
    """The harness gets its bridge path before the terminal launch picks the key root."""
    from zof_neutral.harnesses.codex_native.bridge import build_codex_native_spawn_env
    from zof_neutral.inner.codex_native_executor import CodexNativeExecutor

    spawn_env = build_codex_native_spawn_env("conv-box")
    executor = CodexNativeExecutor(
        bridge_dir=Path(spawn_env[codex_native_bridge.CODEX_NATIVE_BRIDGE_DIR_ENV_VAR])
    )
    bridge_dir = prepare_bridge_dir("conv-box", provider_key=True, workspace=hosted)
    state = CodexNativeBridgeState(
        session_id="conv-box",
        socket_path="ws://127.0.0.1:4500",
        thread_id="thread-box",
        codex_home=str(codex_home_for_bridge_dir(bridge_dir)),
    )
    write_bridge_state(bridge_dir, state)

    assert bridge_dir.parent == codex_native_bridge.key_bridge_root()
    assert executor._bridge_dir == bridge_dir
    assert read_bridge_state(executor._bridge_dir) == state


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership")
def test_a_symlinked_key_bridge_is_never_followed(hosted: Path) -> None:
    """A link planted at a key bridge's path can't point a session at another folder."""
    elsewhere = hosted / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    codex_native_bridge._ensure_private_key_bridge_root()
    name = bridge_dir_for_bridge_id("conv-link").name
    (codex_native_bridge.key_bridge_root() / name).symlink_to(elsewhere)
    plain = hosted / ".zof-neutral" / "codex-native" / name

    assert bridge_dir_for_bridge_id("conv-link") == plain
    assert codex_native_bridge.current_bridge_dir(plain) == plain
    with pytest.raises(OSError):
        prepare_bridge_dir("conv-link", provider_key=True, workspace=hosted)


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership")
def test_a_key_bridge_that_is_shared_or_not_ours_is_not_used(
    hosted: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_dir = prepare_bridge_dir("conv-mode", provider_key=True, workspace=hosted)
    plain = hosted / ".zof-neutral" / "codex-native" / key_dir.name
    assert codex_native_bridge.current_bridge_dir(plain) == key_dir

    key_dir.chmod(0o755)
    assert codex_native_bridge.current_bridge_dir(plain) == plain
    assert bridge_dir_for_bridge_id("conv-mode") == plain

    key_dir.chmod(0o700)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(key_dir).st_uid + 1)
    assert codex_native_bridge.current_bridge_dir(plain) == plain
