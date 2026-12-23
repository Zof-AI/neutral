"""The deploy entrypoints wire what ``zof-neutral server`` wires, or say here why not.

When this fails, wire the new argument or call in the entrypoint too, or add it below with
the reason it doesn't apply there.
"""

from __future__ import annotations

import ast

import pytest

from tests._helpers.repo_paths import REPO_ROOT

_CLI = "packages/neutral/src/zof_neutral/cli.py"
_DOCKER = "deploy/docker/entrypoint.py"
_DATABRICKS = "deploy/databricks/src/app.py"

_CLI_ONLY = {
    "plane": "only the CLI splits the server into two processes",
    "runner_tunnel_tokens": "pins the one runner that `zof-neutral run` starts itself",
    "default_agents_seeded": "follows the CLI's --agent flag",
    "suppressed_agent_names": "follows the CLI's --agent flag",
    "keep_stored_accounts_on": "a laptop's sign-in default; deploys set their own",
    "_apply_bind_auth_defaults": "a laptop's sign-in default; deploys set their own",
    "apply_local_oauth_state_default": "acts on loopback servers only",
    "set_local_connector_base": "acts on loopback servers only",
    "configure_process_logging": "writes a local log file; containers redact stderr instead",
}
_NOT_YET_ON_DATABRICKS = "not offered on Databricks Apps yet"
_LEFT_OUT = {
    _DOCKER: _CLI_ONLY,
    _DATABRICKS: _CLI_ONLY
    | {
        "account_store": "the platform's proxy signs people in",
        "allowed_domains": "the platform's proxy signs people in",
        "space_store": "the app has no disk that outlives a restart",
        "apply_local_cipher_default": "the app has no disk that outlives a restart",
        "admins": _NOT_YET_ON_DATABRICKS,
        "claude_key_store": _NOT_YET_ON_DATABRICKS,
        "github_config": _NOT_YET_ON_DATABRICKS,
        "github_store": _NOT_YET_ON_DATABRICKS,
        "inbox_item_store": _NOT_YET_ON_DATABRICKS,
        "preference_store": _NOT_YET_ON_DATABRICKS,
        "proactive_agent_settings_store": _NOT_YET_ON_DATABRICKS,
        "zof_console_connection": _NOT_YET_ON_DATABRICKS,
    },
}
# Startup calls that set process-wide state, by how the repo names them.
_SETUP_PREFIXES = ("_apply_", "apply_", "configure", "init_", "keep_", "set_", "take_")


def _wiring(path: str, function: str | None = None) -> set[str]:
    """The ``create_app`` arguments and process-wide setup calls in *path*."""
    root: ast.AST = ast.parse((REPO_ROOT / path).read_text(encoding="utf-8"))
    if function is not None:
        [root] = [
            node
            for node in ast.walk(root)
            if isinstance(node, ast.FunctionDef) and node.name == function
        ]
    calls = [node for node in ast.walk(root) if isinstance(node, ast.Call)]
    names = {ast.unparse(call.func).rsplit(".", 1)[-1]: call for call in calls}
    arguments = {keyword.arg for keyword in names["create_app"].keywords if keyword.arg}
    return arguments | {name for name in names if name.startswith(_SETUP_PREFIXES)}


@pytest.mark.parametrize("path", [_DOCKER, _DATABRICKS])
def test_the_entrypoint_wires_what_the_cli_does(path: str) -> None:
    missing = _wiring(_CLI, "server") - _wiring(path)
    left_out = set(_LEFT_OUT[path])
    assert missing - left_out == set(), f"{path} doesn't wire these"
    assert left_out - missing == set(), f"{path} wires these now, or the CLI no longer does"
