# Zof Neutral — docker-compose stack

Run the server as a self-contained Docker stack on any host: your
laptop, a VPS, an EC2 instance, a home server, anywhere `docker
compose` runs.

The stack:
- `postgres` — persistent DB on a Docker volume
- `zof-neutral` — the server image (built from `../Dockerfile`)

Auth is in-process — the server has both header-proxy and native
OIDC modes built in (see [Multi-user mode](#multi-user-mode-oidc)
below). There is no separate auth-proxy container.

## Quickstart (single-user)

```bash
cd deploy/docker
./bootstrap.sh                          # mints POSTGRES_PASSWORD + cookie secret into .env
docker compose up -d
docker compose logs -f zof-neutral       # ctrl-c when boot is clean
```

`bootstrap.sh` is idempotent — re-running it leaves already-set secrets
alone. If you prefer to manage `.env` yourself, just `cp .env.example
.env` and edit `POSTGRES_PASSWORD` (and `ZOF_NEUTRAL_OIDC_COOKIE_SECRET`
if you're enabling OIDC) by hand.

Server is on http://localhost:8000. The web UI prints the CLI command
to launch a local runner against it. From your laptop:

```bash
zof-neutral run path/to/agent.yaml --server http://localhost:8000
```

Reset everything (drops the DB and the artifact store):

```bash
docker compose down -v
```

## Back up, upgrade, roll back

Two volumes belong together: `postgres-data` (accounts, chats, settings) and
`artifact-data` (uploads, the generated cookie secret, and the credential key when
`ZOF_NEUTRAL_CREDENTIAL_CIPHER=local`). Back up both at the same moment. With only
the database, saved credentials can't be read and uploads are gone.

**Pin a version.** The default tag, `latest`, changes under you. Choose a
[release](https://github.com/Zof-AI/neutral/releases) and set it in `.env`:

```dotenv
ZOF_NEUTRAL_IMAGE_TAG=vX.Y.Z
```

**Back up.** Run this in `deploy/docker`. It stops the server so the copies match,
stops at the first problem, and starts the server again either way:

```bash
(
  set -eu
  umask 077
  backup="backup/$(date +%Y-%m-%d-%H%M%S)"
  mkdir -p backup
  mkdir "$backup"
  trap 'docker compose up -d' EXIT
  docker compose stop zof-neutral
  docker compose exec -T postgres sh -c 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' < /dev/null > "$backup/database.dump"
  docker compose run --rm --no-deps -T zof-neutral tar --exclude=./.restoring --exclude=./.before-rollback -czf - -C /data . < /dev/null > "$backup/data.tar.gz"
  cp .env "$backup/env"
  [ ! -f zof.env ] || cp zof.env "$backup/zof.env"
  for file in database.dump data.tar.gz; do
    [ -s "$backup/$file" ] || { echo "$backup/$file is missing or empty" >&2; exit 1; }
  done
  docker compose exec -T postgres pg_restore -f /dev/null < "$backup/database.dump"
  tar -tzf "$backup/data.tar.gz" > /dev/null
  echo "Backup is complete: $backup"
)
```

Without the line "Backup is complete", don't rely on that folder. It holds passwords
and keys: keep it private, and off this machine. Copy in your `Caddyfile`,
`sandbox-docker.yaml` or override file too if you changed them. Files inside running
[Docker sandboxes](#docker-sandboxes) aren't included, so push that work first. With
an overlay, add its `-f` options to every `docker compose` command here.

**Upgrade.** Back up, read the release notes, change the tag in `.env`, then:

```bash
docker compose pull
docker compose up -d
docker compose logs -f zof-neutral
```

The new version updates the database when it starts.

**Roll back.** An older version won't open a newer database, so changing the tag
back isn't enough: restore the backup too. Everything added since that backup goes
away. Put your backup's folder in the first line; you need free space for a second
copy of your data:

```bash
(
  backup=backup/YYYY-MM-DD-HHMMSS
  set -eu
  for file in database.dump data.tar.gz; do
    [ -s "$backup/$file" ] || { echo "$backup/$file is missing or empty" >&2; exit 1; }
  done
  tar -tzf "$backup/data.tar.gz" > /dev/null
  docker compose up -d --wait postgres
  docker compose exec -T postgres pg_restore -f /dev/null < "$backup/database.dump"
  docker compose exec -T postgres sh -c 'dropdb --if-exists -U "$POSTGRES_USER" restoring && createdb -U "$POSTGRES_USER" restoring' < /dev/null
  docker compose exec -T postgres sh -c 'pg_restore --exit-on-error -U "$POSTGRES_USER" -d restoring' < "$backup/database.dump"
  docker compose run --rm --no-deps -T zof-neutral sh -ec '[ ! -e /data/.before-rollback ] || { echo "Delete the copy kept from your last rollback first" >&2; exit 1; }; rm -rf /data/.restoring; mkdir /data/.restoring; tar -xzf - -C /data/.restoring' < "$backup/data.tar.gz"
  docker compose stop zof-neutral
  docker compose exec -T postgres sh -c 'psql -1 -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d postgres -c "ALTER DATABASE \"$POSTGRES_DB\" RENAME TO before_rollback" -c "ALTER DATABASE restoring RENAME TO \"$POSTGRES_DB\""' < /dev/null
  docker compose run --rm --no-deps -T zof-neutral sh -ec 'cd /data; mkdir .before-rollback; find . -mindepth 1 -maxdepth 1 ! -name .restoring ! -name .before-rollback -exec mv -t .before-rollback {} +; find .restoring -mindepth 1 -maxdepth 1 -exec mv -t . {} +; rmdir .restoring' < /dev/null
  echo "Backup is restored"
)
```

The backup is checked and restored next to your current data, which is swapped out
only at the end. If it stops before "Backup is restored", fix the problem it shows
before you start the server.

Then set `ZOF_NEUTRAL_IMAGE_TAG` back to the old version in `.env`, run
`docker compose up -d`, sign in and check your chats. What you had before stays as the
database `before_rollback` and the folder `/data/.before-rollback`. Once you're sure,
delete both; the next rollback needs those names:

```bash
docker compose exec -T postgres sh -c 'dropdb -U "$POSTGRES_USER" before_rollback' < /dev/null
docker compose exec -T zof-neutral rm -rf /data/.before-rollback < /dev/null
```

**On a new machine,** first put `env` back as `.env`, then `zof.env` and any
`Caddyfile`, `sandbox-docker.yaml` or override file you changed, next to
`docker-compose.yaml`. Then use the rollback steps.

## Release features

Override release-feature defaults with comma-separated names in
`ZOF_NEUTRAL_FEATURES` in `.env`: a name enables a feature, and `-name` disables
it. Empty or unset uses the defaults. Then recreate the server container:

```dotenv
ZOF_NEUTRAL_FEATURES=usage_page
```

```bash
docker compose up -d
curl -s http://localhost:8000/v1/info | jq '.features'
```

Known keys and their lifecycle are documented in
[`docs/design/FEATURE_FLAGS.md`](../../docs/design/FEATURE_FLAGS.md). Unknown keys fail
server startup so a typo cannot silently produce the wrong rollout. To roll
back, add `-feature_name`, run `docker compose up -d` again, and reload the
web app. Runner overrides such as `-claude_osc_status` must also be set on
separately running hosts; restart their host/runners and launch fresh terminals.

## Extra built-in agents

`ZOF_NEUTRAL_BUILTIN_AGENT_DIRS` seeds extra agents that are always available
to every user. They are registered after the server's packaged native agents,
configured or locally available ACP agents, Debby, and Polly. It's a
colon-separated (`os.pathsep`) list of paths; each entry is either a
single-file agent spec (`some-agent.yaml`) or a bundle directory, and the
resulting agent's name is that path's file stem or directory name.

The path is resolved INSIDE the container, so bind-mount the host
directory that holds your spec(s) and point the env var at the mounted
path, not the host path. Neither the mount nor the env var is wired into
`docker-compose.yaml` by default — add both yourself:

```yaml
# In docker-compose.yaml, on the zof-neutral service:
    environment:
      ZOF_NEUTRAL_BUILTIN_AGENT_DIRS: "${ZOF_NEUTRAL_BUILTIN_AGENT_DIRS:-}"
    volumes:
      - artifact-data:/data
      - ./agents:/agents:ro    # host directory holding your agent spec(s)
```

```dotenv
# In .env:
ZOF_NEUTRAL_BUILTIN_AGENT_DIRS=/agents/my-agent.yaml
```

```bash
docker compose up -d
docker compose logs zof-neutral | grep "built-in agent"
```

A bad or missing path is logged and skipped rather than failing startup —
the packaged built-ins still seed. Registration runs once, at startup only
(there's no live reload). After editing a spec in an existing bind mount,
restart the service so startup seeding runs again:

```bash
docker compose restart zof-neutral
```

After adding or changing the mount, environment variable, or other Compose
configuration, recreate the service instead:

```bash
docker compose up -d --force-recreate zof-neutral
```

## Trimming the packaged built-in agents

`ZOF_NEUTRAL_SEEDED_AGENTS` is a comma-separated allowlist naming which packaged
built-ins the deployment keeps — the native CLI harnesses (`claude-native-ui`,
`codex-native-ui`, …), the builtin ACP rows, `polly` and `debby`. Leave it
unset to keep them all (the default). Set it to keep only what you name:

```dotenv
# Keep Claude Code, drop everything else packaged:
ZOF_NEUTRAL_SEEDED_AGENTS=claude-native-ui

# Keep nothing packaged — the picker offers only your own agents:
ZOF_NEUTRAL_SEEDED_AGENTS=
```

Names are the agent's slug, not its display label (`claude-native-ui`, not
"Claude Code"). `docker-compose.yaml` forwards the variable from `.env`
without a default, so leaving it out of `.env` keeps it unset (keep all)
rather than empty (keep none). Use `docker compose logs zof-neutral | grep
Suppressing` to see what a given value trimmed.

Agents from `ZOF_NEUTRAL_BUILTIN_AGENT_DIRS` are never filtered — pairing an
empty allowlist with your own specs is the supported way to run a picker that
offers only your agents.

Trimming hides, it never deletes. A packaged agent already seeded by an
earlier boot keeps its database row, so sessions bound to it keep working and
their history is untouched; only the new-session picker omits it. The native
CLI harness rows are always seeded, even when trimmed, because transcript
imports bind to them. Adding a name back to the allowlist brings it straight
back on the next restart. A built-in an older release seeded under a name this
release no longer packages (for example `devin`) is trimmed the same way.
If its stored bundle cannot be read, the row stays visible because startup
cannot rule out operator ownership.

Settings → Harnesses follows the allowlist too: it leaves out a native harness
whose agent is trimmed, unless an agent users can still pick runs on it, and
drops Harnesses from Settings when no harness is left.

Trimming is not access control: a hidden agent can still be read and launched
by its id through the API.

Built-ins are keyed by name. If an extra's file stem or directory name matches
an existing built-in, startup refreshes that stable row with the extra bundle;
it does not create a second agent. Use a distinct name unless that override is
intentional.

## Multi-user mode (accounts — default)

Built-in accounts auth: no IdP to register, no proxy to host.
This is the default — `docker compose up -d` brings it up with no
extra env wiring. No credentials are auto-generated. On first boot,
when no admin exists yet and none was pre-seeded, the server creates
nothing and prints:

```
→ No admin yet. Open <base_url> to create the first admin account (choose a username + password).
```

You then open the web UI's **Create admin** form (it appears while no
admin exists) and pick your own username + password.

For any deploy reachable through a public domain, also set the
external URL so the printed link and invite links resolve correctly:

```bash
# Add to .env (bootstrap.sh already minted the cookie secret for you):
ZOF_NEUTRAL_ACCOUNTS_BASE_URL=https://zof-neutral.example.com

docker compose up -d
docker compose logs zof-neutral      # shows the "No admin yet" line with your base URL
```

Once you've created the admin and signed in:

- Click your username in the top-right → **Members** → **Invite member**.
- Share the single-use URL with the teammate; they pick their own
  username and password when they redeem it.
- Sign-out lives in the same account menu.

Headless deploy (CI, Cloud Run, etc.) where you can't reach the
Create-admin form? Pre-seed the admin password so first boot creates
the admin directly:

```bash
ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_PASSWORD=<your-strong-password>
```

### Locked out

If the only administrator forgets the password, set a new one on the server:

```bash
docker compose exec zof-neutral zof-neutral server reset-password <username>
```

It asks for the new password and never shows it. It works for any account and
ends that account's sign-ins, in the browser and on the command line. To script
it, send the password on standard input:

```bash
docker compose exec -T zof-neutral zof-neutral server reset-password <username> < password.txt
rm password.txt
```

Changing `ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_PASSWORD` later has no effect: it only
sets the first administrator's password.

`ZOF_NEUTRAL_ADMIN_CREDENTIALS_PATH` (set to `/data/admin-credentials`
in `docker-compose.yaml`) anchors the persistent state directory on
the `artifact-data` volume — it survives `docker compose restart` and
is deleted by `docker compose down -v`.

## Multi-user mode (OIDC)

Single-user mode trusts everyone who reaches the port and uses the
identity `"local"` for all requests. For a shared deploy, the server
has native OIDC support — it handles the full
login flow itself (`/auth/login`, `/auth/callback`, `/auth/logout`)
with a signed session cookie. No extra container, no Caddy basic-auth
shim, no oauth2-proxy.

### Walkthrough: GitHub OAuth (easiest to register)

1. **Register the OAuth app.** Go to
   https://github.com/settings/developers → New OAuth App. Set the
   callback to `https://<your-host>/auth/callback` (HTTPS is
   strongly recommended; GitHub permits HTTP for testing but warns).

2. **Mint a cookie secret.** `./bootstrap.sh` already did this on the
   quickstart path — `ZOF_NEUTRAL_OIDC_COOKIE_SECRET` is set in your
   `.env`. If you skipped it, run `openssl rand -hex 32` and paste the
   value yourself.

3. **Edit `.env`:**
   ```bash
   ZOF_NEUTRAL_AUTH_PROVIDER=oidc
   ZOF_NEUTRAL_OIDC_ISSUER=https://github.com
   ZOF_NEUTRAL_OIDC_CLIENT_ID=Iv1.abc123…
   ZOF_NEUTRAL_OIDC_CLIENT_SECRET=…
   ZOF_NEUTRAL_OIDC_REDIRECT_URI=https://zof-neutral.example.com/auth/callback
   # ZOF_NEUTRAL_OIDC_COOKIE_SECRET is already set by bootstrap.sh — leave it alone.
   ```

4. **Bring it up.**
   ```bash
   docker compose up -d
   ```

   The server will fail loud at startup if any required OIDC env var
   is missing — check `docker compose logs zof-neutral` if it doesn't
   come up.

5. **Visit the URL** → you should be redirected to GitHub to log in,
   then back to the web UI with a `__Host-ap_session` cookie set.

### Walkthrough: Google Workspace (with domain allowlist)

```bash
ZOF_NEUTRAL_AUTH_PROVIDER=oidc
ZOF_NEUTRAL_OIDC_ISSUER=https://accounts.google.com
ZOF_NEUTRAL_OIDC_CLIENT_ID=…apps.googleusercontent.com
ZOF_NEUTRAL_OIDC_CLIENT_SECRET=…
ZOF_NEUTRAL_OIDC_REDIRECT_URI=https://zof-neutral.example.com/auth/callback
ZOF_NEUTRAL_OIDC_COOKIE_SECRET=<64-hex-chars>
ZOF_NEUTRAL_OIDC_ALLOWED_DOMAINS=example.com,subsidiary.example.com
```

`ALLOWED_DOMAINS` is critical when the OAuth consent screen is
"External" — without it, any Google account on the planet can log in.

### Generic OIDC (Okta, Auth0, Keycloak, Entra ID)

For standard discovery, set `ZOF_NEUTRAL_OIDC_ISSUER` to your provider's issuer;
the server fetches `/.well-known/openid-configuration` at startup.

```bash
ZOF_NEUTRAL_AUTH_PROVIDER=oidc
ZOF_NEUTRAL_OIDC_ISSUER=https://your-tenant.okta.com
ZOF_NEUTRAL_OIDC_CLIENT_ID=…
ZOF_NEUTRAL_OIDC_CLIENT_SECRET=…
ZOF_NEUTRAL_OIDC_REDIRECT_URI=https://zof-neutral.example.com/auth/callback
ZOF_NEUTRAL_OIDC_COOKIE_SECRET=<64-hex-chars>
```

#### Public PKCE clients and explicit endpoints

For an IdP application registered as a **public client**, set
`ZOF_NEUTRAL_OIDC_TOKEN_ENDPOINT_AUTH_METHOD=none` and **unset**
`ZOF_NEUTRAL_OIDC_CLIENT_SECRET`. Zof Neutral still sends its client ID, redirect URI,
and PKCE verifier, but omits the client-secret field entirely. This is an
explicit opt-in: the default `client_secret_post` continues to require a secret,
including for GitHub login. PKCE S256 is used in both modes.

If discovery is unavailable or advertises endpoints unsuitable for your
deployment, configure **all three** endpoint overrides:

```dotenv
ZOF_NEUTRAL_OIDC_ISSUER=https://identity.example.com
ZOF_NEUTRAL_OIDC_CLIENT_ID=zof-neutral
ZOF_NEUTRAL_OIDC_TOKEN_ENDPOINT_AUTH_METHOD=none
ZOF_NEUTRAL_OIDC_AUTHORIZATION_ENDPOINT=https://login.example.com/authorize
ZOF_NEUTRAL_OIDC_TOKEN_ENDPOINT=https://tokens.example.com/token
ZOF_NEUTRAL_OIDC_JWKS_URI=https://keys.example.com/jwks
ZOF_NEUTRAL_OIDC_REDIRECT_URI=https://zof-neutral.example.com/auth/callback
ZOF_NEUTRAL_OIDC_COOKIE_SECRET=<64-hex-chars>
```

With all three overrides, discovery is skipped. Partial overrides fail at
startup rather than mixing endpoint sources. Leave all three unset to retain
discovery. Overrides also work with confidential clients; public-client mode
also works with discovery. Overrides do not apply to GitHub's special OAuth
login flow.

Authorization URL query parameters (for example, `?p=policy`) are preserved.
ZofNeutral-generated OAuth parameters take precedence on name collisions.

Only trusted operators should configure these addresses: the token endpoint
receives authorization codes and, for confidential clients, the client secret;
the JWKS endpoint determines which signing keys are trusted. Overrides must
use HTTPS without embedded credentials or fragments. HTTP is allowed only for
`localhost`, `127.0.0.1`, or `[::1]` for local testing. Endpoint hosts may differ
from the issuer, but the token's issuer must still match
`ZOF_NEUTRAL_OIDC_ISSUER` exactly, and its audience must match the client ID.

PS256-signed identity tokens are supported alongside the existing RSA and EC
algorithms. These options do not disable signature, expiration, email
verification, admission, or reauthentication checks. They configure **Zof Neutral
login**, not upstream MCP credentials or shared-session credential ownership.

When migrating from a custom integration that inferred public-client mode from
an absent secret, explicitly add `ZOF_NEUTRAL_OIDC_TOKEN_ENDPOINT_AUTH_METHOD=none`.
If your trusted enterprise directory omits `email_verified`, the existing
`ZOF_NEUTRAL_OIDC_SKIP_EMAIL_VERIFICATION=1` remains a separate operator choice;
these compatibility options never enable it automatically. Likewise, if CLI or
device sign-in fails with "IdP did not confirm re-authentication" because the
IdP omits `auth_time` (for example, Cloudflare Access), opt out with
`ZOF_NEUTRAL_OIDC_REQUIRE_REAUTH=0`; see `.env.example` for the trade-off. If the
IdP fails the sign-in itself when asked to re-authenticate (for example,
self-managed GitLab), also set `ZOF_NEUTRAL_OIDC_REAUTH_PROMPT=0`.

### Forced re-authentication window

A CLI, host or device login asks the identity provider to re-authenticate the
user rather than reuse its own session, sending `prompt=login` with a
`max_age` of 300 seconds. Freshness is enforced by the server, which requires
the id_token's `auth_time` to be at or after the moment it demanded
re-authentication, so this value is a bound the provider must be able to honour
rather than the security gate itself.

`ZOF_NEUTRAL_OIDC_REAUTH_MAX_AGE` changes the window for a provider that needs a
different one. A value that is not a positive number of seconds is ignored and
logged, because zero is a known incompatibility: Microsoft Entra ID caps the
id_token's `exp` at `auth_time + max_age`, so a zero window returns a token
that expires as it is issued and is accepted only within the server's
clock-skew allowance, and some providers, such as Authelia, cannot complete
consent when asked for `max_age=0`.

To verify a deployment, restart with the settings above, sign in from a private
browser window, then run `zof-neutral login <server-url>` and finish the browser
flow. Confirm both identify the expected account. The identity provider must
enforce PKCE and one-time authorization codes; Zof Neutral supplies the verifier.

### HTTPS for the callback URL

Most IdPs require HTTPS for non-localhost redirect URIs, and the
session cookie uses the `__Host-` prefix which browsers only
accept over HTTPS. Three options:

1. **Use the bundled Caddy overlay** (easiest — any VPS / EC2 / home
   server with a public domain):

   ```bash
   # In .env:
   ZOF_NEUTRAL_DOMAIN=zof-neutral.example.com
   ZOF_NEUTRAL_ACME_EMAIL=you@example.com      # optional, for Let's Encrypt notices

   # Point DNS A/AAAA records at the host, then:
   docker compose -f docker-compose.yaml -f docker-compose.https.yaml up -d
   ```

   Caddy auto-provisions and renews a Let's Encrypt cert; the
   zof-neutral container stops being directly exposed and only :80 +
   :443 are published. Requires Docker Compose 2.24+ for the overlay's
   `!reset` directive. See `Caddyfile` for the (3-line) config.

2. **Behind an existing reverse proxy** — point your proxy at
   `zof-neutral:8000` over the docker network (or `127.0.0.1:8000`
   from the host). Examples: AWS ALB with ACM cert, Cloudflare in
   "Full" SSL mode, Fly.io / Cloud Run / Render platform certs.

## Serving under a subpath (`ZOF_NEUTRAL_WEB_BASE_PATH`)

By default the Web UI is served from the origin root (`/`). To serve it
under a path prefix instead — e.g. behind code-server's port proxy at
`https://<host>/proxy/6767/`, or an nginx/Traefik `location /zof_neutral/`
block — set the base path:

```bash
ZOF_NEUTRAL_WEB_BASE_PATH=/proxy/6767 zof-neutral server
# or, equivalently:
zof-neutral server --base-path /proxy/6767
```

The Web UI then prefixes its API, SSE, WebSocket, and asset URLs with that
path, and the server accepts requests **whether or not** the proxy forwards
the prefix. That covers both code-server modes from one value:

- **`/proxy/<port>/`** strips the prefix before forwarding — the server sees
  `/v1/...` and serves it.
- **`/absproxy/<port>/`** (and plain non-rewriting proxies) forward the full
  `/proxy/6767/v1/...` — the server strips the configured prefix before
  routing.

Notes:

- Leading slash, no trailing slash (`/proxy/6767`). Empty/unset = root
  deployment (unchanged).
- The root deployment (`http://localhost:6767/`) is unaffected.
- For accounts login behind a subpath, also set `ZOF_NEUTRAL_ACCOUNTS_BASE_URL`
  to the full public URL including the prefix (e.g.
  `https://<host>/proxy/6767`) so login/invite redirects and cookies resolve
  correctly. For OIDC login, set `ZOF_NEUTRAL_OIDC_REDIRECT_URI` to the full
  public callback URL including the prefix (e.g.
  `https://<host>/proxy/6767/auth/callback`).

## Header-proxy mode (for deploys behind an existing SSO proxy)

If you already have oauth2-proxy, Databricks Apps, AWS ALB OIDC,
Cloudflare Access, Tailscale Funnel, or any other proxy that injects
an identity header, set `ZOF_NEUTRAL_AUTH_PROVIDER=header`. The
server will reject requests without the header.

```bash
ZOF_NEUTRAL_AUTH_PROVIDER=header
```

The header read is `X-Forwarded-Email` by default. Proxies that use
a different header name set `ZOF_NEUTRAL_AUTH_HEADER` to point the
server at it — for example, Cloudflare Access supplies the
authenticated email in `Cf-Access-Authenticated-User-Email`:

```bash
ZOF_NEUTRAL_AUTH_PROVIDER=header
ZOF_NEUTRAL_AUTH_HEADER=Cf-Access-Authenticated-User-Email
```

Some proxies namespace the value they inject. Google IAP forwards the
email in `X-Goog-Authenticated-User-Email` prefixed with
`accounts.google.com:`; set `ZOF_NEUTRAL_AUTH_HEADER_STRIP_PREFIX` to drop
it and recover the bare email:

```bash
ZOF_NEUTRAL_AUTH_PROVIDER=header
ZOF_NEUTRAL_AUTH_HEADER=X-Goog-Authenticated-User-Email
ZOF_NEUTRAL_AUTH_HEADER_STRIP_PREFIX=accounts.google.com:
```

**Security note:** in this mode the proxy is responsible for
stripping any inbound copy of the identity header from the client
request — otherwise any visitor can spoof an identity. The server
trusts whatever value reaches it.

## Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `POSTGRES_PASSWORD` | *required* | DB password for the bundled Postgres container. |
| `POSTGRES_USER` / `POSTGRES_DB` | `zof-neutral` | DB user + database name. |
| `ZOF_NEUTRAL_PORT` | `8000` | Host port the server is published on. |
| `ZOF_NEUTRAL_AUTH_ENABLED` | `1` (in compose) | Master auth switch. `1` → accounts (or oidc if `ZOF_NEUTRAL_OIDC_ISSUER` is set); `0` → single-user local mode (every request is the shared `local` user — local dev only, never shared deploys). |
| `ZOF_NEUTRAL_AUTH_PROVIDER` | unset | Escape hatch to pin a mode explicitly: `header` / `accounts` / `oidc`. Overrides the `AUTH_ENABLED` auto-selection. |
| `ZOF_NEUTRAL_AUTH_HEADER` | `X-Forwarded-Email` | Header-mode only: name of the trusted identity header. Set for proxies that use another name, e.g. `Cf-Access-Authenticated-User-Email` (Cloudflare Access). |
| `ZOF_NEUTRAL_AUTH_HEADER_STRIP_PREFIX` | unset (strip nothing) | Header-mode only: prefix removed from the identity header value. Set to `accounts.google.com:` for Google IAP's `X-Goog-Authenticated-User-Email`. |
| `ZOF_NEUTRAL_OIDC_*` | unset | OIDC config — required in oidc mode (issuer set, or `AUTH_PROVIDER=oidc`). See `.env.example`. |
| `ZOF_NEUTRAL_BUILTIN_AGENT_DIRS` | unset | Colon-separated paths (in-container) to extra always-available built-in agents, seeded once at startup. See [Extra built-in agents](#extra-built-in-agents). |
| `ZOF_NEUTRAL_SEEDED_AGENTS` | unset (keep all) | Comma-separated allowlist of packaged built-in agent names to keep. Empty value keeps none. Never filters `ZOF_NEUTRAL_BUILTIN_AGENT_DIRS` agents. See [Trimming the packaged built-in agents](#trimming-the-packaged-built-in-agents). |
| `ZOF_NEUTRAL_HIDE_COST` | unset (show cost) | `1` reports sessions as unpriced in the session view (agent-info popover, per-model breakdown): token counts stay, USD cost is hidden. For deployments where neither the model catalog nor the harness cost is authoritative. Cost-budget policies still enforce against the recorded cost, and the `zof-neutral usage` / `/v1/usage` spend report is unchanged. |
| `PYPI_INDEX_URL` | `https://pypi.org/simple` | Build-time PyPI index — override only behind a corporate proxy. |

`DATABASE_URL` and `ARTIFACT_DIR` are computed by compose and
injected into the container.

## Host image (`--target host`)

The same Dockerfile publishes a second image: the official Zof Neutral
**host** image, which remote sandboxes boot from so they start in
seconds instead of paying an in-sandbox dependency install. It bakes
the full zof-neutral install (all three packages + deps, `python` and
`pip` on PATH), `git` (workspaces / worktrees), `tmux` (terminal
sessions spawned by native harnesses), and the coding-harness CLIs —
`claude`, `codex`, `pi`, and `kiro-cli`, with the runtime they need — so
claude-sdk / claude-native / codex / pi / kiro-native agents run in sandboxes
without an in-sandbox install. None of the server-only bits are
included (no SPA bundle, no psycopg, no uvicorn entrypoint).

CI publishes it next to the server image, with the same tag scheme:

- `ghcr.io/zof-ai/zof-neutral-host:latest` — tracks main HEAD
  (the default for managed sandboxes)
- `ghcr.io/zof-ai/zof-neutral-host:sha-<short>` — immutable
  per-commit pin
- `ghcr.io/zof-ai/zof-neutral-host:vX.Y.Z` — release tags

Build it locally from the repo root:

```bash
docker build -t zof-neutral-host:latest --target host \
             -f deploy/docker/Dockerfile .
```

### Shells as an unprivileged user

When `zof-neutral host` runs as root, a shell tab would be a root shell, able
to read the runner's homes, provider keys and bridge files. Set
`ZOF_NEUTRAL_SESSION_USER=zof-session` and the host starts every shell tab, and
every terminal an agent declares, as the image's unprivileged `zof-session`
account instead, with no supplementary groups and `no_new_privs` set, so a
setuid program in the shell can't regain root. The runner also talks to those
shells' tmux servers as that account. Agent CLIs and the Zof Neutral TUI still
run as the host's own user until agents get a separate OS user.

Keep the workspace somewhere `zof-session` can reach: the image's `/workspace`
is group-owned by `zof-session` and setgid. Start the host with `umask 0002` so
files the runner creates there stay editable from a shell. On such a host `~`
in the folder picker, and so a new session's default folder, means `/workspace`
(when `zof-session` can write it), not the runner's home, which holds keys:

```bash
docker run ... -e ZOF_NEUTRAL_SESSION_USER=zof-session -w /workspace \
  zof-neutral-host:latest sh -c 'umask 0002; exec zof-neutral host --server "$URL"'
```

The host passes the setting to every runner it starts. A root host fails closed:
with the setting unset, a missing account, or one with uid or gid 0, no shell
tab or declared terminal starts, and the owner-only
`POST .../environments/{id}/shell` route answers `403 shell_unavailable`. That
route runs commands as the runner itself, so it stays refused while shells run
as `zof-session` too. Set `ZOF_NEUTRAL_SESSION_USER=root` only to allow root
shells on purpose; the runner logs a warning. A host that does not run as root
ignores the setting, so laptops are unchanged.

A terminal launched through the API is a user command even when it carries the
`bridge_inject_dir` marker, so it drops too. Only agent CLIs that runner code
starts keep the host's user, and a command that is an interactive shell (`bash`,
`zsh`, `sh` and others) drops even then.

### Baking in extra harness CLIs

A harness whose CLI isn't in the image fails closed with
`harness_not_configured` when a managed-sandbox session tries to launch
it. To bake in additional harness CLIs without forking the Dockerfile,
pass `EXTRA_HARNESS_CLIS` at build time — space-separated harness names
with an optional `@version` pin, whether the CLI ships on npm or via a
vendor installer:

```bash
docker build -t zof-neutral-host:latest --target host \
             -f deploy/docker/Dockerfile \
             --build-arg EXTRA_HARNESS_CLIS="goose jcode opencode" .
```

Supported names (`opencode`, `qwen`, `goose`, `agy`, `jcode`, `cursor`,
`kimi`), the install method behind each, and the `npm:<pkg-spec>` escape
hatch live in [`install-harness-cli.sh`](./install-harness-cli.sh). Empty by
default — the shipped CLI set is unchanged.

Supply-chain note: the `agy` row is pinned to an immutable per-arch release
asset with a sha256 check (the same control kiro-cli gets in the default
image); the other vendor-installer rows run the harness's own `curl | bash`
off mutable refs and are verified only with a `--version` check (cursor's
installer cannot be pinned at all). `npm:<pkg-spec>` entries get no binary
smoke check — confirm the binary yourself. UBI has no baked `agy`; use
`EXTRA_HARNESS_CLIS=agy` there.

## Docker sandboxes

With the `docker` sandbox provider, the server starts each server-managed
session (`"host_type": "managed"`) in its own locked-down container on the
same Docker daemon. You don't need a cloud account or a laptop that stays
online.

```bash
cd deploy/docker
docker compose -f docker-compose.yaml -f docker-compose.docker-sandbox.yaml up -d
docker compose exec zof-neutral zof-neutral sandbox docker-check
```

`docker-check` starts a throwaway sandbox and checks, from inside it, that
there's no direct route out and that the server is reachable. In `egress`
mode it also checks that the proxy refuses cloud metadata and private
addresses. It uses the server config's `sandbox` settings, such as `image`
and `instance`; options you pass win. It leaves every other sandbox alone,
and when all places are in use it says so and starts nothing. Without a config, pass
`--network egress` to check that mode, and
`--allow-shared-kernel` on a daemon without gVisor, rootless Docker or user
namespaces.

The overlay mounts the Docker socket into the server and loads
[`sandbox-docker.yaml`](./sandbox-docker.yaml), which lists every option.
The sandboxes boot from the host image (above). The server pulls it on
first use. For a private registry, `docker pull` it on the Docker host first.

**The socket risk.** The server needs the Docker socket only when this
provider is on. Whoever controls the socket controls the Docker host, so a
compromised server process means a compromised host. Sandboxes never get the
socket.

A socket proxy (for example `tecnativa/docker-socket-proxy`) doesn't remove
this risk. This provider needs `CONTAINERS` and `POST`, and anyone who can
create containers can create a privileged one or mount the host's
filesystem, so the proxy is still root-equivalent. A proxy only cuts off the
other endpoints. To use one, keep it on a network only the server joins,
never publish its port, and set `sandbox.docker.docker_host:
tcp://docker-proxy:2375` with `allow_insecure_tcp: true`. The server refuses a
`tcp://` host without TLS unless `allow_insecure_tcp` is set. For TLS, set
`DOCKER_TLS_VERIFY=1` and `DOCKER_CERT_PATH` (holding `ca.pem`, `cert.pem` and
`key.pem`) on the server.

**What each sandbox gets:**

- its own container that runs as the image's non-root `sandbox` user. The
  container has a read-only root filesystem and `noexec` tmpfs `/tmp` and
  `/var/tmp` (code runs from `HOME`, not from temp dirs).
  It drops every capability, sets `no-new-privileges` and keeps Docker's
  default seccomp and AppArmor profiles. It has pids, memory and CPU limits
  and no privileged mode, host network, host namespaces, bind mounts or
  Docker socket;
- a named volume as `HOME` (`/sandbox`). The workspace lives there;
- a second named volume at `/var/lib/zof-neutral`, outside `HOME`. Codex
  sessions that hold a provider key or a model relay token keep their bridge,
  `CODEX_HOME` and undelivered events there, where an agent's commands can't
  write them and a restart doesn't lose them. Without it, such a session
  started in `HOME` would use the 256 MB `/var/tmp` tmpfs. An older host image
  has no `/var/lib/zof-neutral`, so its host keeps the `/var/tmp` default;
- an internal network of its own with no route out. Its only other member
  is the sandbox's **gateway**, a small container that runs non-root,
  read-only and with no capabilities. The gateway answers as the `server_url`
  host and relays that one port to the server. It doesn't relay other server
  ports, other sandboxes, Postgres or the Docker host. The gateways and the
  server share one network per server instance (`zof-neutral-gw-<instance>`);
- isolation from the Docker host's kernel (see below);
- a maximum lifetime, `max_lifetime_s` (default 24 hours, at most 30 days).
  The server checks every minute and removes a sandbox past it, with any work
  that wasn't pushed, whether or not new sessions start. A timeout inside the
  box also stops the host at that age, but the server's check is the one the
  agent can't interfere with.

**Capacity.** `max_concurrent` (default 4) caps the sandboxes running on one
Docker host, counted across every session and every server instance on that
daemon. Archiving a session stops its sandbox and frees the slot. A launch over
the cap first stops the longest-idle sandbox: one unused for at least five
minutes, with no turn, timer, command or background work running, no approval
waiting and no open terminal. The server asks the sandbox's runner, and one that
does not answer, or is too old to say, counts as working. When other programs
run in the sandbox, such as a job or a dev server the agent left behind or a
third-party local MCP server, or the server can't tell, it takes an hour without
use, and sandboxes with none go first. The paused session says what was lost. A
stopped sandbox keeps its files (its home, with the workspace) until its
`max_lifetime_s` ends, and the session's next message starts it again with a new
credential proxy. `/tmp`, `/var/tmp` and any program still running in it are
lost. A sandbox that exits by itself, or with the Docker daemon, keeps its files
the same way.
If no sandbox
can be stopped, the session says "All sandboxes are busy. Try again
when one frees up." and can be retried in place; the server log names the limit
(`sandbox_at_capacity`). `0` refuses every launch. Two server processes sharing a daemon
can each pass the check at the same instant, so the cap can be exceeded by one
per extra process.

**Rolling back.** Server versions from before sandboxes could be stopped treat a
stopped one as abandoned: their cleanup deletes it, files included, within
minutes of starting. Before you roll back to one, send a message to each session
whose files matter so its sandbox runs, or have the work pushed.

**Isolation** (`sandbox.docker.runtime`). A container shares the host's
kernel, and the server next to it holds the Docker socket, so the server
refuses plain rootful Docker. With `runtime: auto` (the default) it picks, in
order:

1. gVisor (`runsc`) for both the sandbox and its gateway, when the daemon has
   it. Set `runtime: runsc` to refuse to start without it. Under gVisor, keep
   the `server_url` port at 1024 or higher (the compose default is 8000).
2. [Rootless Docker](https://docs.docker.com/engine/security/rootless/).
3. [User namespaces](https://docs.docker.com/engine/security/userns-remap/)
   (`userns-remap` in `daemon.json`).

The image's user is uid `1000660000`, so with rootless Docker or
`userns-remap` the subordinate id range in `/etc/subuid` and `/etc/subgid` must
reach past it (for example `dockremap:100000:1000700000`).

Without any of these, launches stop with `isolation_unavailable`. On a machine
only you use (for example Docker Desktop on your laptop), accept the shared
kernel with `allow_shared_kernel: true` or `ZOF_NEUTRAL_DOCKER_ALLOW_SHARED_KERNEL=1`.
The server then logs a warning on each start and launch, and `docker-check`
marks the line `WARNING`.
The server's start line and `docker-check` name the isolation in use.

To install gVisor on Linux:

```bash
# https://gvisor.dev/docs/user_guide/install/
sudo runsc install && sudo systemctl restart docker
```

**Network modes** (`sandbox.docker.network`):

| Mode | The sandbox can reach |
|---|---|
| `none` (default) | Only the server's `server_url` port, through the gateway. No internet, and no names resolve outside the network. |
| `egress` | The same, plus public internet addresses (or only the hosts in `egress_allow_hosts`) through the gateway's HTTP proxy (`HTTP_PROXY`/`HTTPS_PROXY` are set to `http://egress-proxy:3128`). The proxy resolves each name once and connects only to globally routable addresses. It refuses loopback, `0/8`, private ranges (`10/8`, `172.16/12`, which holds Docker's bridges, `192.168/16`), link-local `169.254/16` (cloud metadata), carrier-grade NAT `100.64/10`, benchmarking `198.18/15`, multicast and reserved `240/4`. For IPv6 it refuses IPv4-compatible `::/96`, NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`), 6to4 and Teredo, ULA, link-local, site-local `fec0::/10` and multicast. It also refuses the Docker host's own addresses: the bridge gateway, `host.docker.internal`, the server's own addresses and anything in `deny_addresses`. |

**Egress DNS under gVisor.** gVisor can't reach Docker's embedded DNS, so with
`runsc` the egress proxy looks names up itself. It asks `egress_dns` (a list of
IP addresses) if you set it, else this server's non-loopback nameservers, else
Docker's own fallback, `8.8.8.8` and `8.8.4.4`. The server logs a warning when it
uses that fallback. It accepts a reply only from the resolver it asked, with the
query's id. With `runc` the proxy keeps using Docker's DNS.

```yaml
docker:
  network: egress
  egress_dns: [10.0.0.2]
```

**Egress allow-list.** In `egress` mode, `egress_allow_hosts` limits the
proxy to the hosts your sessions need, e.g. git and package registries:

```yaml
docker:
  network: egress
  egress_allow_hosts: [github.com, "*.github.com", "*.githubusercontent.com", pypi.org, files.pythonhosted.org, registry.npmjs.org]
```

An entry is an exact name or `*.` and a domain for its subdomains. Other hosts
get `403` before any DNS lookup, and private and host addresses stay refused
even when listed. An empty list (`[]`) refuses every external host; leaving
the key out allows any public address. Entries are host names only: an IP
address, or a pattern ending in a number, is a config error, and a request
for an address literal never matches a list. Tools that ignore the proxy
variables still get nothing.

The list checks the host name the client asks the proxy for (the `CONNECT`
target, or the URL host of a plain-HTTP request). The proxy doesn't read TLS,
so it can't check the SNI or `Host` header sent inside the tunnel. Behind a
CDN that routes on those (domain fronting), an allowed host can carry traffic
to another site on the same CDN. Prefer hosts that aren't shared CDN front
ends, and use `none` when nothing may leave.

What stays possible in `egress`, and what to do about it:

- **Public addresses of your own machines.** The server can't see the
  Docker host's public IP when it runs in a container. On a bare-metal host
  or a VPS where the public IP sits on the network card, list that IP in
  `sandbox.docker.deny_addresses` (for example `[203.0.113.10]`), or a
  sandbox can reach the host's published ports through it. The same goes for
  other machines of yours with public IPs. Don't publish sensitive ports (a
  Docker API, databases) on public interfaces. They are exposed to the whole
  internet anyway.
- **Data leaving.** Anything an agent can read can be sent to any public
  site. Use `none` when that matters.
- **DNS lookups.** The sandbox can still query Docker's embedded resolver.
  On an internal network it doesn't forward to outside DNS servers, so names
  resolve only through the proxy.
- **Tools that ignore the proxy variables** get no internet at all. They
  fail closed. `NODE_USE_ENV_PROXY=1` is set so Node's `fetch` uses the
  proxy.

Each session uses one Docker network, plus one shared gateway network per
server. Docker's default address pools hold about 30 networks, so for more
concurrent sessions add smaller
`default-address-pools` to `/etc/docker/daemon.json`, e.g.
`{"base": "10.64.0.0/10", "size": 24}`.

**Credentials.** No key or token enters a sandbox through env: the agent
inside could read it. `sandbox.docker.env` lists server env var *names* for
plain settings only (e.g. `[TZ, LANG]`); a name that looks like a
credential fails config load with `credential_env_refused`. A name is refused
when it contains `KEY`, `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD` or
`CREDENTIAL`, ends in `PAT`, `PASS` or `PWD`, or has a part such as `AUTH`,
`BEARER`, `COOKIE`, `PRIVATE` or `SESSION`. At launch, a value holding a URL
with a user or password (`scheme://user:pass@host`, `https://token@host`) is
refused too, and the value is never shown. Nothing else from the server's
environment reaches a sandbox: its env is only the names you list and the
host's own identity.

These checks are a safety net, not a guarantee. They can't recognise a secret
under a harmless name (`REGION=<a key>`), an encoded value, or a credential in
a value that isn't a URL. Only list variables you know are not secret. Keep
model keys on the server and give harnesses a model endpoint that needs no
key inside the sandbox.

What remains in the sandbox: the per-launch token the host uses to dial back
to the server. Git uses it to ask the server for the session owner's GitHub
token. The launch token is a container env var, which anyone with access to
the Docker socket can read with `docker inspect`, and the agent runs as the
same user as the host, so the agent can use it too. Planned next: the launch
token out of env, the agent under a separate user, and short-lived
repository-scoped git tokens. Error messages mask the token in the log lines
they quote.

**Cleanup.** Ending a session removes its container, gateway, network and
volumes. Anything already removed counts as done. The server removes
sandboxes past `max_lifetime_s` within a minute (see above). The server's
sandbox reaper (`sandbox.reaper`, on in `sandbox-docker.yaml`) retries failed
teardowns and removes sandboxes whose host has been offline for
`terminate_after_offline_days`. Every object carries the `neutral.zof.ai/instance`
label, so the server's upkeep, once a minute, also removes its own stopped
sandboxes, any leftover gateways, networks or volumes, and what an interrupted
`docker-check` left (after 20 minutes). Only a running server does this. The
instance id is random. The server mints it on first start and keeps it in
its data dir (`/data/docker-sandbox-instance` in compose), so servers that
share a daemon never sweep each other's sandboxes. Set
`sandbox.docker.instance` to choose it yourself. Servers that share a daemon
must each have their own instance, or they stop each other's sandboxes. To
list what a server owns:

```bash
docker ps -a --filter label=neutral.zof.ai/instance=$(docker compose exec zof-neutral cat /data/docker-sandbox-instance)
```

**Errors** name a reason code, e.g. `(reason: docker_unavailable)`:

| Reason | Meaning |
|---|---|
| `docker_unavailable` | The server can't reach the Docker daemon (socket not mounted or wrong `docker_host`). |
| `docker_api_error` | The daemon refused a request; the message says why. |
| `image_pull_failed` | The host image could not be pulled. |
| `runtime_unavailable` | `runtime: runsc` is set but gVisor isn't installed. |
| `isolation_unavailable` | The daemon is plain rootful Docker without gVisor; install gVisor, use rootless Docker or `userns-remap`, or set `allow_shared_kernel`. |
| `credential_env_refused` | `sandbox.docker.env` names a key or token, or a value holds URL credentials; remove it. |
| `sandbox_at_capacity` | This Docker host already runs `max_concurrent` sandboxes and none is idle; try again when one frees up. |
| `server_container_not_found` | The configured or detected server container isn't on this daemon; set `server_container`. |
| `server_url_unreachable` | `server_url` points at loopback, which inside a sandbox is the sandbox itself. |
| `config_invalid` | A setting is wrong, e.g. an `env` name that isn't set on the server. |
| `host_exited` | The sandbox stopped right after starting; the message has its last log lines. |
| `gateway_exited` | The sandbox's gateway stopped right after starting; the message has its last log lines. |
| `teardown_failed` | Part of a sandbox could not be removed; the reaper retries. |

## Related design docs

- `designs/OIDC_AUTH.md` — full native OIDC design
- `designs/SESSIONS_AUTH.md` — `AuthProvider` contract + permission system
