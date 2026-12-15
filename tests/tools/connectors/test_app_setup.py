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
from zof_neutral.tools.connectors.oauth_discovery import (
    AuthServerInfo,
    OAuthFlowError,
    Upstream,
)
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


def server(*methods: str) -> AuthServerInfo:
    return AuthServerInfo(
        issuer="https://auth.example.com",
        authorize_url="https://auth.example.com/authorize",
        token_url="https://auth.example.com/token",
        registration_url=None,
        scopes_supported=[],
        resource="https://mcp.example.com/mcp",
        token_auth_methods=methods,
    )


async def check(
    upstream: Upstream,
    template_id: str | None,
    *methods: str,
    secret: str | None = SECRET,
) -> bool:
    setup = load_templates()[template_id].setup if template_id else None
    info = None if template_id else server(*methods)
    return await check_app(setup, info, "app-1", secret, REDIRECT, upstream)


@pytest.mark.parametrize(
    ("template_id", "status", "body", "reason"),
    [
        ("slack", 200, {"ok": False, "error": "invalid_client_id"}, "client_id_rejected"),
        ("slack", 200, {"ok": False, "error": "bad_client_secret"}, "client_secret_rejected"),
        ("slack", 200, {"ok": False, "error": "ratelimited"}, "token_unreachable"),
        ("slack", 503, {}, "token_unreachable"),
        ("github", 404, {"error": "Not Found"}, "client_id_rejected"),
        ("github", 200, {"error": "incorrect_client_credentials"}, "client_secret_rejected"),
        (None, 401, {"error": "invalid_client"}, "client_rejected"),
        (None, 400, {"error": "unauthorized_client"}, "client_rejected"),
        (None, 429, {}, "token_unreachable"),
    ],
)
async def test_check_says_why_the_app_was_refused(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    template_id: str | None,
    status: int,
    body: Any,
    reason: str,
) -> None:
    upstream, _ = answering(monkeypatch, status, body)
    with pytest.raises(OAuthFlowError) as refused:
        await check(upstream, template_id)
    assert refused.value.reason == reason
    assert SECRET not in caplog.text and SECRET not in refused.value.message


@pytest.mark.parametrize(
    ("template_id", "status", "body"),
    [
        ("slack", 200, {"ok": True}),
        ("slack", 200, {"ok": False, "error": "something_new"}),
        ("slack", 200, ["unexpected"]),
        (None, 400, {"error": "invalid_request"}),
        (None, 404, {"error": "not_found"}),
        (None, 400, {}),
    ],
)
async def test_an_unclear_answer_is_never_reported_as_accepted(
    monkeypatch: pytest.MonkeyPatch, template_id: str | None, status: int, body: Any
) -> None:
    upstream, _ = answering(monkeypatch, status, body)
    assert await check(upstream, template_id) is False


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
    assert await check(upstream, template_id) is True
    assert [request.url.host for request in seen] == [host]


@pytest.mark.parametrize(
    ("methods", "secret", "basic", "in_form"),
    [
        (("client_secret_basic",), SECRET, True, False),
        ((), SECRET, True, False),
        (("client_secret_post",), SECRET, False, True),
        (("none",), None, False, False),
    ],
)
async def test_check_sends_the_app_the_way_the_sign_in_will(
    monkeypatch: pytest.MonkeyPatch,
    methods: tuple[str, ...],
    secret: str | None,
    basic: bool,
    in_form: bool,
) -> None:
    upstream, seen = answering(monkeypatch, 400, {"error": "invalid_grant"})
    assert await check(upstream, None, *methods, secret=secret) is True
    form = parse_qs(seen[0].content.decode())
    assert seen[0].headers.get("authorization", "").startswith("Basic ") is basic
    assert ("client_secret" in form) is in_form
    assert form["redirect_uri"] == [REDIRECT] and len(form["code_verifier"][0]) >= 43
