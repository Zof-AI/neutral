# Zof Neutral pilot on Azure

`deploy.sh` builds the committed checkout with the `azure-pilot` target of the shared Dockerfile. It tags the image with the full Git SHA, takes the manifest digest from that build, and creates or updates one dedicated Container App by digest. Each run rebuilds the image. Updates to base images or OS packages can produce a different digest from the same Git SHA. Treat a new digest as a new release. The app serves HTTPS and WebSockets. Its single replica runs with 0.5 vCPU and 1 GiB of memory by default, listens on port 8000, mounts Azure Files at `/data`, and uses `GET /health` for startup, readiness and liveness. That endpoint checks the server process. Chat and host connectivity require the separate acceptance checks below.

## Provisioning

Before a release, the operator provides these resources in the selected subscription and resource group.

- An Azure Container Registry with ACR Tasks build access and managed-identity image pulls enabled (ACR's ARM audience setting). The deployment identity needs permission to submit builds, read the resources below, deploy a Container App and assign its user-assigned identity.
- A pay-per-use (Consumption) Container Apps environment with public network access. No VNet is needed. The app takes external HTTPS ingress on port 8000, and the script refuses an internal environment. With Copilot bound, the server asks the Control Plane for a short-lived `zof-copilot` workspace token and calls Copilot at its public HTTPS URL with it. Confirm the Key Vault, PostgreSQL, file share and registry allow access from the environment under their network policies. Only the operator can confirm the service behind the Copilot URL belongs to the intended tenant.
- A dedicated user-assigned managed identity with Key Vault Secrets User access to the listed secrets and pull permission on the pilot image (AcrPull, or the equivalent repository reader on an ABAC-enabled registry). Container Apps uses the identity for secret resolution and image pulls, with identity lifecycle `None`.
- A PostgreSQL Flexible Server with public access disabled, a dedicated database, and an application login that can create and migrate the application schema. Set the `database-url` secret to a PostgreSQL URI with the Azure server FQDN, database name, percent-encoded userinfo, `sslmode=verify-full` and, where needed, `sslrootcert=/etc/ssl/certs/ca-certificates.crt`. These are the supported query parameters. The container checks the host and TLS settings before the Docker entrypoint reads `DATABASE_URL`.
  - On Flexible Server, the `public` schema belongs to `azure_pg_admin`, so owning the database isn't enough. Connected to the application database (not `postgres`), run `GRANT USAGE, CREATE ON SCHEMA public TO <app login>`. Otherwise the first migration fails with "permission denied for schema public".
  - Add `PG_TRGM` to the server parameter `azure.extensions`. The first migration runs `CREATE EXTENSION pg_trgm`, which Azure refuses until the extension is allow-listed.
- An Azure Files share registered as writable storage on the Container Apps environment. Use a dedicated share and database with a known account roster. The share holds artifacts in `/data/artifacts` and operator settings in `/data`. Keep public sharing disabled in the administrator settings. A persisted administrator override takes precedence over the boot default.
- A Key Vault populated by its owner. The script only handles secret references. Use a strong generated bootstrap password and at least 32 random bytes encoded as hex for the stable cookie signing secret.

| Key Vault secret | Server environment variable |
| --- | --- |
| `database-url` | `DATABASE_URL` |
| `accounts-init-admin-password` | `ZOF_NEUTRAL_ACCOUNTS_INIT_ADMIN_PASSWORD` |
| `accounts-cookie-secret` | `ZOF_NEUTRAL_ACCOUNTS_COOKIE_SECRET` |

### Copilot secrets

The script binds the Copilot secrets only when `ZOF_PILOT_COPILOT=1`. By default (`0`) the app has no reference to them, so the vault does not need them. The server then starts normally with `@Zof` off. Set `ZOF_PILOT_COPILOT=1` only after the vault holds all three.

| Key Vault secret | Server environment variable |
| --- | --- |
| `zof-copilot-url` | `ZOF_COPILOT_URL` |
| `zof-control-plane-url` | `ZOF_CONTROL_PLANE_URL` |
| `zof-control-plane-instance-credential` | `ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL` |

Copilot has no shared secret. For each turn the server mints a `zof-copilot` workspace token from the Control Plane with this server's `zni_` instance credential, and Copilot takes the company from that token. The Control Plane must have issued the instance credential for this server, and a workspace admin must bind the Neutral workspace to a Zof company in the Zof Console. Without the credential `@Zof` stays off. In an unbound workspace `@Zof` says the workspace isn't connected. Delete the retired `zof-copilot-service-token` and `zof-tenant-id` secrets after the rollout.

Each release replaces the app's whole environment, and the script never sets `ZOF_VERIFICATION_URL` or `ZOF_VERIFICATION_TOKEN`. Values you add by hand are removed at the next release, so Zof doesn't check work before **Land** on this deployment.

### Size

Set `AZ_APP_CPU` and `AZ_APP_MEMORY` to change the size. The defaults are `0.5` and `1Gi`. The script accepts only the Consumption plan pairs, from `0.25`/`0.5Gi` to `4`/`8Gi`, with memory twice the CPU (for example `0.75`/`1.5Gi` or `1`/`2Gi`). The server is one process that serves external hosts and starts no agent processes itself.

## Accounts and hosts

The pilot pins built-in accounts. An empty database gets the initial `admin` account before routes are served. The startup guard refuses an empty bootstrap password or cookie secret. Once a password account exists, public setup returns 409 and restarting with a new bootstrap secret leaves the existing password in effect. Rotate an existing account through the account or member settings. The accounts router requires an administrator to mint an invite and redeems it once before registration; OIDC sign-in and callback routes are absent in this mode. Invite URLs grant access and belong in a private channel.

### Connect a personal Zof Console account

Pass the trusted HTTPS `ZOF_CONSOLE_ORIGIN` and `ZOF_NEUTRAL_CREDENTIAL_CIPHER` to `deploy.sh` on each release that offers workspace sign-in. The script builds the selected credential-store SDK into the image. Console must serve the `zof-neutral` device client with the single `copilot:read` scope.

| Cipher | Additional secrets in the pilot’s Azure Key Vault |
| --- | --- |
| `vault` | `neutral-transit-address` holds the HTTPS address, `neutral-transit-key` names a derived key, and `neutral-transit-token` grants encrypt/decrypt access on that key. Set `ZOF_NEUTRAL_CREDENTIAL_VAULT_MOUNT` when the mount differs from `transit`. |
| `kms` | `neutral-kms-key` and `neutral-kms-region` identify the key. `neutral-kms-profile` contains the AWS shared credentials file with a `[default]` profile authorized for encrypt/decrypt on that key. The server reads the profile from a secret volume. The credential owner maintains its rotation. |
| `azure` | No additional startup secrets. Set `AZ_GRANT_KEY_ID` to the versionless Azure Key Vault key URL and `AZ_GRANT_IDENTITY_NAME` to the dedicated user-assigned identity that accesses that key. |

The pilot identity needs read access to the selected secrets. Run `deploy.sh --dry-run` to inspect the image build arguments and secret references before rollout.

For Azure, provide an RSA wrapping key and a separate grant identity in the app’s resource group. The key may belong to a centrally managed vault in a different resource group. Grant the identity **Key Vault Crypto Service Encryption User** on the key, or equivalent permission to read the key and wrap and unwrap keys. The deployment operator needs permission to attach the identity to the Container App. Allow the app to reach the vault’s data endpoint. Keep older key versions available to unwrap grants after rotation.

```sh
export ZOF_NEUTRAL_CREDENTIAL_CIPHER=azure
export ZOF_CONSOLE_ORIGIN=https://console.example.com
export AZ_GRANT_IDENTITY_NAME=example-grants-identity
export AZ_GRANT_KEY_ID=https://example-vault.vault.azure.net/keys/neutral-grants
```

The script resolves the grant identity’s client ID and makes only that identity available to the main container. To test a disposable value on a Mac first, install the `azure` extra, set `ZOF_NEUTRAL_CREDENTIAL_CIPHER=azure`, `ZOF_NEUTRAL_CREDENTIAL_AZURE_KEY_ID` to the same key URL and `ZOF_NEUTRAL_CREDENTIAL_AZURE_AUTH=cli`. Use a signed-in Azure CLI identity with the key-scoped permissions above to store, reopen and delete the test value.

Sign in to Neutral, open **Settings → Integrations → Zof**, and approve the displayed code in Console under the intended account and company. Return to Neutral and verify the connected company. **Disconnect** revokes that personal grant.

### Register an editor's pilot host

1. The operator provisions an isolated, trusted host for the editor, installs the same Neutral release, and prepares the approved repository and workspace. Configure the Codex, OpenCode and Pi model connections on that host. Use a pilot-scoped provider identity and a workspace appropriate for everyone who can run commands in it. If the host runs as root, as in a container, set `ZOF_NEUTRAL_SESSION_USER` to an unprivileged account so shell tabs don't run as root, and keep the workspace where that account can reach it (see [Shells as an unprivileged user](../docker/README.md#shells-as-an-unprivileged-user)).
2. The administrator invites the editor to Zof. After redeeming the invite, the editor runs these commands in their dedicated host account. At the login prompt they replace the default `admin` username with their invited Zof username and enter their own password. The pilot supplies the model connection.

   ```sh
   zof-neutral login "$PILOT_HTTPS_URL"
   zof-neutral host --server "$PILOT_HTTPS_URL"
   ```

3. In New Chat, select that online host, its prepared workspace and **Zof**, **Codex**, **OpenCode** or **Pi**. The pilot's `config.yaml` offers only those built-ins (`restrict_to_agent_names`), because Claude can't run on the hosted pilot without Anthropic credentials; each user's own custom agents still show under "Your agents". Host registration belongs to the signed-in Zof user. Each editor sees their own registered hosts. If named session editing is enabled, the chat owner can grant another invited user **Can edit** on that chat. The registering user retains ownership of the host.

**Codex** uses Codex Native and supports advisory diff review on a turn bound to the exact submitted user input. **OpenCode** and **Pi** run natively on the registered host. Direct Zof also runs on a registered host. The pilot Container App coordinates these sessions. The Azure profile has no managed sandbox provider.

Keep the pilot's model connection on the trusted host. Keep the instance credential on the Neutral server, which checks the session and actor before contacting Copilot. Keep provider secrets, host tokens and account passwords out of chat and invite links. The Container App omits server-side Anthropic and OpenAI keys. Optional server-side features requiring those providers need separate operator configuration.

## Preview locally

With Bash, Git and Python 3, the following command prints the Azure commands and the ARM template using synthetic resource metadata. It needs no login or credentials.

```sh
export AZ_SUBSCRIPTION_ID=00000000-0000-0000-0000-000000000000
export AZ_RESOURCE_GROUP=example-group AZ_LOCATION=example-region
export AZ_ACR_NAME=exampleregistry AZ_CONTAINERAPPS_ENV=example-env AZ_APP_NAME=example-app
# Optional: the registry's resource group, when it isn't AZ_RESOURCE_GROUP.
export AZ_ACR_RESOURCE_GROUP=example-group
export AZ_KEYVAULT_NAME=example-vault AZ_POSTGRES_SERVER=example-postgres
export AZ_IDENTITY_NAME=example-identity AZ_ENV_STORAGE_NAME=example-files
bash -n deploy/azure/deploy.sh
shellcheck deploy/azure/deploy.sh
deploy/azure/deploy.sh --dry-run
```

## Operator release

1. Agree the rollout with the owner and record it in your change-management process. When binding Copilot, confirm its HTTPS origin and the workspace binding in the Zof Console. Confirm the registered host, DNS and access grants. Verify the expected Git revision contains the complete integration and pilot assets.
2. Set the resource variables above to the approved resources. Use Azure CLI with the Container Apps commands installed. Run `deploy/azure/deploy.sh` from the reviewed checkout. It uploads a Git archive of the commit. ARM updates the dedicated app in incremental mode. An existing app with a different ownership tag is refused.
3. Sign in as `admin` at the printed HTTPS origin. Check public setup is closed, registration without an invite is refused, and a single-use invite admits its recipient. As the invited editor, open a fresh Zof chat and verify a streamed advisory answer. Without `ZOF_PILOT_COPILOT=1`, check instead that `@Zof` reports it isn't set up.
4. Make a distinctive, nonsecret edit to a tracked text file in the selected workspace and leave it unstaged. In a **Codex** chat, ask `@Zof review this diff`. Confirm the advisory tool receives the intended diff and the answer ends with the advisory notice. The phrase `@Zof, check this` on a change post is reserved for recorded verification.
5. With two invited editors, check the second account cannot select the first account's host in New Chat or open its private chat. Share only a disposable pilot-managed Codex chat with the second editor using edit access. Submit distinct requests from the two accounts in succession, using harmless markers. Check the advisory calls use the submitting editor and the correct turn for each request in authorized operator diagnostics. After removing edit access, confirm that account cannot submit a further request.
6. For the planned gate-off check on a Copilot-bound pilot, redeploy with `ZOF_PILOT_COPILOT=0` and confirm an existing chat shows the unconfigured message on its next turn. Record the release with the Git SHA, image digest and acceptance result. For rollback, redeploy the previously recorded working digest against a compatible database. Keep credentials and invite URLs out of the release record.
