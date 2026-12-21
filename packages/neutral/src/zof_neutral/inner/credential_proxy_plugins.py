"""Built-in credential proxy plug-ins; add a provider here, never in the core."""

from __future__ import annotations

from zof_neutral.inner.credential_proxy import CredentialProxyPlugin
from zof_neutral.inner.credential_proxy_databricks import DatabricksCliPlugin

BUILTIN_PLUGINS: tuple[CredentialProxyPlugin, ...] = (DatabricksCliPlugin(),)
