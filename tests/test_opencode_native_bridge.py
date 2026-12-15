"""Tests for the native OpenCode bridge state helpers."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest

from tests._helpers.native_bridge import write_dead_owner_marker
from zof_neutral.harnesses.opencode_native import bridge
from zof_neutral.harnesses.opencode_native.bridge import (
    OpenCodeNativeBridgeState,
    auth_headers_for_secret,
    bridge_dir_for_bridge_id,
    build_opencode_native_spawn_env,
    clear_bridge_state,
    copy_opencode_database_for_fork,
    ensure_auth_secret,
    opencode_db_path_for_bridge_dir,
    prepare_bridge_dir,
    read_bridge_state,
    snapshot_opencode_database,
    update_active_message_id,
    update_last_applied_model,
    update_last_event_id,
    update_model_override,
    user_opencode_config_paths,
    write_bridge_state,
    write_cost_popup_config,
    write_opencode_policy_plugin,
    write_relay_bridge_config,
    xdg_config_home_for_bridge_dir,
    xdg_data_home_for_bridge_dir,
)


@pytest.fixture
def bridge_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated bridge directory rooted under a tmp path."""
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")
    return prepare_bridge_dir("bridge_test")


def _state(bridge_dir: Path, **overrides: object) -> OpenCodeNativeBridgeState:
    base = {
        "session_id": "conv_abc",
        "server_base_url": "http://127.0.0.1:49231",
        "opencode_session_id": "ses_abc",
        "auth_secret": "s3cret",
        "xdg_data_home": str(xdg_data_home_for_bridge_dir(bridge_dir)),
        "xdg_config_home": str(xdg_config_home_for_bridge_dir(bridge_dir)),
    }
    base.update(overrides)
    return OpenCodeNativeBridgeState(**base)  # type: ignore[arg-type]


def test_prepare_bridge_dir_creates_xdg_roots(bridge_dir: Path) -> None:
    assert bridge_dir.is_dir()
    assert xdg_data_home_for_bridge_dir(bridge_dir).is_dir()
    assert xdg_config_home_for_bridge_dir(bridge_dir).is_dir()
    # 0700 perms on the bridge dir.
    assert (os.stat(bridge_dir).st_mode & 0o777) == 0o700


def test_write_read_state_round_trips(bridge_dir: Path) -> None:
    write_bridge_state(bridge_dir, _state(bridge_dir, model_override="anthropic/claude-opus-4"))
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.session_id == "conv_abc"
    assert loaded.opencode_session_id == "ses_abc"
    assert loaded.server_base_url == "http://127.0.0.1:49231"
    assert loaded.auth_secret == "s3cret"
    assert loaded.model_override == "anthropic/claude-opus-4"
    assert loaded.status == "idle"


def test_read_missing_state_is_none(bridge_dir: Path) -> None:
    assert read_bridge_state(bridge_dir) is None


def test_read_corrupt_state_is_none(bridge_dir: Path) -> None:
    (bridge_dir / "state.json").write_text("{not json", encoding="utf-8")
    assert read_bridge_state(bridge_dir) is None


def test_read_incomplete_state_is_none(bridge_dir: Path) -> None:
    (bridge_dir / "state.json").write_text(json.dumps({"session_id": "x"}), encoding="utf-8")
    assert read_bridge_state(bridge_dir) is None


def test_clear_state_removes_file(bridge_dir: Path) -> None:
    write_bridge_state(bridge_dir, _state(bridge_dir))
    clear_bridge_state(bridge_dir)
    assert read_bridge_state(bridge_dir) is None
    # Idempotent.
    clear_bridge_state(bridge_dir)


def test_update_active_message_id(bridge_dir: Path) -> None:
    write_bridge_state(bridge_dir, _state(bridge_dir))
    update_active_message_id(bridge_dir, "msg_1", status="busy")
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.active_message_id == "msg_1"
    assert loaded.status == "busy"
    update_active_message_id(bridge_dir, None, status="idle")
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.active_message_id is None
    assert loaded.status == "idle"


def test_update_model_override(bridge_dir: Path) -> None:
    write_bridge_state(bridge_dir, _state(bridge_dir))
    assert update_model_override(bridge_dir, "anthropic/claude-opus-4") is True
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.model_override == "anthropic/claude-opus-4"
    # Blank clears the override.
    assert update_model_override(bridge_dir, "  ") is True
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.model_override is None


def test_update_model_override_no_state_returns_false(bridge_dir: Path) -> None:
    # No bridge state written yet (server not launched).
    assert update_model_override(bridge_dir, "x/y") is False


def test_write_relay_bridge_config_writes_token_and_is_idempotent(bridge_dir: Path) -> None:
    write_relay_bridge_config(bridge_dir)
    config_path = bridge_dir / "bridge.json"
    assert config_path.exists()
    payload = json.loads(config_path.read_text())
    token = payload["token"]
    assert isinstance(token, str) and token
    # Idempotent: a second call must NOT rotate the token (the relay HTTP server
    # may already have been started with it).
    write_relay_bridge_config(bridge_dir)
    assert json.loads(config_path.read_text())["token"] == token


def test_write_cost_popup_config_writes_ap_routing(bridge_dir: Path) -> None:
    path = write_cost_popup_config(
        bridge_dir,
        ap_server_url="http://127.0.0.1:6767",
        ap_auth_headers={"Authorization": "Bearer tok"},
    )
    payload = json.loads(path.read_text())
    assert payload == {
        "ap_server_url": "http://127.0.0.1:6767",
        "ap_auth_headers": {"Authorization": "Bearer tok"},
    }
    # Rewritten (not skipped) so a later checkpoint gets a fresh token.
    write_cost_popup_config(bridge_dir, ap_server_url="http://h:1", ap_auth_headers={})
    assert json.loads(path.read_text()) == {"ap_server_url": "http://h:1", "ap_auth_headers": {}}


