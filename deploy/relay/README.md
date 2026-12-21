# Model relay

The model relay keeps the real model credential away from agents. It runs outside the agent
sandbox, holds the upstream key or Entra token, and forwards model calls for sessions the runner
registered. Agents only get a relay URL and a short-lived `zrt_` session token.

The relay reads its config only from its own read-only file (`relay.example.yaml` shows every
key; the limits listed are the defaults). It serves two unix sockets: `control.sock` (health,
register, revoke) and `data.sock` (model calls).

## Install as a VM unit

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin zof-relay
sudo python3 -m venv /opt/zof-relay
sudo /opt/zof-relay/bin/pip install ./zof_neutral-*.whl   # from `uv build --wheel`
sudo install -d -m 0755 /etc/zof-relay
sudo install -m 0644 relay.example.yaml /etc/zof-relay/relay.yaml   # then edit it
sudo install -m 0644 zof-model-relay.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now zof-model-relay
```

`zof-neutral model-relay --config <path>` runs the same entry point.

Create or pick the group, then set `Group=` in the unit, before starting it. Socket access is by group: the directory is `0750`
and the sockets `0660`, owned `zof-relay:<group>`, so only processes with that gid can connect.
gVisor checks mode bits, not host ACLs. Under Docker userns-remap, pick the host group whose gid
is the subgid start (in `/etc/subgid`) plus the runner's gid inside the container; with plain
`runc`, use the runner's own gid.

A key file (`LoadCredential=` or `source: file`) must be readable by the relay's uid or group;
otherwise model calls get `503 credential_unavailable`.

## Host container under gVisor

gVisor blocks host unix sockets unless asked. Add a named runtime to `/etc/docker/daemon.json`
(the default runtime is unchanged) and restart Docker:

```json
{"runtimes": {"runsc-uds": {"path": "/usr/bin/runsc", "runtimeArgs": ["--host-uds=open"]}}}
```

Run the host container with `--runtime=runsc-uds -v /run/zof-relay:/run/zof-relay`, as a user
in the relay's group. With plain `runc`, only the bind mount is needed.

## Docker compose and Kubernetes

- Compose: `docker compose --profile model-relay up -d` in `deploy/docker` starts the relay with
  `./relay` (your `relay.yaml` and key file) mounted only into it, and a `relay-sockets` volume for
  host containers. Set `ZOF_RELAY_CLIENT_GID` to the host container's runner gid when it is not
  the host image's default (1000660000).
- Kubernetes: `deploy/kubernetes/model-relay-sidecar.yaml` runs the relay as a sidecar with its
  own uid, the key mounted only into it, data on loopback TCP and control on a socket.

## Check health

```bash
sudo curl --unix-socket /run/zof-relay/control.sock http://relay/health
```

`{"ok": true, "credential": "ready"}` means the relay can reach its credential.
`"unavailable"` means model calls get `503 credential_unavailable` until it can; see
`journalctl -u zof-model-relay`.

## Point the runner at the relay

In the runner's `~/.zof-neutral/config.yaml` (the relay never reads this file):

```yaml
model_relay:
  control_socket: /run/zof-relay/control.sock
  data_socket: /run/zof-relay/data.sock
providers:
  relay:
    kind: gateway
    relay: true            # no base_url, key or auth_command: the relay adds the credential
    openai:
      models: {default: example-large}
inference:
  harnesses:
    codex-native: {provider: relay, model_allowlist: [example-large, example-small]}
    opencode-native: {provider: relay, model_allowlist: [example-large, example-small]}
    pi-native: {provider: relay, model_allowlist: [example-large, example-small]}
```

With this block, Codex, OpenCode and Pi reach models only through the relay; other harnesses don't
start.

## Docker sandboxes

A Docker sandbox gets no socket mounts, so the server reaches the relay for it:

- Put the `model_relay` block in the **server's** own `config.yaml`, and run the server as a
  user in the relay's socket group. The server still refuses `sandbox.host_config.model_relay`.
- Keep the relay provider (`relay: true`) and the `inference.harnesses` bindings in
  `sandbox.host_config`, as above.

The sandbox's credential proxy registers one relay session per sandbox and relay provider,
for the models the config names, and renews it when the relay forgets it. The box sees a plain
OpenAI-compatible endpoint (its proxy route) and the proxy's session token. It never gets the
relay socket or a `zrt_` token. If the relay is down or the server has no `model_relay` block,
the sandbox is not created (`credential_proxy_unavailable`).
