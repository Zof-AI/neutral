"""Environment-variable names a server-managed sandbox host launches with.

Leaf module with no third-party or heavy first-party imports. A process that
only needs these names — the warm-pool readiness probe in
:mod:`zof_neutral.host.warm_bootstrap`, which a warm Pod runs on a one-second
cadence — can read them without importing :mod:`zof_neutral.host.identity` and the
YAML/config machinery it pulls in.
"""

from __future__ import annotations

import os

# The server provisions the sandbox, generates the identity + launch token, and
# injects all three so the host registers under the server-chosen identity
# without persisting anything to the sandbox's config.yaml (managed sandboxes
# are disposable). HOST_TOKEN is the tunnel credential (see
# MANAGED_HOST_TOKEN_HEADER in zof_neutral.host.identity); HOST_ID / HOST_NAME
# override the identity file and must be set together.
HOST_TOKEN_ENV_VAR = "ZOF_NEUTRAL_HOST_TOKEN"
HOST_ID_ENV_VAR = "ZOF_NEUTRAL_HOST_ID"
HOST_NAME_ENV_VAR = "ZOF_NEUTRAL_HOST_NAME"

# Set by the managed-sandbox host image/Pod spec, never on a person's own host.
# Claude Code's devcontainer convention sets it too, so such a devcontainer is
# treated as managed, like the git and Databricks credential gates already do.
MANAGED_SANDBOX_ENV_VAR = "IS_SANDBOX"

# Set only by our Docker and Kubernetes launchers (refused as an env passthrough there).
# Unlike IS_SANDBOX, which devcontainers set too, it marks a box we started and own.
MANAGED_BOX_ENV_VAR = "ZOF_NEUTRAL_MANAGED_BOX"

# The box's own credential-proxy base URL, set by the launcher; its repo routes under it are
# the only plain-http remotes a room may push to, and only through the server's push window.
GIT_PROXY_URL_ENV_VAR = "ZOF_NEUTRAL_GIT_PROXY_URL"


def in_managed_sandbox() -> bool:
    """Return whether this process runs inside a server-managed sandbox host."""
    return (os.environ.get(MANAGED_SANDBOX_ENV_VAR) or "").strip() == "1"


def in_launcher_managed_box() -> bool:
    """Return whether this process runs in a box our launcher started, not a devcontainer."""
    return in_managed_sandbox() and (os.environ.get(MANAGED_BOX_ENV_VAR) or "").strip() == "1"