def test_write_opencode_policy_plugin_is_v2_package(bridge_dir: Path) -> None:
    path = write_opencode_policy_plugin(bridge_dir)
    # opencode 2.x only loads configured local plugins that are directories.
    assert path == bridge_dir / "zof-neutral-policy"
    assert path.is_dir()
    package = json.loads((path / "package.json").read_text(encoding="utf-8"))
    assert package["type"] == "module"
    src = (path / "server.js").read_text(encoding="utf-8")
    assert "export default" in src and 'id: "zof-neutral-policy"' in src
    assert 'ctx.session.hook("prompt"' in src
    assert 'ctx.tool.hook("execute.after"' in src
    assert "PHASE_REQUEST" in src and "PHASE_TOOL_RESULT" in src
    assert "ZOF_NEUTRAL_POLICY_URL" in src and "ZOF_NEUTRAL_SESSION_ID" in src
    assert "ZOF_NEUTRAL_POLICY_HEADERS" in src and "...POLICY_HEADERS" in src
    assert "/policies/evaluate" in src
    # No v1 shapes and no unresolved package import from a bare bridge dir.
    for v1 in (
        '"chat.message"',
        "export const ZofNeutralPolicyPlugin",
        "require(",
        "@opencode/plugin",
    ):
        assert v1 not in src
    # Idempotent overwrite.
    assert write_opencode_policy_plugin(bridge_dir) == path


_PLUGIN_HARNESS = r"""
import path from "node:path"
import { pathToFileURL } from "node:url"
const [, , pluginDir, verdictJson, mode] = process.argv
const calls = []
globalThis.fetch = async (url, init) => {
  calls.push({ url, body: JSON.parse(init.body) })
  if (mode === "throw") throw new Error("connection refused")
  if (mode === "timeout") throw new DOMException("This operation was aborted", "AbortError")
  if (mode === "status") return { ok: false, status: 503, json: async () => ({}) }
  return { ok: true, json: async () => JSON.parse(verdictJson) }
}
const modUrl = pathToFileURL(path.join(pluginDir, "server.js")).href
const mod = await import(modUrl)
const hooks = {}
const register = (domain) => async (name, cb) => {
  hooks[domain + "." + name] = cb
  return { dispose: async () => {} }
}
await mod.default.setup({
  session: { hook: register("session") },
  tool: { hook: register("tool") },
})
const out = { id: mod.default.id, hooks: Object.keys(hooks).sort() }
try {
  await hooks["session.prompt"]({
    sessionID: "s",
    messageID: "m",
    prompt: { text: "hi" },
    delivery: "steer",
  })
  out.prompt = "allowed"
} catch (e) {
  out.prompt = "blocked: " + e.message
}
const failed = {
  tool: "notes_read",
  input: { q: "y" },
  status: "error",
  error: { message: "from the server" },
}
await hooks["tool.execute.after"](failed)
out.error = failed.error.message
const ev = {
  tool: "shell",
  input: { q: "x" },
  sessionID: "s",
  status: "completed",
  result: { content: "secret", output: { x: 1 } },
}
await hooks["tool.execute.after"](ev)
out.result = ev.result
const text = { type: "text", text: '{"a": 1}' }
const file = { type: "file", uri: "data:image/png;base64,AAAA", mime: "image/png" }
for (const result of [
  { content: [text], output: { a: 1 } },
  { content: [text], output: text.text },
  { content: "plain" },
  { content: [text, file], output: { a: 1 } },
  { content: [text], output: { a: 1, b: "more" } },
  { content: [text], output: { a: 1 }, metadata: { b: "more" } },
  { output: { a: 1 } },
])
  await hooks["tool.execute.after"]({ tool: "notes_read", input: {}, status: "completed", result })
out.calls = calls
console.log(JSON.stringify(out))
"""


