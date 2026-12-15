"""Setting up a provider's app: the prefilled link, and the check that saves nothing."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from zof_neutral.tools.connectors import oauth_discovery
from zof_neutral.tools.connectors.app_setup import check_app, setup_view
from zof_neutral.tools.connectors.egress import EgressBoundary
from zof_neutral.tools.connectors.oauth_discovery import OAuthFlowError, Upstream
from zof_neutral.tools.connectors.templates import load_templates
from zof_neutral.tools.connectors.types import SignIn

REDIRECT = "https://neutral.example.com/v1/connectors/oauth/callback"
SECRET = "app-secret-71ce"


def link(template_id: str) -> tuple[str, dict[str, list[str]]]:
    view = setup_view(load_templates()[template_id], REDIRECT)
    assert view is not None
    url = urlsplit(view["app_url"])
    return f"{url.scheme}://{url.netloc}{url.path}", parse_qs(url.query)


def test_slack_link_fills_in_the_redirect_url_scopes_and_mcp() -> None:
    page, query = link("slack")
    assert page == "https://api.slack.com/apps"
    assert query["new_app"] == ["1"]
    manifest = json.loads(query["manifest_json"][0])
    assert manifest["oauth_config"]["redirect_urls"] == [REDIRECT]
    assert manifest["oauth_config"]["scopes"]["user"] == load_templates()["slack"].oauth_scopes
    assert manifest["settings"]["is_mcp_enabled"] is True


def test_github_link_asks_for_read_permissions_only() -> None:
    page, query = link("github")
    assert page == "https://github.com/settings/apps/new"
    assert query["callback_urls[]"] == [REDIRECT]
    assert query["webhook_active"] == ["false"] and query["public"] == ["false"]
    for permission in ("metadata", "contents", "issues", "pull_requests"):
        assert query[permission] == ["read"]
    assert len(query["name"][0]) <= 34  # GitHub's limit


def test_every_entry_that_cannot_register_itself_has_setup_steps() -> None:
    templates = load_templates()
    assert {t.id for t in templates.values() if t.setup is not None} == {"github", "slack"}
    for template in templates.values():
        assert set(template.tool_titles) == set(template.tools)
        assert template.setup is None or template.sign_in in (SignIn.OAUTH, SignIn.GITHUB)


def answering(
    monkeypatch: pytest.MonkeyPatch, status: int, body: Any
) -> tuple[Upstream, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body)

    monkeypatch.setattr(
        oauth_discovery, "guarded_transport", lambda *_a, **_k: httpx.MockTransport(handle)
    )
    return Upstream(EgressBoundary(mode="public")), seen


@pytest.mark.parametrize(
    ("template_id", "status", "body", "reason"),
    [
        ("slack", 200, {"ok": False, "error": "invalid_client_id"}, "client_id_rejected"),
        ("slack", 200, {"ok": False, "error": "bad_client_secret"}, "client_secret_rejected"),
        ("slack", 200, {"ok": False, "error": "ratelimited"}, "token_unreachable"),
        ("slack", 200, {"ok": True}, "token_unreachable"),
        ("slack", 503, {}, "token_unreachable"),
        ("slack", 200, ["unexpected"], "token_unreachable"),
        ("github", 404, {"error": "Not Found"}, "client_id_rejected"),
        ("github", 200, {"error": "incorrect_client_credentials"}, "client_secret_rejected"),
        (None, 401, {"error": "invalid_client"}, "client_rejected"),
        (None, 400, {"error": "unauthorized_client"}, "client_rejected"),
        (None, 400, {}, "token_unreachable"),
    ],
)
async def test_check_never_accepts_without_a_clear_answer(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    template_id: str | None,
    status: int,
    body: Any,
    reason: str,
) -> None:
    upstream, _ = answering(monkeypatch, status, body)
    setup = load_templates()[template_id].setup if template_id else None
    with pytest.raises(OAuthFlowError) as refused:
        await check_app(setup, "https://auth.example.com/token", "app-1", SECRET, upstream)
    assert refused.value.reason == reason
    assert SECRET not in caplog.text and SECRET not in refused.value.message


@pytest.mark.parametrize(
    ("template_id", "error", "host"),
    [
        ("slack", "invalid_auth", "slack.com"),
        ("github", "bad_verification_code", "github.com"),
        (None, "invalid_grant", "auth.example.com"),
    ],
)
async def test_check_accepts_an_app_whose_made_up_code_alone_is_refused(
    monkeypatch: pytest.MonkeyPatch, template_id: str | None, error: str, host: str
) -> None:
    upstream, seen = answering(monkeypatch, 200, {"error": error})
    setup = load_templates()[template_id].setup if template_id else None
    await check_app(setup, "https://auth.example.com/token", "app-1", SECRET, upstream)
    assert [request.url.host for request in seen] == [host]
