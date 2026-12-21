# Kubernetes sandbox runners (on-demand host Pods)

This Kustomize overlay turns on the **`kubernetes`** managed-sandbox provider: a
`host_type: managed` session spawns a **batch/v1 Job** whose child Pod runs
`zof-neutral host` as its container entrypoint and dials back to the server over the
existing launch-token tunnel. It layers the RBAC + config the provider needs onto
the base server deployment.

## Launch model: entrypoint-as-host

The runner is launched as a **batch/v1 Job** (one Pod, `backoffLimit: 6`). The
Job's child Pod runs `zof-neutral host` as its container command. An **init
container** prepares the workspace (`mkdir` + optional `git clone`); the **main
container** then runs `zof-neutral host` under a tiny PID-1 reaper. The host
re-parents runner processes to PID 1, which the reaper reaps; SIGTERM is
forwarded for graceful shutdown.

The launch token is delivered through a **per-Job Kubernetes Secret** referenced
by the Pod's `secretKeyRef` — it never enters the Pod spec, a command line, or
an audit log. The launcher creates that Secret at provision and deletes it
alongside the Job at terminate.

Because the host is **never started by `exec`-ing into an already-running
container**, this provider needs **no `pods/exec` grant** — and avoids the
exec-into-running-container class of runtime issues entirely. The server SA's
rights are the minimum the launcher calls: create/get/delete Jobs,
list/get Pods (to poll the Job's child), get `pods/log` (start-failure
diagnostics only), create/delete Secrets (the per-Job token), and list events.

## Two-namespace, least-blast-radius design

| Namespace | Holds |
|---|---|
| `zof-neutral` | the server, its DB/PVC, its Secrets, the `zof-neutral-server` SA |
| `zof-neutral-sandboxes` | runner Jobs (and their child Pods), the per-Job token Secrets, the powerless `zof-neutral-runner` SA, the scoped Role + RoleBinding |

The server SA's Job/Pod/Secret rights are a **namespaced Role** bound
(cross-namespace) to `zof-neutral-sandboxes` only — so a compromised server can
manage runner Jobs but **cannot** delete the server/DB Pods, read the server's
Secrets, or execute commands inside any Pod. The runner namespace enforces Pod Security `restricted`;
the generated runner Pod is already restricted-compliant (non-root uid 1000, drop
`ALL` caps, `seccompProfile: RuntimeDefault`, no privilege escalation).

## Agent classifier label (`neutral.zof.ai/agent`)

Each runner Pod is stamped with `neutral.zof.ai/agent: <name>` naming the built-in
agent its session runs, so an admission policy (or any Pod selector) can tell
which agent a managed runner is running and augment it — the motivating case is
injecting a workload-scoped credential into only the Pods running a given agent.

The value is a **join key you write into your policy**: it equals the agent name
exactly. The label is stamped only when two conditions hold, and is **omitted**
otherwise — the server never emits a mangled or colliding value:

- The session is bound to a **genuine built-in** (operator-seeded) agent. A
  session-scoped agent whose name merely matches a built-in's fails the gate by
  design, so a caller cannot self-classify a runner into another agent's
  identity and attract its credential.
- The agent name is **already a valid Kubernetes label value**. A name that
  would need lossy rewriting is dropped rather than coerced, because two
  distinct names must never collapse onto one credential-selecting value.

### Lifecycle — when a session loses the label

The classifier is re-derived from the bound agent at every launch and relaunch;
it is never persisted. Some ordinary UI actions therefore drop it:

- **Fork** and **switch-agent** mint a fresh *session-scoped* clone of the
  agent. That clone fails the built-in gate, so the forked/switched session's
  runner gets **no** `neutral.zof.ai/agent` label — and therefore no
  policy-injected credential.
- **Switching back does not restore it.** Switch-back takes the same path and
  mints another session-scoped clone, so a switched session cannot regain the
  label through the UI. Start a new session on the built-in agent instead.
- **A running Pod keeps the previous agent's label until it is replaced.** The
  label is a launch-time snapshot; Pods are not relabelled in place. A changed
  value lands on the next runner Pod (a relaunch after the sandbox dies), not on
  the live one.

Whichever condition fails, the omission is logged — check these first when a
runner Pod unexpectedly carries no credential:

- Failing the built-in gate logs from `resolve_managed_agent_label`
  (`packages/neutral/src/zof_neutral/server/managed_hosts.py`), e.g. "agent … is not a genuine built-in;
  omitting agent label".