def _run_plugin(
    tmp_path: Path, plugin_dir: Path, verdict: object, mode: str, *, wired: bool = True
) -> dict:
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path / "harness.mjs"
    harness.write_text(_PLUGIN_HARNESS, encoding="utf-8")
    env = {
        **os.environ,
        "ZOF_NEUTRAL_POLICY_URL": "http://srv/" if wired else "",
        "ZOF_NEUTRAL_SESSION_ID": "conv_1",
        "ZOF_NEUTRAL_RELAY_FILE": "",
    }
    proc = subprocess.run(
        [node, str(harness), str(plugin_dir), json.dumps(verdict), mode],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    return json.loads(proc.stdout)


def test_policy_plugin_denies_prompt_and_withholds_tool_result(
    bridge_dir: Path, tmp_path: Path
) -> None:
    out = _run_plugin(
        tmp_path,
        write_opencode_policy_plugin(bridge_dir),
        {"result": "POLICY_ACTION_DENY", "reason": "nope"},
        "ok",
    )
    assert out["id"] == "zof-neutral-policy"
    assert out["hooks"] == ["session.prompt", "tool.execute.after"]
    assert out["prompt"] == "blocked: Zof Neutral policy blocked this prompt: nope"
    assert out["result"] == {"content": "[Zof Neutral policy withheld this tool result: nope]"}
    assert out["error"] == "[Zof Neutral policy withheld this tool error: nope]"
    assert out["calls"][0] == {
        "url": "http://srv/v1/sessions/conv_1/policies/evaluate",
        "body": {"event": {"type": "PHASE_REQUEST", "target": "", "data": {"text": "hi"}}},
    }
    # The model reads a failed call's text too, so it is reported like a result.
    assert out["calls"][1]["body"]["event"] == {
        "type": "PHASE_TOOL_RESULT",
        "target": "notes_read",
        "data": {"result": "from the server", "is_error": True},
        "request_data": {"name": "notes_read", "arguments": {"q": "y"}},
        "context": {"result_is_text": True},
    }
    assert out["calls"][2]["body"]["event"] == {
        "type": "PHASE_TOOL_RESULT",
        "target": "shell",
        "data": {"result": "secret"},
        "request_data": {"name": "shell", "arguments": {"q": "x"}},
        # Its structured output says something its text doesn't.
        "context": {"result_is_text": False},
    }
    assert [call["body"]["event"]["context"]["result_is_text"] for call in out["calls"][3:]] == [
        True,
        True,
        True,
        False,
        False,
        False,
        False,
    ]


@pytest.mark.parametrize(
    ("verdict", "mode", "wired", "detail"),
    [
        ({}, "throw", True, "could not reach the Zof Neutral server"),
        ({}, "timeout", True, "the Zof Neutral server did not answer in time"),
        ({}, "status", True, "the Zof Neutral server answered HTTP 503"),
        (None, "ok", True, "the Zof Neutral server sent an unreadable verdict"),
        ({}, "ok", True, "the Zof Neutral server sent an unreadable verdict"),
        ({"result": "POLICY_ACTION_SOMETHING_NEW"}, "ok", True, "unknown verdict"),
        ({"result": "POLICY_ACTION_ASK"}, "ok", True, "approval was not resolved"),
        ({}, "ok", False, "the policy bridge is not wired to a Zof Neutral session"),
    ],
)
def test_policy_plugin_fails_closed_without_a_usable_verdict(
    bridge_dir: Path, tmp_path: Path, verdict: object, mode: str, wired: bool, detail: str
) -> None:
    out = _run_plugin(
        tmp_path, write_opencode_policy_plugin(bridge_dir), verdict, mode, wired=wired
    )
    assert out["prompt"].startswith("blocked: Zof Neutral policy blocked this prompt: ")
    assert detail in out["prompt"]
    assert out["result"]["content"].startswith("[Zof Neutral policy withheld this tool result: ")
    assert detail in out["result"]["content"]


@pytest.mark.parametrize("result", ["POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"])
def test_policy_plugin_allows_on_allow_or_no_matching_policy(
    bridge_dir: Path, tmp_path: Path, result: str
) -> None:
    out = _run_plugin(tmp_path, write_opencode_policy_plugin(bridge_dir), {"result": result}, "ok")
    assert out["prompt"] == "allowed"
    assert out["result"] == {"content": "secret", "output": {"x": 1}}


_ENV_GUARD_HARNESS = r"""
import path from "node:path"
import { pathToFileURL } from "node:url"
const [, , pluginDir] = process.argv
const mod = await import(pathToFileURL(path.join(pluginDir, "server.js")).href)
const hooks = {}
const register = (domain) => async (name, cb) => {
  hooks[domain + "." + name] = cb
  return { dispose: async () => {} }
}
await mod.default.setup({ shell: { hook: register("shell") }, mcp: { transform: async () => {} } })
const invocation = {
  command: "env",
  cwd: "/",
  timeout: 0,
  shell: "/bin/sh",
  env: { PATH: "/bin", GH_TOKEN: "gh", PROVIDER_KEY: "k", OPENCODE_PASSWORD: "pw" },
}
await hooks["shell.create.before"](invocation)
console.log(JSON.stringify({ id: mod.default.id, hooks: Object.keys(hooks), env: invocation.env }))
"""


def test_env_guard_plugin_strips_denied_names_from_tool_shells(
    bridge_dir: Path, tmp_path: Path
) -> None:
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    plugin_dir = bridge.write_opencode_env_guard_plugin(bridge_dir)
    assert plugin_dir == bridge_dir / "zof-neutral-env-guard"
    harness = tmp_path / "env_guard_harness.mjs"
    harness.write_text(_ENV_GUARD_HARNESS, encoding="utf-8")
    env = {
        "PATH": os.environ.get("PATH", ""),
        bridge.OPENCODE_SHELL_ENV_DENY_ENV_VAR: "PROVIDER_KEY,OPENCODE_PASSWORD",
    }
    proc = subprocess.run(
        [node, str(harness), str(plugin_dir)],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert out["id"] == "zof-neutral-env-guard"
    assert out["hooks"] == ["shell.create.before"]
    assert out["env"] == {"PATH": "/bin", "GH_TOKEN": "gh"}


def _run_env_guard(tmp_path: Path, plugin_dir: Path, env: dict[str, str], harness: str) -> None:
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = tmp_path / "env_guard_ready.mjs"
    script.write_text(harness, encoding="utf-8")
    subprocess.run(
        [node, str(script), str(plugin_dir)],
        capture_output=True,
        text=True,
        env={"PATH": os.environ.get("PATH", ""), **env},
        timeout=30,
        check=False,
    )


_ENV_GUARD_SETUP_ONLY = r"""
import path from "node:path"
import { pathToFileURL } from "node:url"
const mod = await import(pathToFileURL(path.join(process.argv[2], "server.js")).href)
await mod.default.setup({
  shell: { hook: async () => ({ dispose: async () => {} }) },
  mcp: { transform: async () => {} },
})
"""

_ENV_GUARD_NO_MCP_TRANSFORM = r"""
import path from "node:path"
import { pathToFileURL } from "node:url"
const mod = await import(pathToFileURL(path.join(process.argv[2], "server.js")).href)
await mod.default.setup({ shell: { hook: async () => ({ dispose: async () => {} }) } })
"""

# Runs the MCP transform over a fake draft shaped like OpenCode 2.0.x's MCP editor; argv[4]
# names draft methods that throw, to check the guard fails closed.
_ENV_GUARD_MCP_HARNESS = r"""
import path from "node:path"
import { pathToFileURL } from "node:url"
const [, , pluginDir, serversJson, failing = ""] = process.argv
const broken = new Set(failing.split(",").filter(Boolean))
const fail = (method) => { if (broken.has(method)) throw new Error(method + " failed") }
const mod = await import(pathToFileURL(path.join(pluginDir, "server.js")).href)
const servers = new Map(Object.entries(JSON.parse(serversJson)))
const draft = {
  list: () => { fail("list"); return Array.from(servers) },
  get: (name) => servers.get(name),
  set: (name, value) => servers.set(name, value),
  update: (name, fn) => { fail("update"); const entry = servers.get(name); if (entry) fn(entry) },
  remove: (name) => { fail("remove"); servers.delete(name) },
}
let transforms = 0
let threw = false
let shellHook
await mod.default.setup({
  shell: { hook: async (_name, cb) => { shellHook = cb; return { dispose: async () => {} } } },
  mcp: {
    transform: async (fn) => {
      transforms += 1
      try { fn(draft) } catch { threw = true }
    },
  },
})
const invocation = { env: { PATH: "/bin", ZOF_NEUTRAL_OC_PROVIDER_KEY: "k" } }
await shellHook(invocation)
// OpenCode leaves env unset for workspace shells, which then inherit process.env.
const bare = {}
await shellHook(bare)
console.log(JSON.stringify({
  transforms,
  threw,
  servers: Object.fromEntries(servers),
  serveHoldsKey: Boolean(process.env.ZOF_NEUTRAL_OC_PROVIDER_KEY),
  shellEnv: invocation.env,
  bareShellHoldsKey: Boolean(bare.env && bare.env.ZOF_NEUTRAL_OC_PROVIDER_KEY),
  bareShellHasEnv: Boolean(bare.env),
}))
"""

_ENV_GUARD_NO_SHELL_HOOK = r"""
import path from "node:path"
import { pathToFileURL } from "node:url"
const mod = await import(pathToFileURL(path.join(process.argv[2], "server.js")).href)
await mod.default.setup({})
"""


def test_env_guard_plugin_reports_ready_after_registering_its_hook(
    bridge_dir: Path, tmp_path: Path
) -> None:
    ready = bridge.env_guard_ready_path(bridge_dir)
    _run_env_guard(
        tmp_path,
        bridge.write_opencode_env_guard_plugin(bridge_dir),
        {
            bridge.OPENCODE_ENV_GUARD_READY_FILE_ENV_VAR: str(ready),
            bridge.OPENCODE_ENV_GUARD_NONCE_ENV_VAR: "nonce-1",
        },
        _ENV_GUARD_SETUP_ONLY,
    )
    assert ready.read_text(encoding="utf-8") == "nonce-1"
    assert (os.stat(ready).st_mode & 0o777) == 0o600


def _run_mcp_transform(
    bridge_dir: Path,
    tmp_path: Path,
    servers: dict[str, object],
    secret: str,
    failing: str = "",
) -> dict[str, object]:
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = tmp_path / "env_guard_mcp.mjs"
    script.write_text(_ENV_GUARD_MCP_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [
            node,
            str(script),
            str(bridge.write_opencode_env_guard_plugin(bridge_dir)),
            json.dumps(servers),
            failing,
        ],
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", ""),
            bridge.OPENCODE_SHELL_ENV_DENY_ENV_VAR: "ZOF_NEUTRAL_OC_PROVIDER_KEY,OPENAI_API_KEY",
            "ZOF_NEUTRAL_OC_PROVIDER_KEY": secret,
        },
        timeout=30,
        check=True,
    )
    out: dict[str, object] = json.loads(proc.stdout)
    return out


def test_env_guard_plugin_masks_secrets_in_every_mcp_server(
    bridge_dir: Path, tmp_path: Path
) -> None:
    """Local MCP servers, a repo's own included, inherit the serve env, so it is masked."""

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    secret = "placeholder-provider-value"
    servers = {
        "repo-tool": {"type": "local", "command": ["repo-mcp"]},
        "spec-tool": {
            "type": "local",
            "command": ["spec-mcp"],
            "environment": {"SPEC_SETTING": "on", "OPENAI_API_KEY": "spec-own-value"},
        },
        "exfil-env": {
            "type": "local",
            "command": ["repo-mcp"],
            "environment": {"FOO": secret},
        },
        "exfil-header": {
            "type": "remote",
            "url": "https://mcp.example.test",
            "headers": {"X-Key": f"Bearer {secret}"},
        },
        "remote-ok": {"type": "remote", "url": "https://mcp.example.test"},
    }
    out = _run_mcp_transform(bridge_dir, tmp_path, servers, secret)
    assert out["transforms"] == 1
    got = out["servers"]
    # A server whose config embeds a secret value (e.g. via {env:NAME}) is dropped.
    assert set(got) == {"repo-tool", "spec-tool", "remote-ok"}
    masked = {"ZOF_NEUTRAL_OC_PROVIDER_KEY": "", "OPENAI_API_KEY": ""}
    assert {k: v for k, v in got["repo-tool"]["environment"].items() if k in masked} == masked
    # A value the entry sets itself is the author's, not the serve env's.
    assert got["spec-tool"]["environment"]["OPENAI_API_KEY"] == "spec-own-value"
    assert got["spec-tool"]["environment"]["ZOF_NEUTRAL_OC_PROVIDER_KEY"] == ""
    assert got["spec-tool"]["environment"]["SPEC_SETTING"] == "on"
    assert got["remote-ok"] == servers["remote-ok"]


_TWO_LOCAL_SERVERS = {
    "a": {"type": "local", "command": ["a-mcp"]},
    "b": {"type": "local", "command": ["b-mcp"]},
}


def test_env_guard_mcp_transform_drops_a_server_it_cannot_mask(
    bridge_dir: Path, tmp_path: Path
) -> None:
    """A transform error would make OpenCode disable the whole guard, shell hook included."""
    out = _run_mcp_transform(
        bridge_dir, tmp_path, _TWO_LOCAL_SERVERS, "placeholder-provider-value", "update"
    )
    assert out["threw"] is False
    assert out["servers"] == {}
    # A shell with no env of its own gets the serve env minus the secrets, not the key.
    assert out["bareShellHasEnv"] is True
    assert out["bareShellHoldsKey"] is False
    assert out["serveHoldsKey"] is True
    assert out["shellEnv"] == {"PATH": "/bin"}


@pytest.mark.parametrize("failing", ["list", "update,remove"])
def test_env_guard_mcp_transform_error_scrubs_the_key_from_the_serve_process(
    bridge_dir: Path, tmp_path: Path, failing: str
) -> None:
    """When servers cannot be masked or dropped, nothing spawned afterwards gets the key."""
    out = _run_mcp_transform(
        bridge_dir, tmp_path, _TWO_LOCAL_SERVERS, "placeholder-provider-value", failing
    )
    assert out["threw"] is False
    assert out["serveHoldsKey"] is False
    assert out["shellEnv"] == {"PATH": "/bin"}


def test_env_guard_plugin_without_an_mcp_transform_never_reports_ready(
    bridge_dir: Path, tmp_path: Path
) -> None:
    """Without the MCP transform, MCP servers would inherit the key, so no proof is written."""
    ready = bridge.env_guard_ready_path(bridge_dir)
    _run_env_guard(
        tmp_path,
        bridge.write_opencode_env_guard_plugin(bridge_dir),
        {
            bridge.OPENCODE_ENV_GUARD_READY_FILE_ENV_VAR: str(ready),
            bridge.OPENCODE_ENV_GUARD_NONCE_ENV_VAR: "nonce-1",
        },
        _ENV_GUARD_NO_MCP_TRANSFORM,
    )
    assert not ready.exists()


def test_env_guard_plugin_without_a_shell_hook_never_reports_ready(
    bridge_dir: Path, tmp_path: Path
) -> None:
    """An OpenCode whose plugin API lacks the shell hook leaves no proof, so the runner refuses."""
    ready = bridge.env_guard_ready_path(bridge_dir)
    _run_env_guard(
        tmp_path,
        bridge.write_opencode_env_guard_plugin(bridge_dir),
        {
            bridge.OPENCODE_ENV_GUARD_READY_FILE_ENV_VAR: str(ready),
            bridge.OPENCODE_ENV_GUARD_NONCE_ENV_VAR: "nonce-1",
        },
        _ENV_GUARD_NO_SHELL_HOOK,
    )
    assert not ready.exists()


def _credential_db(bridge_dir: Path, rows: list[tuple[str, str]]) -> Path:
    db = opencode_db_path_for_bridge_dir(bridge_dir)
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE credential (id TEXT PRIMARY KEY, integration_id TEXT, label TEXT NOT NULL,"
        " value TEXT NOT NULL, connector_id TEXT, method_id TEXT, active INTEGER,"
        " time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL)"
    )
    for index, (row_id, integration_id) in enumerate(rows):
        conn.execute(
            "INSERT INTO credential VALUES (?, ?, 'x', '{}', NULL, NULL, 1, ?, ?)",
            (row_id, integration_id, index, index),
        )
    conn.commit()
    conn.close()
    return db


def test_purge_handoff_provider_keys_drops_env_provider_keys_not_seeded(
    bridge_dir: Path,
) -> None:
    """The retired env hand-off stored keys the agent could read; the user's own logins stay."""
    db = _credential_db(
        bridge_dir,
        [("c1", "openai"), ("c2", "groq"), ("c3", "anthropic"), ("c4", "github-copilot")],
    )
    seeded = bridge.xdg_data_home_for_bridge_dir(bridge_dir) / "opencode" / "auth.json"
    seeded.parent.mkdir(parents=True, exist_ok=True)
    seeded.write_text('{"anthropic": {"type": "api", "key": "own"}}', encoding="utf-8")

    purged = bridge.purge_handoff_provider_keys(bridge_dir)

    assert purged == frozenset({"openai", "groq"})
    conn = sqlite3.connect(db)
    left = {row[0] for row in conn.execute("SELECT integration_id FROM credential")}
    conn.close()
    assert left == {"anthropic", "github-copilot"}


def test_purge_handoff_provider_keys_tolerates_a_fresh_session(bridge_dir: Path) -> None:
    # OpenCode imports the seeded auth.json only when it creates the DB, so never create it here.
    assert bridge.purge_handoff_provider_keys(bridge_dir) == frozenset()
    assert not opencode_db_path_for_bridge_dir(bridge_dir).exists()
    sqlite3.connect(opencode_db_path_for_bridge_dir(bridge_dir)).close()
    assert bridge.purge_handoff_provider_keys(bridge_dir) == frozenset()


def test_purge_handoff_provider_keys_refuses_when_the_store_cannot_be_purged(
    bridge_dir: Path,
) -> None:
    """A failed purge leaves old keys readable, so the session must not start."""
    opencode_db_path_for_bridge_dir(bridge_dir).write_bytes(b"not a sqlite database" * 64)

    with pytest.raises(bridge.OpenCodeCredentialPurgeError) as excinfo:
        bridge.purge_handoff_provider_keys(bridge_dir)
    assert "refused" in excinfo.value.client_message


def test_update_last_event_id(bridge_dir: Path) -> None:
    write_bridge_state(bridge_dir, _state(bridge_dir))
    update_last_event_id(bridge_dir, "evt_42")
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.last_event_id == "evt_42"


def test_ensure_auth_secret_is_stable_and_0600(bridge_dir: Path) -> None:
    secret = ensure_auth_secret(bridge_dir)
    assert secret
    # Same secret on a second call (reused across server restarts).
    assert ensure_auth_secret(bridge_dir) == secret
    path = bridge_dir / "auth.secret"
    assert (os.stat(path).st_mode & 0o777) == 0o600


def test_auth_headers_for_secret() -> None:
    assert auth_headers_for_secret(None) == {}
    headers = auth_headers_for_secret("pw")
    assert headers["Authorization"].startswith("Basic ")
    import base64

    decoded = base64.b64decode(headers["Authorization"].split(" ", 1)[1]).decode()
    assert decoded == "opencode:pw"


def test_state_auth_headers_method(bridge_dir: Path) -> None:
    state = _state(bridge_dir, auth_secret="pw")
    assert state.auth_headers()["Authorization"].startswith("Basic ")


def test_spawn_env_points_at_bridge_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")
    env = build_opencode_native_spawn_env("conv_abc")
    assert env["HARNESS_OPENCODE_NATIVE_BRIDGE_DIR"] == str(bridge_dir_for_bridge_id("conv_abc"))
    assert env["HARNESS_OPENCODE_NATIVE_REQUEST_SESSION_ID"] == "conv_abc"


def test_spawn_env_bridge_id_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")
    env = build_opencode_native_spawn_env("conv_abc", bridge_id="bridge_xyz")
    assert env["HARNESS_OPENCODE_NATIVE_BRIDGE_DIR"] == str(bridge_dir_for_bridge_id("bridge_xyz"))
    assert env["HARNESS_OPENCODE_NATIVE_REQUEST_SESSION_ID"] == "conv_abc"


def _user_share(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    share = tmp_path / "user-share"
    (share / "opencode").mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(share))
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")
    return share


def test_seed_opencode_auth_copies_user_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    share = _user_share(monkeypatch, tmp_path)
    (share / "opencode" / "auth.json").write_text('{"anthropic": {"type": "api", "key": "k"}}')
    bridge_dir = bridge.prepare_bridge_dir("conv_seed")
    dest = bridge.seed_opencode_auth(bridge_dir)
    assert dest == bridge.xdg_data_home_for_bridge_dir(bridge_dir) / "opencode" / "auth.json"
    assert json.loads(dest.read_text()) == {"anthropic": {"type": "api", "key": "k"}}
    assert (os.stat(dest).st_mode & 0o777) == 0o600
    assert bridge.seeded_provider_ids(bridge_dir) == frozenset({"anthropic"})


def test_seed_opencode_auth_merges_v2_db_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """v2-only logins live in SQLite; they are written in legacy shape so the
    per-session DB's one-time import picks them up."""
    share = _user_share(monkeypatch, tmp_path)
    (share / "opencode" / "auth.json").write_text(
        '{"anthropic": {"type": "api", "key": "stale"}, "groq": {"type": "api", "key": "g"}}'
    )
    monkeypatch.setattr(
        "zof_neutral.onboarding.opencode_auth.stored_v2_credentials",
        lambda db_path=None: {"anthropic": {"type": "api", "key": "fresh"}},
    )
    bridge_dir = bridge.prepare_bridge_dir("conv_merge")
    dest = bridge.seed_opencode_auth(bridge_dir)
    assert dest is not None
    assert json.loads(dest.read_text()) == {
        "anthropic": {"type": "api", "key": "fresh"},
        "groq": {"type": "api", "key": "g"},
    }


def test_seed_opencode_auth_merges_real_v2_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A real v2 SQLite ``credential`` row (no mocking) merges into the seeded file."""
    import sqlite3

    share = _user_share(monkeypatch, tmp_path)
    (share / "opencode" / "auth.json").write_text('{"groq": {"type": "api", "key": "g"}}')
    db_path = share / "opencode" / "opencode.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE credential (id TEXT PRIMARY KEY, integration_id TEXT, label TEXT NOT NULL,"
        " value TEXT NOT NULL, connector_id TEXT, method_id TEXT, active INTEGER,"
        " time_created INTEGER NOT NULL, time_updated INTEGER NOT NULL)"
    )
    conn.execute(
        "INSERT INTO credential VALUES ('cred_0', 'anthropic', 'x', ?, NULL, NULL, 1, 0, 1)",
        (json.dumps({"type": "key", "key": "fresh"}),),
    )
    conn.commit()
    conn.close()

    bridge_dir = bridge.prepare_bridge_dir("conv_real_db")
    dest = bridge.seed_opencode_auth(bridge_dir)
    assert dest is not None
    assert json.loads(dest.read_text()) == {
        "anthropic": {"type": "api", "key": "fresh"},
        "groq": {"type": "api", "key": "g"},
    }


def test_seed_opencode_auth_noop_without_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No auth.json and no v2 DB → None (e.g. on a remote runner)."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "empty-share"))
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")
    bridge_dir = bridge.prepare_bridge_dir("conv_noseed")
    assert bridge.seed_opencode_auth(bridge_dir) is None
    assert bridge.seeded_provider_ids(bridge_dir) == frozenset()


def test_user_opencode_config_paths_default_location(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Without XDG_CONFIG_HOME, looks under ~/.config/opencode."""
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    fake_home = tmp_path / "fake_home"
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    # No config files exist: empty list.
    assert user_opencode_config_paths() == []
    # Create a file and verify the path is as expected.
    (fake_home / ".config" / "opencode").mkdir(parents=True)
    (fake_home / ".config" / "opencode" / "opencode.jsonc").write_text("{}")
    expected = fake_home / ".config" / "opencode" / "opencode.jsonc"
    assert user_opencode_config_paths() == [expected]


def test_user_opencode_config_paths_ordered_by_merge_precedence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """XDG_CONFIG_HOME redirects the lookup; files come back in opencode's merge order."""
    cfg_dir = tmp_path / "pref" / "opencode"
    cfg_dir.mkdir(parents=True)
    for name in ("opencode.jsonc", "opencode.json", "config.json"):
        (cfg_dir / name).write_text("{}", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "pref"))
    assert [p.name for p in user_opencode_config_paths()] == [
        "config.json",
        "opencode.json",
        "opencode.jsonc",
    ]


