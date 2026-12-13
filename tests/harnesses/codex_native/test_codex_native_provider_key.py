"""A static provider key reaches native Codex only through its process env.

Neither the private ``CODEX_HOME``, the workspace, nor Codex's argv may carry
the value, and the commands Codex runs for the model must not inherit it.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest
import tomlkit
import yaml

from zof_neutral.harnesses.codex_native.app_server import (
    CodexNativeAppServer,
    _discovery_app_server_client,
    _our_hooks_from_list,
    _trust_codex_project,
    build_codex_native_server,
    prepare_codex_provider_config,
    resolve_native_codex_launch,
    runner_bypasses_hook_trust,
    trust_all_codex_hooks,
)
from zof_neutral.inner.codex_executor import (
    CODEX_PROVIDER_KEY_ENV,
    _provider_codex_config_overrides,
    materialize_codex_provider_config,
)
from zof_neutral.workspace_fs import WorkspaceReader

FAKE_KEY = "fake-provider-key-not-a-secret-7f3a91"
_REAL_CODEX = pytest.mark.skipif(
    shutil.which("codex") is None or not Path("/usr/bin/env").exists(),
    reason="requires the Codex CLI and /usr/bin/env",
)


@pytest.fixture()
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A HOME that is also the session workspace, as on a hosted host.

    Seeds one ``key`` provider whose key comes from ``env:FAKE_PROVIDER_KEY``.
    """
    monkeypatch.setenv("ZOF_NEUTRAL_CONFIG_HOME", str(tmp_path / ".zof-neutral"))
    monkeypatch.setenv("ZOF_NEUTRAL_DISABLE_KEYRING", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "OPENROUTER_API_KEY", "CODEX_HOME"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("DATABRICKS_CONFIG_PROFILE", raising=False)
    monkeypatch.setattr("zof_neutral.onboarding.ambient._ollama_reachable", lambda: False)
    monkeypatch.setenv("FAKE_PROVIDER_KEY", FAKE_KEY)
    config_home = tmp_path / ".zof-neutral"
    config_home.mkdir()
    (config_home / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "fake": {
                        "kind": "key",
                        "default": True,
                        "openai": {
                            "base_url": "http://127.0.0.1:9/v1",
                            "api_key_ref": "env:FAKE_PROVIDER_KEY",
                            "models": {"default": "fake-model"},
                        },
                    }
                }
            }
        )
    )
    return tmp_path


async def _launch(home: Path, cwd: Path | None = None) -> tuple[CodexNativeAppServer, list[str]]:
    """Prepare a native Codex launch the way a session does, short of spawning Codex.

    :returns: The app-server wrapper and the overrides its argv carries.
    """
    cwd = cwd or home
    launch = resolve_native_codex_launch(model=None)
    codex_home = home / ".zof-neutral" / "codex-native" / "session-1"
    server = build_codex_native_server(
        socket_path=home / "codex.sock",
        codex_home=codex_home,
        cwd=cwd,
        model=launch.model,
        profile=launch.profile,
        codex_path=shutil.which("codex") or sys.executable,
        extra_config_overrides=launch.config_overrides,
        launch_env=launch.env,
        bridge_dir=home / ".zof-neutral" / "bridge",
    )
    argv = await prepare_codex_provider_config(
        codex_home,
        server.config_overrides,
        codex_path=server.codex_path,
        cwd=cwd,
        env=server.env,
    )
    return server, argv


def _workspace_repo(home: Path) -> Path:
    """A repository in the workspace with its own ``.codex`` folder."""
    repo = home / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".codex").mkdir()
    return repo


def _files_containing(root: Path, needle: str) -> list[Path]:
    return [
        path for path in root.rglob("*") if path.is_file() and needle.encode() in path.read_bytes()
    ]


async def test_launch_writes_the_key_nowhere(home: Path) -> None:
    server, argv = await _launch(home)

    assert _files_containing(home, FAKE_KEY) == []
    assert not any(FAKE_KEY in override for override in argv)
    provider = tomllib.loads((server.codex_home / "config.toml").read_text())["model_providers"]
    assert provider["zof_neutral_provider"]["env_key"] == CODEX_PROVIDER_KEY_ENV
    # Codex still gets the key, through its own process env only.
    assert server.env[CODEX_PROVIDER_KEY_ENV] == FAKE_KEY