- A name that is not a valid label value logs a `WARNING` from
  `build_job_manifest` (`packages/neutral/src/zof_neutral/onboarding/sandboxes/kubernetes.py`), e.g.
  "agent … is not a valid neutral.zof.ai/agent value; runner Pod … stays
  unclassified". Note the gate upstream will already have logged this agent as
  classified, so this is the line that explains the missing label.

### What the label does not do

The server will not stamp a value the session is not entitled to, but the label
is only as trustworthy as the layer that reads it. **A Pod label is an assertion
by whoever created the Pod**, so before keying anything privileged on it:

- **Restrict who can create Pods in the runner namespace.** Any principal with
  `create` (or `patch`) on Pods there can set `neutral.zof.ai/agent` to any value.
  The server's gate constrains what *the server* stamps, nothing else.
- **Have the webhook verify the creating identity**, not just the label — e.g.
  that `AdmissionReview.request.userInfo.username` is the server's service
  account. Without this, the label alone is forgeable by a namespace-adjacent
  principal.
- **Write the policy fail-closed**: inject *when* the label matches, rather than
  granting a permissive baseline to Pods without one. Resolution is best-effort
  — a transient store error degrades to an unclassified runner — so absence must
  never mean "more access". Note the inverse risk if you key a *restriction* on
  the label: a Pod that loses it also leaves the restricted set, so build
  restrictions as a default-deny base with this label as the allow-exception.
- **Treat a credential as bound to the Pod, not the session.** A mutating
  webhook injects at Pod creation, and `switch-agent` keeps the same runner
  (host and workspace are untouched), so a session that switches from a
  credentialed agent keeps that credential mounted for the Pod's remaining
  lifetime while running the new agent. If that matters, avoid switch-agent for
  credentialed agents or keep the sandbox's idle timeout short.

## Prerequisites

1. **A server image built with the `kubernetes` extra.** The overlay's
   `images:` block already points at the official `zof-neutral-server-kubernetes`
   variant, which includes it — nothing to build. If you self-build instead,
   keep `kubernetes` in `ZOF_NEUTRAL_EXTRAS` (see `deploy/docker`) or
   `_ensure_sdk()` fails every launch, and point `images:` at your build.