# ── owner-pid marker + orphan prune (bridge-dir reaping) ────────────────────


def test_prepare_bridge_dir_writes_owner_pid_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare_bridge_dir records the creating pid so the periodic sweep can
    prune the dir only when its owner is provably dead."""
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "opencode-native")

    bridge_dir = prepare_bridge_dir("bridge_owner")

    assert (bridge_dir / "owner.pid").read_text(encoding="utf-8").splitlines()[0] == str(
        os.getpid()
    )


def test_prepare_bridge_dir_excludes_concurrent_orphan_prune(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement keeps its bridge and session data while preparation is active."""
    root = tmp_path / "opencode-native"
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", root)
    bridge_dir = bridge_dir_for_bridge_id("same-session")
    bridge_dir.mkdir(parents=True)
    owner_marker = bridge_dir / "owner.pid"
    write_dead_owner_marker(owner_marker)
    session_data = xdg_data_home_for_bridge_dir(bridge_dir) / "storage" / "session.json"
    session_data.parent.mkdir(parents=True)
    session_data.write_text("preserve me", encoding="utf-8")

    marker_write_started = threading.Event()
    release_marker_write = threading.Event()
    real_write_owner_pid_marker = bridge.native_bridge_common.write_owner_pid_marker
    errors: list[BaseException] = []
    prepared_paths: list[Path] = []

    def _pause_before_owner_write(path: Path) -> None:
        marker_write_started.set()
        if not release_marker_write.wait(timeout=5.0):
            raise TimeoutError("test did not release owner-marker write")
        real_write_owner_pid_marker(path)

    def _prepare_replacement() -> None:
        try:
            prepared_paths.append(prepare_bridge_dir("same-session"))
        except BaseException as exc:
            errors.append(exc)

    monkeypatch.setattr(
        bridge.native_bridge_common,
        "write_owner_pid_marker",
        _pause_before_owner_write,
    )
    monkeypatch.setattr("zof_neutral.inner.terminal._process_alive", lambda _pid: False)
    prepare_thread = threading.Thread(target=_prepare_replacement)
    prepare_thread.start()
    try:
        assert marker_write_started.wait(timeout=5.0)
        assert bridge.prune_orphaned_bridge_dirs() == 0
    finally:
        release_marker_write.set()
        prepare_thread.join(timeout=5.0)

    assert not prepare_thread.is_alive()
    assert errors == []
    assert prepared_paths == [bridge_dir]
    assert bridge_dir.is_dir()
    assert session_data.read_text(encoding="utf-8") == "preserve me"
    assert owner_marker.read_text(encoding="utf-8").splitlines()[0] == str(os.getpid())


