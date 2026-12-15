"""What an admin needs to register this server's own app with a provider, and a check of it."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any
from urllib.parse import urlencode, urlsplit

from zof_neutral.tools.connectors.oauth_discovery import (
    OAuthFlowError,
    Upstream,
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
    token_url: str | None,
    client_id: str,
    client_secret: str | None,
    upstream: Upstream,
) -> None:
    """Ask the provider about the app with a made-up code; raises when it refuses the app."""
    url = str(setup.check_url) if setup is not None else token_url
    if url is None:
        raise OAuthFlowError("discovery_invalid")
    form = {
        "client_id": client_id,
        "grant_type": "authorization_code",
        "code": _PLACEHOLDER,
        "token": _PLACEHOLDER,
    }
    if client_secret:
        form["client_secret"] = client_secret
    status, body = await post_form(url, form, upstream)
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, str):
        error = None
    if setup is not None and error in setup.unknown_id:
        raise OAuthFlowError("client_id_rejected")
    if setup is not None and error in setup.wrong_secret:
        raise OAuthFlowError("client_secret_rejected")
    if error in _APP_REFUSED or status in (401, 403):
        raise OAuthFlowError("client_rejected")
    if error is None or error in _PROVIDER_BUSY or status == 429 or status >= 500:
        # No clear refusal of the made-up code, so nothing was learned about the app.
        _logger.warning("App check gave no clear answer http_status=%s", status)
        raise OAuthFlowError("token_unreachable", retryable=True)
