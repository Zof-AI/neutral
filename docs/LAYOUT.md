# Where the code lives

| Folder | What is in it |
| --- | --- |
| `apps/web/` | The web app |
| `apps/desktop/` | The desktop app (Electron) |
| `apps/mobile/` | The iOS and Android apps |
| `apps/vscode/` | The VS Code extension |
| `packages/neutral/src/zof_neutral/` | The server, the host, the runner and the command line |
| `packages/neutral/tests/` | Their tests |
| `packages/sdk-python/`, `packages/sdk-ui/` | The Python client and the terminal UI kit |
| `packages/slack/`, `packages/web-extension/` | The Slack app and the kit for web extensions |
| `docs/`, `examples/`, `deploy/` | Guides, sample agents, and Docker, Kubernetes and cloud set-ups |
| `scripts/`, `scripts/dev/` | Install, release and development tools |

`pyproject.toml`, `setup.py` and `uv.lock` stay at the top, so installing from the Git URL works as
before.

## Inside `zof_neutral`

| Package | What is in it |
| --- | --- |
| `cli.py`, `repl/` | Every `zof-neutral` command, and the terminal chat |
| `server/` | The HTTP server and its routes |
| `host/` | The process that connects a computer to a server |
| `runner/`, `runtime/` | Runs a session's agent, and the agent runtime |
| `harnesses/`, `native/` | What Neutral knows about each coding agent, and what the ones with their own terminal share |
| `inner/` | The executor for each coding agent |
| `sandbox/`, `onboarding/sandboxes/` | The sandbox on this computer, and hosts in cloud sandboxes |
| `models/` | Model catalogue, routing and gateways. `models/llms/` holds the clients |
| `stores/`, `db/` | Saved data, and the database schema with its migrations |
| `tools/` | Tools an agent can call |
| `workspace/` | Files, search and spaces |
| `zof/` | The connection to Zof |
| `telemetry/`, `util/` | Logs and crash reports, and small helpers |

Some modules still sit directly in `zof_neutral/`; they move into these folders later.
Tests mirror these folders where they can. Some older test folders keep their earlier names.

## Old import paths

Modules that moved still import from their old path, with a `DeprecationWarning` that names the new
one. This lasts until 1.0. `zof_neutral/_moved_modules.py` lists every move. Saved settings that hold
an old path keep working too.

Changed a module's place? Add it to that table, so plugins and saved settings don't break.
