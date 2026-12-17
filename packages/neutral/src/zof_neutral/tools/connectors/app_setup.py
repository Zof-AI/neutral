"""What an admin needs to register this server's own app with a provider, and a check of it."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any
from urllib.parse import urlencode, urlsplit

from zof_neutral.tools.connectors.oauth_discovery import (
    AuthServerInfo,
    OAuthClient,
    OAuthFlowError,
    Upstream,
    auth_method_for,
    client_form,
    post_form,
)
from zof_neutral.tools.connectors.templates import AppSetup, ConnectorTemplate

_logger = logging.getLogger(__name__)

# The name suggested for the app an admin makes; they can change it on the provider's page.
APP_NAME = "Neutral"

# The code and token are made up, so a provider that knows the app refuses only those.
_PLACEHOLDER = "zof-neutral-setup-check"
# RFC 6749 section 5.2: the app itself was refused, not the made-up code.
_APP_REFUSED = frozenset({"invalid_client", "unauthorized_client"})
_PROVIDER_BUSY = frozenset(
    {"ratelimited", "internal_error", "fatal_error", "service_unavailable", "server_error"}
)


def scopes_to_tick(template: ConnectorTemplate) -> list[str]:
    setup = template.setup
    if setup is not None and setup.permissions:
        return [f"{name}: {access}" for name, access in setup.permissions.items()]
    return list(template.oauth_scopes)


def app_page(template: ConnectorTemplate, setup: AppSetup, redirect_uri: str | None) -> str:
    """The provider's new-app page, with everything it accepts in a link already filled in."""
    if redirect_uri is None:
        return str(setup.app_url)
    if setup.prefill == "slack_manifest":
        manifest = {
            "display_information": {"name": APP_NAME},
            "oauth_config": {
                "redirect_urls": [redirect_uri],
                "scopes": {"user": template.oauth_scopes},
            },
            "settings": {"is_mcp_enabled": True, "token_rotation_enabled": False},
        }
        query = {
            "new_app": "1",
            "manifest_json": json.dumps(manifest, separators=(",", ":")),
        }
    else:
        parsed = urlsplit(redirect_uri)
        # GitHub App names are unique across GitHub, so each server gets its own.
        suffix = hashlib.sha256(redirect_uri.encode()).hexdigest()[:6]
        query = {
            "name": f"{APP_NAME} {suffix}",
            "url": f"{parsed.scheme}://{parsed.netloc}",
            "callback_urls[]": redirect_uri,
            "webhook_active": "false",
            "public": "false",
            **setup.permissions,
        }
    return f"{setup.app_url}?{urlencode(query)}"


def setup_view(template: ConnectorTemplate, redirect_uri: str | None) -> dict[str, Any] | None:
    setup = template.setup
    if setup is None:
        return None
    return {
        "app_url": app_page(template, setup, redirect_uri),
        "steps": list(setup.steps),
        "scopes": scopes_to_tick(template),
        "requires_https": setup.requires_https,
    }


async def check_app(
    setup: AppSetup | None,
    info: AuthServerInfo | None,
    client_id: str,
    client_secret: str | None,
    redirect_uri: str | None,
    upstream: Upstream,
) -> bool:
    """Ask the provider about the app with a made-up code.

    Raises when it refuses the app; ``False`` when its answer says nothing about the app.
    """
    if setup is not None:
        # Both providers with their own check take the app in the form.
        url, method = str(setup.check_url), "client_secret_post"
        bad_code = frozenset(setup.accepted)
    elif info is not None:
        # The same way the real sign-in will send it.
        url, method = info.token_url, auth_method_for(info, bool(client_secret))
        bad_code = frozenset({"invalid_grant"})
    else:
        raise OAuthFlowError("discovery_invalid")
    form, headers = client_form(
        OAuthClient(client_id, client_secret, method),
        {
            "grant_type": "authorization_code",
            "code": _PLACEHOLDER,
            "token": _PLACEHOLDER,
            # Long enough for PKCE, so no server stops at a missing parameter first.
            "code_verifier": _PLACEHOLDER * 2,
            **({"redirect_uri": redirect_uri} if redirect_uri else {}),
        },
    )
    status, body = await post_form(url, form, headers, upstream)
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, str):
        error = None
    if setup is not None and error in setup.unknown_id:
        raise OAuthFlowError("client_id_rejected")
    if setup is not None and error in setup.wrong_secret:
        raise OAuthFlowError("client_secret_rejected")
    if error in _APP_REFUSED or status == 401:
        raise OAuthFlowError("client_rejected")
    if error in _PROVIDER_BUSY or status == 429 or status >= 500:
        raise OAuthFlowError("token_unreachable", retryable=True)
    if error in bad_code:
        return True
    _logger.warning("App check was inconclusive http_status=%s", status)
    return False