2. **No credentials in runner Pods.** Model keys stay in the server's config and env,
   and GitHub access comes from the server's GitHub connection (or Zof). Runner Pods
   reach both through the server's **credential proxy** with a per-Pod token: see
   [Credentials](#credentials-no-key-in-the-pod). A CNI that enforces NetworkPolicy
   (Calico, Cilium, ...) is needed for `networkpolicy.yaml` to take effect.

## Apply

```sh
# RBAC, the runner namespace, the server sandbox config, the NetworkPolicies, the
# credential-proxy Service port, and the Deployment patch.
kubectl apply -k deploy/kubernetes/overlays/sandbox-runners
```

This creates the runner namespace, both ServiceAccounts, the scoped Role +
RoleBinding, the server `sandbox:` config and the NetworkPolicies, adds the
credential-proxy port to the server Service, and patches the server Deployment to
run as `zof-neutral-server` with the config mounted.

## Server auth (managed hosts)

There are two kinds of credential here: the **server-connection** auth below, and
the **model** keys in the next section — keep them separate.

A managed sandbox opens two connections back to the server. The **host tunnel** is
authenticated by the per-launch token directly — the per-Pod token Secret, always
works. But each session's **runner tunnel**, opened by the runner the host spawns,
authenticates with whatever *server* credential it can resolve — **not** the host
token. So how you front the server matters:

- **Header / OIDC-proxy auth, or single-user (no-auth) servers** — the runner
  tunnel needs no extra identity; managed hosts work out of the box. (Verified
  end-to-end on a header-auth server: a `host_type: managed` session launched a
  runner Pod and ran a Claude turn on an injected `CLAUDE_CODE_OAUTH_TOKEN`.)
- **The built-in `accounts` provider (`ZOF_NEUTRAL_AUTH_ENABLED=1`)** — the runner
  tunnel additionally requires a *user* identity, which the per-launch host token
  does not carry, so the runner dial-back is refused (`403`) even though the host
  tunnel connects. This is a framework-level managed-host interaction shared by
  **all** sandbox providers (Docker / Kubernetes / …), not specific to Kubernetes.

So front the server with **header or OIDC auth** — a reverse proxy / IdP injects
the user identity on every request, including the runner WebSocket (see
[`deploy/README.md`](../../../README.md#auth)) — or run it single-user.

## Credentials: no key in the Pod

Runner Pods (`provider: kubernetes`) hold no model key, git token or owner credential.
The server runs one **credential proxy** listener (port `credential_proxy_port`,
default `8788`); each Pod gets its own random route on it and a per-Pod token, kept in
the per-Job Secret next to the launch token, never in the Pod spec.

- **Models.** Put each key in `sandbox.host_config` as `api_key_ref: env:VAR` and set
  `VAR` on the **server**. The Pod's config points at its proxy route instead (OpenAI
  and Anthropic families; others are refused). Model-relay providers are not served
  to Pods yet.
- **Git.** Each GitHub HTTPS repo the session asked for is rewritten to its own proxy
  route, read-only, with a one-repo token from Zof or the owner's GitHub connection.
  Other repos have no route. The host credential route refuses these hosts.
- **Refused:** `secret_name` and `secret_mounts` refuse the launch
  (`credential_proxy_unavailable`), because they would put keys in the Pod.
- **Network.** `networkpolicy.yaml` lets runner Pods reach only the server (tunnel +
  proxy), DNS and public addresses, and opens the proxy port to runner Pods only.
- **One server replica.** Each Pod's route lives in the server process that launched
  it, so run exactly one replica with a `Recreate` rollout (this overlay sets both).
  With several replicas, or a surge rollout, a Pod's traffic can land on a replica
  that doesn't hold its route, and each replica's sweep would end the others' Pods.
  The server can't detect replicas without more RBAC, so this is on you.
- **Server restart.** A restart drops every route. Every 60 s the server ends running
  proxied Pods it holds no route for, so their sessions relaunch on the next message.
  It only looks at Pods labelled with its own `neutral.zof.ai/instance` (its namespace,
  or `instance_id`), so servers sharing a runner namespace never end each other's Pods.
- **NetworkPolicies need an enforcing CNI** (Calico, Cilium, ...). Without one they are
  accepted but do nothing, and only the per-Pod token protects the proxy port.

`provider: agent_sandbox` does not use the proxy yet and still reads `secret_name`.

## Configuration (`sandbox-config.yaml`)

| Key | Meaning |
|---|---|
| `provider` | `kubernetes` (a Job with a fixed 7-day cap) or `agent_sandbox` (an agent-sandbox `Sandbox` that reclaims itself once idle): see [Self-reclaiming sandboxes](#self-reclaiming-sandboxes-provider-agent_sandbox). Both read this same `kubernetes:` block. |
| `server_url` | URL the runner Pod's host dials back to (in-cluster service DNS by default). |
| `keep_warm_s` | Optional, top-level under `sandbox:` (`agent_sandbox` only): seconds an idle sandbox stays warm (runner alive) after the last turn before it suspends — the single idle-suspend timing knob. Maps to the in-sandbox `runner.idle_timeout_s` and is authoritative over an explicit one. Unset → ~1h default. See [Watching and tuning the lifecycle](#watching-and-tuning-the-lifecycle). |
| `host_config` | Optional, top-level under `sandbox:` (provider-agnostic, not inside `kubernetes:`): verbatim in-sandbox `~/.zof-neutral/config.yaml` content installed before `zof-neutral host` starts — e.g. a `providers:` block routing the `pi` harness through a self-hosted gateway (LiteLLM/vLLM). Server-managed: entries injected by a previous launch are replaced or removed on the next launch/resume; config created inside the sandbox survives. Keys as `api_key_ref: env:VAR`, resolved on the server and served through the credential proxy. Validated at server startup. |
| `namespace` | Runner-Pod namespace (defaults to `zof-neutral-sandboxes`). |
| `secret_name` | `agent_sandbox` only: a Secret projected via `envFrom`. Refused for `kubernetes`. |
| `instance_id` | Optional label value naming this server on its proxied Pods (default: `ns-<server namespace>`). Set it when two servers in one namespace share a runner namespace. |
| `credential_proxy_port` | Port runner Pods reach the server's credential proxy on (default `8788`); keep `service-patch.yaml` and `networkpolicy.yaml` in step. |
| `service_account` | ServiceAccount the runner Pods run as (powerless). |
| `image` | Optional runner image override (defaults to the official multi-arch amd64/arm64 host image). |
| `env` | Optional list of SERVER env-var names to inject as literal Pod env (never credentials). |
| `node_selector` | Optional extra node labels, merged with a default `kubernetes.io/arch: amd64` — set that key to `arm64` to schedule runners on arm64 nodes. |
| `resources` | Optional `requests` / `limits` (`cpu` / `memory` / `ephemeral-storage`) override. `ephemeral-storage` has no built-in default (a namespace `LimitRange` may supply one); set a request so the scheduler spreads sandboxes by disk and a limit so the kubelet evicts only a sandbox that exceeds it. |
| `home_size_limit` | Optional `sizeLimit` for the writable-HOME `emptyDir` every runner Pod mounts — default `8Gi`; an explicit `null` restores an unbounded emptyDir. An emptyDir lives on the node's root filesystem, so on nodes with a small root disk one sandbox filling its HOME (tool caches, clones, build output) drives the whole node into disk pressure, and the kubelet then evicts by *node-wide* ranking — it can kill a tiny, innocent Pod to reclaim space from the offender. With a `sizeLimit` the kubelet evicts only the sandbox that outgrew its HOME. Size it above the `ephemeral-storage` limit you expect a session to need; the emptyDir counts against that limit too. |
| `pod_ready_timeout_s` | Optional override for how long to wait for a runner Pod to reach `Running` (schedule + image pull + init container) before failing the launch — default 90s. Raise it for deployments whose host image regularly takes longer to pull. Also settable via env: `ZOF_NEUTRAL_K8S_POD_READY_TIMEOUT_S` (this key takes precedence when both are set). |
| `in_cluster` | Optional cluster-config source: `true` (in-cluster SA only), `false` (kubeconfig only), omit (try in-cluster, then kubeconfig). |
| `kubeconfig` | Optional kubeconfig path for the out-of-cluster fallback (env: `ZOF_NEUTRAL_KUBERNETES_KUBECONFIG`). |
| `pvc_mounts` | Optional pre-created PersistentVolumeClaims mounted into every runner Pod — see [Persistent storage mounts](#persistent-storage-mounts-pvc_mounts). |

## Self-reclaiming sandboxes (`provider: agent_sandbox`)

`provider: kubernetes` runs each sandbox as a `batch/v1` Job capped by
`activeDeadlineSeconds` (7 days). That is a *fixed* lifetime, so an abandoned
sandbox holds a node slot for a week whether or not anything ever ran in it.

`provider: agent_sandbox` runs the identical Pod inside an
[agent-sandbox](https://github.com/kubernetes-sigs/agent-sandbox) `Sandbox`
custom resource, whose `spec.shutdownTime` is a deadline the owner keeps pushing
forward. The server refreshes it for as long as the sandbox has a live runner
tunnel, so:

- a busy sandbox lives as long as work keeps arriving;
- an idle one is reclaimed within one window (default 1h, env
  `ZOF_NEUTRAL_AGENT_SANDBOX_SHUTDOWN_WINDOW_S`);
- the agent-sandbox controller does the teardown, so the Zof Neutral server never
  enumerates or babysits live Pods.

Switching is one line: every other key stays in the same `kubernetes:` block:

```yaml
sandbox:
  provider: agent_sandbox      # was: kubernetes
  server_url: http://zof-neutral.zof-neutral.svc.cluster.local
  kubernetes:
    namespace: zof-neutral-sandboxes
    secret_name: zof-neutral-creds
```

Prerequisites:

1. Install the agent-sandbox controller and its CRDs in the cluster.
2. The `sandboxes` RBAC rule in `role.yaml` (already applied by this overlay).

To prepare spare Pods before sessions arrive, enable
[native warm pools](warm-pool/README.md). Warm mode keeps the same credential
broker and durable Sandbox lifecycle, and adds claim allocation plus an
explicit `pods/exec` grant for post-allocation activation. The linked guide
includes template generation, capacity planning, and opt-in deployment validation.

### Suspend and resume

`shutdownPolicy` is `Retain`, so a lapsed deadline **suspends** the sandbox: the
Pod is torn down, the `Sandbox` object and its volumes stay. Sending a new
message in the session wakes it under the same sandbox id (the server's normal
resume path), and the sandbox keeps its host identity and conversation.

Deleting for good stays explicit: deleting the session terminates it, and a
deployment-wide reaper handles sandboxes abandoned long-term. `kubectl get
sandbox -n zof-neutral-sandboxes` shows suspended ones with `Ready=False`,
`Reason=SandboxExpired`.

### Watching and tuning the lifecycle

**Tune it — one knob.** Set `keep_warm_s` on the sandbox config: how long an idle
sandbox stays warm (its runner alive, so follow-ups are instant) after its runner
stops doing work. The server keeps renewing the sandbox while the runner reports
work and for `keep_warm_s` after that; once it stops, the pod suspends a short
window later (~5 min), so a sandbox is reclaimed roughly `keep_warm_s` after the
agent goes quiet. Only agent work counts: viewing a session or terminal, or a
command left running in a plain shell terminal with no agent turn, does not keep
it warm:

```yaml
sandbox:
  provider: agent_sandbox
  keep_warm_s: 300      # stay warm 5 min after the last turn, then suspend
```

It maps directly to the in-sandbox `runner.idle_timeout_s` and is authoritative
(it wins over an explicit `host_config.runner.idle_timeout_s`). Leave it unset for
the ~1h default. A short value reclaims aggressively; a follow-up **within**
`keep_warm_s` is instant, while one sent after it re-wakes the sandbox on the next
message (the CR + PVC are retained, so the workspace survives). Note the ~5-min
window tail: a `keep_warm_s` of a few seconds still suspends ~5 min after idle
(the window trades a longer linger for headroom against reaping a busy sandbox;
lower it with `ZOF_NEUTRAL_AGENT_SANDBOX_SHUTDOWN_WINDOW_S` for a faster demo).

**Watch it happen.** The reliable view is the `Sandbox` CR itself:

```bash
kubectl get sandbox -n zof-neutral-sandboxes -w
```

`spec.shutdownTime` marches forward while a runner is live (keepalive), then the
CR flips to `Ready=False` / `SandboxExpired` and the Pod is torn down when it
suspends — a *suspend* (resumable, PVC kept), distinct from the deployment-wide
reaper's hard terminate. The server also logs each keepalive at `INFO` from
`zof_neutral.server.managed_host_keepalive` (`kept managed sandbox <id> alive
(provider <p>)`), but that runs on a background thread and may not surface in
every logging setup — treat `kubectl get sandbox -w` as the source of truth.

**Advanced (rarely needed).** agent_sandbox refreshes its deadline every ~60s
under a short ~300s pod-linger window; other managed providers keep a cheaper
~600s cadence, so agent_sandbox's fast refresh doesn't multiply their write load.
`ZOF_NEUTRAL_AGENT_SANDBOX_SHUTDOWN_WINDOW_S` and `ZOF_NEUTRAL_MANAGED_KEEPALIVE_INTERVAL_S`
override the window and cadence for experiments (e.g. a faster demo). Keepalive
runs on its own timer (not the fixed 30s liveness ping), and the create/wake
deadline is floored at a boot grace so a short window never reaps a still-booting
Pod.

### Durable workspace (`ZOF_NEUTRAL_AGENT_SANDBOX_WORKSPACE_SIZE`)

By default `$HOME` is an `emptyDir` and dies with the Pod, so a woken sandbox
starts from an empty workspace. Set a size on the **server** to move `$HOME`
onto a per-sandbox PersistentVolumeClaim instead:

```yaml
env:
  - name: ZOF_NEUTRAL_AGENT_SANDBOX_WORKSPACE_SIZE
    value: "20Gi"
  - name: ZOF_NEUTRAL_AGENT_SANDBOX_STORAGE_CLASS   # optional
    value: "fast-ssd"                            # omit for the default class
```

The claim covers all of `$HOME`, so the workspace, `~/.zof-neutral` and harness
caches all survive a suspend. Requirements and caveats:

- The cluster needs a StorageClass with a dynamic provisioner that supports
  `ReadWriteOnce` (kind ships `standard`). Without one the Pod stays `Pending`
  on an unbound claim.
- One claim per sandbox, named `home-<sandbox-id>`, owned by the `Sandbox`, so
  `terminate` (session delete) cascades it away. Nothing is shared between
  sessions.
- `volumeClaimTemplates` is immutable after a `Sandbox` is created, so enabling
  or resizing this applies to **new** sandboxes only; existing ones keep the
  workspace they were born with.
- This is a different lane from `pvc_mounts` below, which stays what it is:
  pre-created, deployment-global, shared, and rejected at/over `$HOME`. Use
  `pvc_mounts` for shared datasets and caches, this for per-session work.

### Native warm pools

Opt in with `sandbox.agent_sandbox.warm_pool`; see the
[warm-pool guide](warm-pool/README.md). Session identity arrives after allocation,
and each Sandbox gets its own template-created HOME PVC when durable HOME is
enabled. Claims need no environment or volume overrides, and allocated
workspaces are never returned to the spare pool.

An allocated warm Sandbox keeps its original image, mounts, resources, and agent
classifier. Changing that profile can block wake while preserving the Sandbox
and PVC. Versioned pools select profiles for new allocations; existing
allocations are not migrated. Use direct provisioning for new sessions that
need profile changes across suspension.

## Persistent storage mounts (`pvc_mounts`)

Runner Pods are ephemeral by design — the workspace lives on an `emptyDir` and
dies with the Pod. To expose durable data (datasets, model caches, shared
output directories) mount pre-created PersistentVolumeClaims:

1. Create the PV/PVC **in the runner namespace** (`zof-neutral-sandboxes`) out of
   band — via your GitOps repo, with whatever backend your cluster provides
   (NFS/SMB CSI drivers, SAN, cloud disks). Zof Neutral only references the claim;
   it never creates volumes, so the server RBAC stays unchanged.
2. List the claims under `sandbox.kubernetes.pvc_mounts` (see
   `sandbox-config.yaml`). Mount paths may not overlap `/home/zof-neutral`, the
   OS directories, or their ancestors (e.g. `/home`, `/var`) — the server
   rejects such config at startup.

Caveats:

- **Multiple runners share writable claims concurrently** — use a
  `ReadWriteMany`-capable backend (NFS/SMB/CephFS) for anything writable, and
  prefer `read_only: true` (the default) everywhere else: a writable shared
  mount lets one session's agent read and modify what another session wrote,
  and anything written there outlives the Pod and its launch token.
- Runner Pods run as uid/gid 1000660000 with `fsGroup`. NFS `root_squash` and
  SMB ownership mapping must permit that identity (export to the uid, or use
  CSI mount options like `uid=`/`gid=` for SMB); `fsGroupChangePolicy:
  OnRootMismatch` avoids re-chowning large exports on every start.
- `ReadWriteOnce` claims pin all runners to one node — combine with
  `node_selector` deliberately, or the second Pod sits `Pending`.
- A mount visible in the Pod is not automatically visible to a harness's own
  OS-level sandbox (OmniBox path grants are separate).

To verify `host_config` end to end against a live cluster, run
`python packages/neutral/tests/e2e/integrations/deploy/kubernetes/e2e_managed_host_config.py
--server <url>` — it creates a managed session and asserts the injected
config inside the runner Pod.

## Troubleshooting

- **Launch fails fast with a clear reason.** When a Pod can't schedule, pull its
  image, or clone its repo, the launch error carries the diagnosis — recent Pod
  events and a tail of the failed container's log (e.g. the `git clone` error
  from the init container). No need to catch the Pod before it's reaped.
- **Inspect a stuck launch:** `kubectl describe pod <pod> -n zof-neutral-sandboxes`
  and `kubectl logs <pod> -n zof-neutral-sandboxes -c host` (or `-c workspace-prep`
  for the clone step).
- **403 on launch:** the server SA is missing the Role — re-apply this overlay
  and confirm the cross-namespace RoleBinding subject namespace is `zof-neutral`.
- **Clone or model calls get `401` from the proxy:** the server restarted since the
  Pod started (the sweep ends it within a minute), or more than one server replica
  is running; see [Credentials](#credentials-no-key-in-the-pod). A refused connection means the proxy port is
  missing from the Service or blocked by a NetworkPolicy.
- **Host comes online but the session hangs / 403s on the first message:** the
  server is using the built-in `accounts` provider, which doesn't support the
  managed runner dial-back — see [Server auth](#server-auth-managed-hosts) (use
  header/OIDC auth, or run single-user).
- **401 / "could not load Kubernetes configuration":** out of cluster, the server
  can't find a kubeconfig — set `kubeconfig` (or `ZOF_NEUTRAL_KUBERNETES_KUBECONFIG`),
  or unset `in_cluster: true` if it isn't actually running in the cluster.
