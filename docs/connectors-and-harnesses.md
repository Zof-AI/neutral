# Connectors and harnesses

Workspace connectors (Settings > Connectors) never reach a harness as their own MCP server.
Every harness gets them through Zof Neutral's own `zof-neutral` server, so the server applies
the workspace's allow / ask / block rules, approvals and audit to every call, whichever harness
runs the room.

| Harness | How connector tools arrive | MCP servers from the user's own CLI config |
| --- | --- | --- |
| Claude (`claude-native`, `claude-sdk`) | `zof-neutral` relay (`serve-mcp`) | Inherited unless `mcp.inherit: false`; per-server off switch |
| Codex (`codex-native`, `codex`) | `zof-neutral` relay (`serve-mcp`) | Inherited unless `mcp.inherit: false`; per-server off switch |
| OpenCode (`opencode-native`) | `zof-neutral` relay (`serve-mcp`) | Not inherited; only agent-declared servers and the relay |
| Qwen (`qwen-native`) | `zof-neutral` relay (`serve-mcp`) from a per-session `--mcp-config` | Not managed by Zof Neutral |
| Pi (`pi-native`) | Tools registered by the Zof Neutral extension; each call goes to `POST /v1/sessions/{id}/mcp` | Pi has no MCP servers of its own |

A connector tool appears as `<connector>__<tool>` (for example `example__read`). Tools whose
rule is block are left out of the list, and a call to one is refused by the server.

Inheritance for Claude and Codex is set in the user's `config.yaml` with `mcp: {inherit: false,
allow: [names]}`, globally or under `harness.<id>.mcp`. `zof-neutral` is always allowed.

## Tool lists stay current

The server re-lists each connector's tools every 6 hours in a background loop (no external
cron). It lists as the shared account when sharing is on (no fallback if its key is missing).
Otherwise it lists as the member who connected most recently and still has an account, then the
admin who added the connector. With none of these it records `no_account` and checks again on
the next tick. The tool names that account sees are shown to every member; each member's calls
still use their own account. A new tool, or one whose input schema, title, description or
annotations changed, goes back to its default rule and waits for review. If a
list cannot be refreshed, the old list stays, the connector's health shows the error, and once
the list is older than 72 hours every call to the connector is blocked until a refresh succeeds.

`packages/neutral/tests/harnesses/test_connectors_reach_relay.py` checks the OpenCode, Pi and Qwen paths without
a model.