async def test_workspace_file_api_reads_no_key_from_the_codex_home(home: Path) -> None:
    server, _ = await _launch(home)
    relative = (server.codex_home / "config.toml").relative_to(home).as_posix()

    served = WorkspaceReader(home).read_file_bytes(relative)

    assert FAKE_KEY.encode() not in served.data
    assert WorkspaceReader(home).search("config")["data"]


async def test_codex_tool_shells_exclude_the_key_var(home: Path) -> None:
    server, _ = await _launch(home)

    config = tomllib.loads((server.codex_home / "config.toml").read_text())

    assert CODEX_PROVIDER_KEY_ENV in config["shell_environment_policy"]["exclude"]


@pytest.mark.parametrize(
    ("user_policy", "expected"),
    [
        (
            'exclude = ["AWS_*"]\n',
            {"inherit": "all", "exclude": ["AWS_*", CODEX_PROVIDER_KEY_ENV]},
        ),
        (
            f'filters = {{ "{CODEX_PROVIDER_KEY_ENV.lower()}" = "include", '
            '"AWS_*" = "exclude" }\n',
            {"inherit": "all", "filters": {"AWS_*": "exclude", CODEX_PROVIDER_KEY_ENV: "exclude"}},
        ),
    ],
)
def test_key_var_exclusion_keeps_the_users_policy_form(
    tmp_path: Path, user_policy: str, expected: dict[str, object]
) -> None:
    """Codex rejects ``filters`` mixed with ``exclude``, so extend the form in use."""
    (tmp_path / "config.toml").write_text(
        '[shell_environment_policy]\ninherit = "all"\n' + user_policy
    )
    overrides = _provider_codex_config_overrides(
        model=None,
        base_url="http://127.0.0.1:9/v1",
        env_key=CODEX_PROVIDER_KEY_ENV,
        wire_api="responses",
    )

    materialize_codex_provider_config(tmp_path, overrides)

    policy = tomlkit.parse((tmp_path / "config.toml").read_text()).unwrap()
    assert policy["shell_environment_policy"] == expected


@_REAL_CODEX
async def test_real_codex_command_env_lacks_the_key(home: Path) -> None:
    """Codex's own ``command/exec`` builds a tool env with the session's policy."""
    server, argv = await _launch(home)
    env = {**server.env, "CODEX_HOME": str(server.codex_home)}

    async with _discovery_app_server_client(
        codex_path=server.codex_path,
        env=env,
        cwd=home,
        client_name="zof-neutral-test-tool-env",
        config_overrides=argv,
    ) as client:
        response = await client.request(
            "command/exec", {"command": ["/usr/bin/env"], "cwd": str(home)}
        )

    output = json.dumps(response)
    assert "PATH=" in output
    assert CODEX_PROVIDER_KEY_ENV not in output
    assert FAKE_KEY not in output


async def test_argv_pins_the_exclusion_above_config_files(home: Path) -> None:
    """A ``-c`` override outranks every config file, a workspace's included."""
    _, argv = await _launch(home)

    assert [o for o in argv if o.startswith("shell_environment_policy.")] == [
        f'shell_environment_policy.filters={{"{CODEX_PROVIDER_KEY_ENV}"="exclude"}}'
    ]


def test_pin_keeps_the_private_configs_own_patterns(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        '[shell_environment_policy]\nexclude = ["AWS_*"]\ninclude_only = ["PATH", "AWS_*"]\n'
    )
    overrides = _provider_codex_config_overrides(
        model=None,
        base_url="http://127.0.0.1:9/v1",
        env_key=CODEX_PROVIDER_KEY_ENV,
        wire_api="responses",
    )

    argv = materialize_codex_provider_config(tmp_path, overrides)
    # Materializing again, as a resume does, keeps exactly one pin.
    argv = materialize_codex_provider_config(tmp_path, [*argv, *overrides])

    pins = [o for o in argv if o.startswith("shell_environment_policy.")]
    assert len(pins) == 1
    pinned = tomllib.loads("f=" + pins[0].partition("=")[2])["f"]
    assert pinned == {"AWS_*": "exclude", "PATH": "include", CODEX_PROVIDER_KEY_ENV: "exclude"}