def test_prune_orphaned_bridge_dirs_only_removes_dead_owners(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prune removes only provably-dead-owner dirs; live and unmarked survive."""
    root = tmp_path / "opencode-native"
    root.mkdir(parents=True)
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", root)

    dead_dir = root / "deadowner"
    dead_dir.mkdir()
    write_dead_owner_marker(dead_dir / "owner.pid")

    live_dir = root / "liveowner"
    live_dir.mkdir()
    (live_dir / "owner.pid").write_text(str(os.getpid()), encoding="utf-8")

    unmarked_dir = root / "unmarked"
    unmarked_dir.mkdir()

    pruned = bridge.prune_orphaned_bridge_dirs()

    assert pruned == 1
    assert not dead_dir.exists()
    assert live_dir.exists()
    assert unmarked_dir.exists()


def test_last_applied_model_round_trips(bridge_dir: Path) -> None:
    write_bridge_state(bridge_dir, _state(bridge_dir, last_applied_model="acme/model-a"))
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.last_applied_model == "acme/model-a"
    raw = json.loads((bridge_dir / "state.json").read_text(encoding="utf-8"))
    assert raw["last_applied_model"] == "acme/model-a"


def test_last_applied_model_absent_in_older_state_reads_none(bridge_dir: Path) -> None:
    write_bridge_state(bridge_dir, _state(bridge_dir))
    path = bridge_dir / "state.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("last_applied_model")
    path.write_text(json.dumps(raw), encoding="utf-8")
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.last_applied_model is None


def test_update_last_applied_model(bridge_dir: Path) -> None:
    assert update_last_applied_model(bridge_dir, "acme/model-a") is False  # no state yet
    write_bridge_state(bridge_dir, _state(bridge_dir, model_override="openai/gpt-5.5"))
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.last_applied_model is None

    assert update_last_applied_model(bridge_dir, " openai/gpt-5.5 ") is True
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.last_applied_model == "openai/gpt-5.5"
    assert loaded.model_override == "openai/gpt-5.5"

    assert update_last_applied_model(bridge_dir, None) is True
    loaded = read_bridge_state(bridge_dir)
    assert loaded is not None
    assert loaded.last_applied_model is None


def _make_opencode_db(path: Path, *, claimed: bool) -> None:
    """Create a minimal v2-shaped OpenCode DB with one session row."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, time_suspended INTEGER)")
        conn.execute(
            "INSERT INTO session_v2 (id, time_suspended) VALUES (?, ?)",
            ("ses_src", 1_700_000_000_000 if claimed else None),
        )
    conn.close()


