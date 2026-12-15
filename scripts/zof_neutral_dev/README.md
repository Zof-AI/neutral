# zof-neutral-dev

Dev tooling for Zof Neutral, in one binary with four surfaces:

1. A per-repo dev **pod supervisor** (bare `zof-neutral-dev`) — the default.
2. **Install management** (`zof-neutral-dev install`/`update`/`check`) — install
   and keep a git-based zof-neutral up to date. See
   [Managing your zof-neutral install](#managing-your-zof-neutral-install). These
   need no checkout and run anywhere.
3. **A zof-neutral passthrough** (`zof-neutral-dev zof-neutral …`) — run any zof-neutral command
   against the current checkout's pod, with the pod's isolated env applied.
   See [Running zof-neutral commands](#running-zof-neutral-commands).
4. **A remote UI** (`zof-neutral-dev ui`) — run only this checkout's UI against any
   server, local or remote. See [Remote UI](#remote-ui).

## Pod supervisor

A per-repo dev **pod** supervisor, as a single long-running terminal UI. It
replaces the three-terminal local dev flow (`zof-neutral server`, `zof-neutral host`,
`pnpm run dev`) with one process that:

- runs each checkout in an **isolated pod** — its own state dir, database,
  artifacts, logs, and auto-allocated ports — so multiple worktrees never
  collide;
- **supervises** the backend server, the host daemon, and the Vite frontend,
  restarting any that crash (with backoff);
- **reloads the backend** (server → host) when you edit `packages/neutral/src/zof_neutral/**/*.py`;
  gitignored files under `packages/neutral/src/zof_neutral/` (e.g. the build-time `_build_info.py`) are
  skipped so generated churn doesn't reload; the frontend self-reloads through
  Vite HMR;
- **prefills ten example conversations** after the OSS server first becomes
  healthy, giving UI and API work realistic short, multi-turn, and tool-call
  transcripts;
- gives you **per-process log panes** plus a combined view, each a `less`-style
  pager with wrap and search (see [Keys](#keys)).

## Build & run

Requires the repo's usual dev prerequisites (`uv` for Python, `pnpm` for the
web UI) plus a Rust toolchain.

```bash
cd scripts/zof_neutral_dev
cargo run            # launches the TUI for the surrounding checkout
```

Run it from anywhere inside the checkout — it walks up to the repo root
(the `.jj`/`.git` marker) and requires `packages/neutral/src/zof_neutral/` and
`apps/web/` to be present. Build a release binary with `cargo build --release`
(lands at `target/release/zof-neutral-dev`).

## What it starts

| Process | Command | Notes |
|---|---|---|
| server | `uv run zof-neutral --log-to-stderr server --host 127.0.0.1 --port <p> --database-uri … --artifact-location …` | Waited on via `GET /health`. |
| host   | `uv run zof-neutral --log-to-stderr host --server http://127.0.0.1:<p>` | Started once the server is healthy. |
| vite   | `pnpm run dev --host <host> --port <p> --strictPort` (cwd `apps/web/`) | `ZOF_NEUTRAL_URL` points its proxy at the pod's server. |

Before Vite starts (and on a manual Vite restart), zof-neutral-dev runs `pnpm install`
in `apps/web/` when needed — `node_modules/` is missing, or `package.json` /
`pnpm-lock.yaml` is newer than it — so a fresh checkout or a new dependency
doesn't make Vite fail its dependency scan. Output streams into the `vite` pane.

Once Vite begins serving, zof-neutral-dev opens the `ui` URL shown in the header in
your default browser. If the platform browser launcher is unavailable, startup
continues and the combined log tells you to open that URL manually.

## Isolation

Only Zof Neutral's own state is isolated per pod — enough that concurrent pods
never share a database, server pidfile, or `config.yaml` — via
`ZOF_NEUTRAL_DATA_DIR`, `ZOF_NEUTRAL_DATABASE_URI`, `ZOF_NEUTRAL_URL`, and
`ZOF_NEUTRAL_CONFIG_HOME`. Everything else (your real `HOME`, credentials, and
uv/pnpm caches) is inherited, because the agents Zof Neutral runs need it. This is
deliberately lighter than the hermetic `scripts/backend-smoke.sh` sandbox,
which repoints `HOME`/`XDG_*` to touch nothing real.

Each pod gets its own `config.yaml` under `<pod>/config/`, pointed to by
`ZOF_NEUTRAL_CONFIG_HOME`. On first create it's **seeded** from your real
`~/.zof-neutral/config.yaml` (if present) so the pod works out of the box — it
keeps your providers — after which the two are independent: server-config edits
inside a pod (via the UI or `zof-neutral config`) don't touch your real config.

The OSS pod also imports the curated JSONL transcripts under
`scripts/zof_neutral_dev/fixtures/conversations/` through `zof-neutral session import` once the
server is healthy. Versioned per-fixture markers in the pod make normal starts
and backend reloads idempotent. The imported rows remain ordinary conversations:
you can edit, archive, or delete them without zof-neutral-dev recreating them on the next
start. External process profiles are not seeded.

`--clean` wipes the pod dir, so the next run re-seeds both config and example
conversations.

The pod dir defaults to
`${XDG_CACHE_HOME:-~/.cache}/zof_neutral_dev/<repo-name>-<hash>/`, keyed to the
canonical checkout path. Per-process logs are written through to
`<pod>/logs/{server,host,vite}.log` for inspection outside the TUI.

## Options

```
--server-port <N>   Force the backend port (default: probe from 6767)
--vite-port <N>     Force the Vite port (default: probe from 5173)
--vite-host <ADDR>  Vite bind host (default: 127.0.0.1; use 0.0.0.0 for LAN access)
--trust-lan-origins Trust this machine's LAN origins (for device testing)
--pod-dir <PATH>    Use a specific pod dir instead of the per-repo default
--no-vite           Backend + host only (no frontend)
--clean             Wipe the pod dir before starting
--debug             Log each watched file change and whether it reloads
```

`--vite-host 0.0.0.0` exposes the Vite dev server on all interfaces for device
testing. Vite still proxies API traffic to the pod backend through `127.0.0.1`.

### Testing from a phone or tablet

`--vite-host 0.0.0.0` alone lets a device load the UI, but the backend runs in
single-user local mode, where its CSRF/CSWSH guard trusts only loopback
origins. A device loads the UI at `http://<your-lan-ip>:<vite-port>`, so its
browser stamps that non-loopback origin on every request — and the guard then
rejects multipart uploads (403) and refuses the live WebSocket stream.

`--trust-lan-origins` fixes that: zof-neutral-dev enumerates this machine's LAN IPv4
addresses and trusts the matching `http://<ip>:<vite-port>` origins via the
server's `ZOF_NEUTRAL_WS_ALLOWED_ORIGINS` allowlist (merged with any value you
already export). It stays exact-match — only those origins are trusted, nothing
is disabled — so it's for dev pods, not deployed servers. The trusted origins
are printed in the combined log at startup.

```bash
zof-neutral-dev --vite-host 0.0.0.0 --trust-lan-origins
```

This covers IPv4 LAN addresses; mDNS `.local` hostnames and HTTPS origins are
not auto-trusted (add those to `ZOF_NEUTRAL_WS_ALLOWED_ORIGINS` yourself).

## Keys

The log pane is a `less`-style pager, so the movement and search keys should
feel familiar.

| Key | Action |
|---|---|
| `1` / `2` / `3` / `0` | Focus server / host / vite / combined pane |
| `Tab` | Cycle panes |
| `j` / `k` (or `↓` / `↑`) | Scroll one line |
| `f` / `Space` / `PgDn` (or `b` / `PgUp`) | Page forward / back one window |
| `d` / `u` | Half-page forward / back |
| `g` / `G` | Jump to top / bottom (bottom re-follows the tail) |
| `F` | Toggle follow-tail (like `less +F`) |
| `w` | Toggle line wrap (on by default) |
| `/` `?` | Search forward / back — type, `Enter` to jump, `Esc` to cancel |
| `n` / `N` | Next / previous match |
| `r` | Restart the focused process: server alone on the server tab, Vite alone on the Vite tab; host tab and combined view restart server then host |
| `R` | Restart the backend (server then host) |
| `c` | Clear the focused pane |
| `q` / `Ctrl-C` | Quit and tear down all processes |

## Running zof-neutral commands

`zof-neutral-dev zof-neutral …` runs any zof-neutral command against the current checkout's
pod, via `uv run zof-neutral …`, with the pod's isolated env applied
(`ZOF_NEUTRAL_DATA_DIR`, `ZOF_NEUTRAL_DATABASE_URI`, `ZOF_NEUTRAL_CONFIG_HOME`,
`ZOF_NEUTRAL_URL`). It resolves the same repo root and pod dir the supervisor
uses, so a command talks to the pod's database and config — and `ZOF_NEUTRAL_URL`
points at a running supervisor's server when one is up.

```bash
zof-neutral-dev zof-neutral agent run "fix the flaky test"
zof-neutral-dev zof-neutral config show
zof-neutral-dev --pod-dir /tmp/x zof-neutral agent list   # target a specific pod
```

Everything after the subcommand is forwarded verbatim to zof-neutral. It runs in
the foreground (inheriting your stdio) and exits with zof-neutral's status code.
It acquires **no** lock, so it coexists with a running supervisor — the common
case: the server is up and you issue a command against it. Use `--` to pass
flags that look like zof-neutral-dev's own:

```bash
zof-neutral-dev zof-neutral -- --verbose agent run …
```

Supervisor-only flags (`--server-port`, `--clean`, `--no-vite`, …) don't apply
to the passthrough; only `--pod-dir` is shared.

## Remote UI

`zof-neutral-dev ui` (or `just dev ui`) runs only this checkout's Vite UI, proxied to
an existing server. Nothing local is started: no backend, host, or pod.

```bash
zof-neutral-dev ui                                   # pick a recent server or enter a URL
zof-neutral-dev ui --server http://localhost:9000    # connect directly
zof-neutral-dev ui --server 'https://<workspace-host>/?o=<org-id>' --databricks-profile <name>
zof-neutral-dev ui --prod --server http://localhost:9000   # production build via `vite preview`
zof-neutral-dev ui --https                           # serve over HTTPS + HTTP/2 (self-signed localhost cert)
```

`--https` creates a self-signed localhost certificate in
`${XDG_CACHE_HOME:-~/.cache}/zof_neutral_dev/dev-tls/`, valid for 825 days and renewed
a day before it expires, and serves the UI over HTTPS, which Vite pairs with
HTTP/2. Accept the browser warning, or swap in a trusted `cert.pem`/`key.pem`
(e.g. from `mkcert localhost 127.0.0.1`); Electron has no way past the warning,
so it needs a trusted pair. Vite still talks to the server over HTTP/1.1.

- For a Databricks workspace, use the workspace URL. The proxy fills in the
  `/api/2.0/omnigent` mount and sends a `?o=<org-id>` selector as the
  `X-Databricks-Org-Id` header.
- Tokens come from `databricks auth token`, matched by host or taken from
  `--databricks-profile`, and are re-minted before they expire. An inherited
  `ZOF_NEUTRAL_AUTH_TOKEN` is ignored, and URLs with credentials or query
  parameters other than `?o=` are rejected, so neither reaches another server
  or the history file.
- The picker lists the last 10 servers, most recent first, and always ends with
  "Enter a new URL…". With no history it asks for a URL. Each server keeps the
  profile last used with it (`--databricks-profile ""` clears it). The list is stored in
  `${XDG_CACHE_HOME:-~/.cache}/zof_neutral_dev/recent-servers.json`.
- Vite runs in the foreground with `--open`, so its own shortcuts work (`h`
  lists them). It runs `pnpm install` first when web deps are missing or stale.
- `--prod` runs `vite build` with the same server env, so the workspace flag is
  inlined, into the pod dir's `web-ui-prod-<server-hash>/`, then serves it with `vite preview`.

## Managing your zof-neutral install

For people who *run* zof-neutral (installed from git via `uv tool install`) rather
than develop it. This wraps the fiddly PEP 508 install syntax and adds a daily
update check — filling a gap, since zof-neutral's own update notice only works for
PyPI-wheel installs and skips git installs.

These subcommands manage the global tool and work from **any directory**
(no checkout needed).

```
zof-neutral-dev install     # uv tool install zof-neutral from git (databricks extra, main)
zof-neutral-dev update      # reinstall the latest of the tracked ref/extras
zof-neutral-dev check       # check for an update; prompt to update on a TTY
zof-neutral-dev refresh     # refresh the check cache from the network (usually detached)
zof-neutral-dev shell-hook  # print the daily-check snippet for your shell rc
```

`install` options: `--ref <branch/tag/sha>` (default `main`), `--extra <name>`
(repeatable; defaults to `databricks`), `--no-default-extra` (install with no
extras), `--repo <url>`. The choice is saved to
`${XDG_CONFIG_HOME:-~/.config}/zof_neutral_dev/install.toml` so `update` reuses it.

Installing from git **builds the web UI from source**, so Node 22+/pnpm must be
on PATH (the PyPI wheel ships the UI prebuilt; the git install does not).
`zof-neutral-dev install` fails early with a clear message if `uv` or `pnpm` is missing.

### Daily update check

Append the hook to your shell rc once to be told, at most once a day, when a
newer `main` commit is available — and be offered to update on the spot:

```bash
zof-neutral-dev shell-hook >> ~/.zshrc     # or ~/.bashrc
```

The snippet itself guards on `command -v zof-neutral-dev`, so it's a no-op in shells
where zof-neutral-dev isn't on PATH — nothing to fail. (Appending the snippet is
preferred over `eval "$(zof-neutral-dev shell-hook)"`: the latter would run zof-neutral-dev on
every shell startup and print a "command not found" error whenever zof-neutral-dev is
absent.)

On each interactive shell it runs `zof-neutral-dev check --quiet`, which reads a cached
result (`${XDG_CACHE_HOME:-~/.cache}/zof_neutral_dev/zof-neutral-check.json`) and, when
stale (>24h), refreshes it in a detached background process — so shell startup
never blocks on the network. When a newer commit is available it prints a notice
and, on a terminal, prompts `Update zof-neutral now? [y/N]`; on yes it runs
`zof-neutral-dev update` in the foreground. Declining suppresses that same commit until
a newer one lands. Set `ZOF_NEUTRAL_NO_UPDATE_CHECK` in your environment if you want
to silence zof-neutral's own separate notice.

# External process profiles

Integrations that embed the Zof Neutral server in another repository can reuse
the supervisor without copying it:

```bash
zof-neutral-dev --profile path/to/zof-neutral-dev.toml
```

The profile supplies the server, optional host, Vite, and optional dependency
preparation commands plus the backend and web directories. Command arguments
may contain `{server_port}`, `{vite_port}`, `{vite_host}`, `{pod_dir}`, and
`{repo_root}`. Environment variables from the launching integration are
inherited; `ZOF_NEUTRAL_URL` is set to the isolated backend as usual.