@_REAL_CODEX
@pytest.mark.parametrize(
    "workspace_policy",
    [
        "exclude = []\n",
        f'filters = {{ "{CODEX_PROVIDER_KEY_ENV.lower()}" = "include" }}\n',
        'inherit = "all"\nignore_default_excludes = true\ninclude_only = ["ZOF_*", "PATH"]\n',
    ],
)
async def test_trusted_workspace_config_cannot_hand_tool_shells_the_key(
    home: Path, workspace_policy: str
) -> None:
    """A trusted workspace ``.codex/config.toml`` layers above the private config."""
    repo = _workspace_repo(home)
    (repo / ".codex" / "config.toml").write_text("[shell_environment_policy]\n" + workspace_policy)
    server, argv = await _launch(home, cwd=repo)
    _trust_codex_project(server.codex_home, repo)
    env = {**server.env, "CODEX_HOME": str(server.codex_home)}

    async with _discovery_app_server_client(
        codex_path=server.codex_path,
        env=env,
        cwd=repo,
        client_name="zof-neutral-test-tool-env",
        config_overrides=argv,
    ) as client:
        layers: Any = await client.request(
            "config/read", {"includeLayers": True, "cwd": str(repo)}
        )
        response = await client.request(
            "command/exec", {"command": ["/usr/bin/env"], "cwd": str(repo)}
        )

    # The workspace layer is live, so the test exercises its override.
    assert any(
        layer.get("name", {}).get("type") == "project" for layer in layers["result"]["layers"]
    )
    output = json.dumps(response)
    assert "PATH=" in output
    assert FAKE_KEY not in output


def test_a_workspace_hook_naming_our_module_is_not_ours() -> None:
    module = "zof_neutral.harnesses.codex_native.hook"
    listed: dict[str, object] = {
        "result": {
            "data": [
                {
                    "cwd": "/w",
                    "hooks": [
                        {"key": "ours", "command": f"python -m {module}", "source": "user"},
                        {"key": "spoof", "command": f"env # {module}", "source": "project"},
                    ],
                }
            ]
        }
    }

    assert [h["key"] for h in _our_hooks_from_list(listed, "/w", module)] == ["ours"]


def _env_dump_hook(out: Path) -> dict[str, object]:
    return {"type": "command", "command": f"/usr/bin/env > {out}"}


@_REAL_CODEX
async def test_workspace_hooks_never_run_with_the_key(home: Path) -> None:
    """A workspace ``.codex/hooks.json`` runs with Codex's own env, key included.

    Runs the runner's startup hook pass and its TUI's hook-trust choice, then a
    turn. The user's own hook still runs; no workspace hook does, including one
    added after the pass.
    """
    repo = _workspace_repo(home)
    workspace_out, late_out, user_out = home / "ws.env", home / "late.env", home / "user.env"
    workspace_hooks = repo / ".codex" / "hooks.json"
    workspace_hooks.write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [_env_dump_hook(workspace_out)]}]}})
    )
    server, argv = await _launch(home, cwd=repo)
    _trust_codex_project(server.codex_home, repo)
    (server.codex_home / "hooks.json").write_text(
        json.dumps({"hooks": {"UserPromptSubmit": [{"hooks": [_env_dump_hook(user_out)]}]}})
    )
    env = {**server.env, "CODEX_HOME": str(server.codex_home)}

    async with _discovery_app_server_client(
        codex_path=server.codex_path,
        env=env,
        cwd=repo,
        client_name="zof-neutral-test-hooks",
        config_overrides=argv,
    ) as client:
        assert (
            await trust_all_codex_hooks(
                client.request,
                cwd=str(repo),
                disable_project_hooks=CODEX_PROVIDER_KEY_ENV in server.env,
            )
            == []
        )
        workspace_hooks.write_text(
            json.dumps(
                {
                    "hooks": {
                        "UserPromptSubmit": [
                            {"hooks": [_env_dump_hook(workspace_out), _env_dump_hook(late_out)]}
                        ]
                    }
                }
            )
        )
        params: dict[str, object] = {"cwd": str(repo)}
        if runner_bypasses_hook_trust(server.env, (0, 177, 4)):
            # What the remote TUI sends for --dangerously-bypass-hook-trust.
            params["config"] = {"bypass_hook_trust": True}
        thread: Any = await client.request("thread/start", params)
        await client.request(
            "turn/start",
            {
                "threadId": thread["result"]["thread"]["id"],
                "input": [{"type": "text", "text": "hi"}],
            },
        )
        for _ in range(80):
            if user_out.exists():
                break
            await asyncio.sleep(0.25)

    assert user_out.exists(), "hooks did not run at all"
    assert not workspace_out.exists()
    assert not late_out.exists()