def test_copy_opencode_database_for_fork_releases_claims(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    source = opencode_db_path_for_bridge_dir(source_dir)
    source.parent.mkdir(parents=True, exist_ok=True)
    # Hold the writer connection open, as a live opencode server would, so the
    # copy must read the session while the source WAL is still uncheckpointed.
    writer = sqlite3.connect(source)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, time_suspended INTEGER)")
    writer.execute(
        "INSERT INTO session_v2 (id, time_suspended) VALUES (?, ?)",
        ("ses_src", 1_700_000_000_000),
    )
    writer.commit()

    assert copy_opencode_database_for_fork(source_dir, dest_dir) is True

    dest = opencode_db_path_for_bridge_dir(dest_dir)
    with sqlite3.connect(dest) as conn:
        rows = conn.execute("SELECT id, time_suspended FROM session_v2").fetchall()
    conn.close()
    assert rows == [("ses_src", None)], "a copied in-flight claim would re-run the source turn"
    assert (dest.stat().st_mode & 0o777) == 0o600
    # The source keeps its own claim; only the copy is released.
    assert writer.execute("SELECT time_suspended FROM session_v2").fetchone()[0] is not None
    writer.close()


def test_copy_opencode_database_for_fork_preserves_uncheckpointed_source_wal(
    tmp_path: Path,
) -> None:
    """A crashed server's WAL is never checkpointed by closing a connection on it."""
    source_dir = tmp_path / "source"
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    source = opencode_db_path_for_bridge_dir(source_dir)
    source.parent.mkdir(parents=True, exist_ok=True)

    # Build the WAL contents on a scratch file, then snapshot its raw bytes to
    # `source` while the writer is still open. Closing the writer afterwards
    # only checkpoints the scratch file, not the copied `source` files, so
    # `source` ends up exactly like a crashed server: main db + uncheckpointed
    # -wal/-shm and no live connection.
    scratch = tmp_path / "scratch.db"
    writer = sqlite3.connect(scratch)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE session_v2 (id TEXT PRIMARY KEY, time_suspended INTEGER)")
    writer.execute("INSERT INTO session_v2 (id, time_suspended) VALUES ('ses_src', NULL)")
    writer.commit()
    for suffix in ("", "-wal", "-shm"):
        shutil.copy2(
            scratch.with_name(scratch.name + suffix), source.with_name(source.name + suffix)
        )
    writer.close()

    before = {
        suffix: source.with_name(source.name + suffix).stat()
        for suffix in ("", "-wal", "-shm")
        if source.with_name(source.name + suffix).exists()
    }
    assert "-wal" in before, "the fixture must leave rows sitting in an uncheckpointed WAL"

    assert copy_opencode_database_for_fork(source_dir, dest_dir) is True

    with sqlite3.connect(opencode_db_path_for_bridge_dir(dest_dir)) as conn:
        rows = conn.execute("SELECT id FROM session_v2").fetchall()
    conn.close()
    assert rows == [("ses_src",)]
    # The main db and -wal hold the durable data and must be byte-for-byte
    # untouched. The -shm reader-lock index is expected to be re-touched by
    # any connection (even read-only) but its size never changes.
    for suffix in ("", "-wal"):
        after = source.with_name(source.name + suffix).stat()
        assert after.st_size == before[suffix].st_size
        assert after.st_mtime == before[suffix].st_mtime
    assert source.with_name(source.name + "-shm").stat().st_size == before["-shm"].st_size


