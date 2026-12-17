"""The packaged catalog entries: official HTTPS servers whose risky tools start blocked."""

from __future__ import annotations

import httpx
import pytest
from mcp.types import LATEST_PROTOCOL_VERSION
from pydantic import HttpUrl

from zof_neutral.tools.connectors.policy import default_rule
from zof_neutral.tools.connectors.probe import resource_metadata_url
from zof_neutral.tools.connectors.templates import ConnectorTemplate, load_templates
from zof_neutral.tools.connectors.types import ConnectorSource, SignIn, ToolRisk, ToolRule

ENTRIES = load_templates()


def test_ready_made_entries_valid() -> None:
    assert 1 <= len(ENTRIES) <= 6
    for template in ENTRIES.values():
        assert str(template.url).startswith("https://"), template.id
        assert str(template.official_server_docs).startswith("https://"), template.id
        assert template.tools, template.id
        assert template.sign_in in (SignIn.OAUTH, SignIn.GITHUB), template.id
        assert HttpUrl(str(template.url)).host == template.egress_host, template.id
        # No entry has had a real member sign-in yet; flip to sign_in only after one.
        assert template.verified == "probe", template.id
        for name, risk in template.tools.items():
            rule = default_rule(ConnectorSource.TEMPLATE, risk)
            if risk in (ToolRisk.WRITE, ToolRisk.DESTRUCTIVE):
                assert rule is ToolRule.BLOCK, (template.id, name)
            else:
                assert rule is ToolRule.ALLOW, (template.id, name)


def test_at_most_one_entry_wraps_the_built_in_github_connection() -> None:
    wrapped = [t for t in ENTRIES.values() if t.sign_in is SignIn.GITHUB]
    assert len(wrapped) <= 1
    assert all(not t.oauth_scopes for t in wrapped)


@pytest.mark.live_connectors
@pytest.mark.parametrize("template", list(ENTRIES.values()), ids=list(ENTRIES))
async def test_live_initialize_asks_for_oauth(template: ConnectorTemplate) -> None:
    """Unauthenticated ``initialize`` only: no sign-in, no token, no spend."""
    async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
        response = await client.post(
            str(template.url),
            json={
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {
                    "protocolVersion": LATEST_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "zof-neutral-live-check", "version": "1"},
                },
            },
            headers={"Accept": "application/json, text/event-stream"},
        )
    assert response.status_code == 401
    assert resource_metadata_url(response.headers.get("www-authenticate")) is not None