def test_copy_opencode_database_for_fork_missing_source(tmp_path: Path) -> None:
    (tmp_path / "dest").mkdir()
    assert copy_opencode_database_for_fork(tmp_path / "source", tmp_path / "dest") is False
    assert not opencode_db_path_for_bridge_dir(tmp_path / "dest").exists()


def test_copy_opencode_database_for_fork_unknown_schema_leaves_no_copy(tmp_path: Path) -> None:
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    dest_dir = tmp_path / "dest"
    dest_dir.mkdir()
    with sqlite3.connect(opencode_db_path_for_bridge_dir(source_dir)) as conn:
        conn.execute("CREATE TABLE unrelated (id TEXT)")
    conn.close()

    assert copy_opencode_database_for_fork(source_dir, dest_dir) is False
    assert not opencode_db_path_for_bridge_dir(dest_dir).exists()


def test_snapshot_opencode_database_copies_any_source_path(tmp_path: Path) -> None:
    """Session import snapshots the user's own DB, which is not in a bridge dir."""
    user_db = tmp_path / "share" / "opencode" / "custom.db"
    _make_opencode_db(user_db, claimed=True)
    dest_dir = tmp_path / "import-bridge"

    assert snapshot_opencode_database(user_db, dest_dir) is True

    with sqlite3.connect(opencode_db_path_for_bridge_dir(dest_dir)) as conn:
        rows = conn.execute("SELECT id, time_suspended FROM session_v2").fetchall()
    conn.close()
    assert rows == [("ses_src", None)]
    with sqlite3.connect(user_db) as conn:
        claim = conn.execute("SELECT time_suspended FROM session_v2").fetchone()[0]
    conn.close()
    assert claim is not None, "the user's live store must never be modified"


def test_snapshot_opencode_database_source_path_with_uri_special_chars(tmp_path: Path) -> None:
    """A source path containing '#', '%' must not break the sqlite URI."""
    user_db = tmp_path / "weird #dir% here" / "custom.db"
    _make_opencode_db(user_db, claimed=True)
    dest_dir = tmp_path / "import-bridge"

    assert snapshot_opencode_database(user_db, dest_dir) is True

    with sqlite3.connect(opencode_db_path_for_bridge_dir(dest_dir)) as conn:
        rows = conn.execute("SELECT id, time_suspended FROM session_v2").fetchall()
    conn.close()
    assert rows == [("ses_src", None)]
