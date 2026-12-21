"""A started server with accounts on keeps the single-user marker; none of these paths
may treat it as one person, since every signed-in member would get the owner's powers."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.factory.agent_rules import agent_owner
from zof_neutral.runtime.agent_cache import _enforces_handler_allowlist
from zof_neutral.server.auth import RESERVED_USER_LOCAL
from zof_neutral.server.registry_gateway import registry_user
from zof_neutral.server.routes._session_create_validation import require_user_agent_visible
from zof_neutral.server.routes._sessions.orchestration import turn_caller
from zof_neutral.server.routes.connections_base import ConnectionError
from zof_neutral.server.routes.session_mcp_servers import assert_mcp_server_request_safe
from zof_neutral.server.schemas import UpsertMCPServerRequest


@pytest.fixture()
def accounts_on(monkeypatch: pytest.MonkeyPatch) -> None:
    """`zof-neutral start` with accounts: the marker is set and people sign in."""
    monkeypatch.setenv("ZOF_NEUTRAL_LOCAL_SINGLE_USER", "1")
    monkeypatch.delenv("ZOF_NEUTRAL_AUTH_PROVIDER", raising=False)
    monkeypatch.delenv("ZOF_NEUTRAL_OIDC_ISSUER", raising=False)
    monkeypatch.setenv("ZOF_NEUTRAL_AUTH_ENABLED", "1")


@pytest.fixture()
def single_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """The no-login single-user server: the marker with header auth."""
    monkeypatch.setenv("ZOF_NEUTRAL_LOCAL_SINGLE_USER", "1")
    monkeypatch.delenv("ZOF_NEUTRAL_AUTH_PROVIDER", raising=False)
    monkeypatch.delenv("ZOF_NEUTRAL_AUTH_ENABLED", raising=False)


def _stdio() -> UpsertMCPServerRequest:
    return UpsertMCPServerRequest(
        name="srv", transport="stdio", command="/bin/sh", args=["-c", "x"]
    )


def _http(url: str) -> UpsertMCPServerRequest:
    return UpsertMCPServerRequest(name="srv", transport="http", url=url)


@pytest.mark.usefixtures("accounts_on")
def test_stdio_mcp_server_refused_with_accounts() -> None:
    with pytest.raises(ZofNeutralError) as exc:
        assert_mcp_server_request_safe(_stdio())
    assert exc.value.code == ErrorCode.FORBIDDEN


@pytest.mark.usefixtures("accounts_on")
def test_internal_http_mcp_server_refused_with_accounts() -> None:
    with pytest.raises(ZofNeutralError) as exc:
        assert_mcp_server_request_safe(_http("http://127.0.0.1:3000/mcp"))
    assert exc.value.code == ErrorCode.FORBIDDEN


@pytest.mark.usefixtures("single_user")
def test_stdio_and_loopback_mcp_server_still_allowed_single_user() -> None:
    assert_mcp_server_request_safe(_stdio())
    assert_mcp_server_request_safe(_http("http://127.0.0.1:3000/mcp"))


@pytest.mark.usefixtures("accounts_on")
def test_registry_user_needs_a_named_person_with_accounts() -> None:
    with pytest.raises(ConnectionError):
        registry_user(None)
    assert registry_user({"run_as": "member@example.com"}) == "member@example.com"


@pytest.mark.usefixtures("single_user")
def test_registry_user_falls_back_to_local_single_user() -> None:
    assert registry_user(None) == RESERVED_USER_LOCAL


@pytest.mark.usefixtures("accounts_on")
def test_tenant_bundles_need_registered_handlers_with_accounts() -> None:
    assert _enforces_handler_allowlist(expand_env=False) is True


@pytest.mark.usefixtures("single_user")
def test_single_user_keeps_custom_handlers() -> None:
    assert _enforces_handler_allowlist(expand_env=False) is False


@pytest.mark.usefixtures("accounts_on")
def test_unowned_project_has_no_owner_with_accounts() -> None:
    assert agent_owner(cast(Any, SimpleNamespace(user_id=None))) is None


@pytest.mark.usefixtures("single_user")
def test_unowned_project_belongs_to_local_single_user() -> None:
    assert agent_owner(cast(Any, SimpleNamespace(user_id=None))) == RESERVED_USER_LOCAL


@pytest.mark.usefixtures("accounts_on")
def test_turn_without_a_person_is_nobodys_with_accounts() -> None:
    assert turn_caller(None) is None
    assert turn_caller("member@example.com") == "member@example.com"


@pytest.mark.usefixtures("single_user")
def test_turn_without_a_person_is_local_single_user() -> None:
    assert turn_caller(None) == RESERVED_USER_LOCAL


@pytest.mark.usefixtures("accounts_on")
def test_local_installed_agent_hidden_from_anonymous_caller_with_accounts() -> None:
    agent = SimpleNamespace(
        id="a1", operator_authored=False, session_id=None, created_by=RESERVED_USER_LOCAL
    )
    with pytest.raises(ZofNeutralError) as exc:
        require_user_agent_visible(agent, None)
    assert exc.value.code == ErrorCode.NOT_FOUND


@pytest.mark.usefixtures("single_user")
def test_local_installed_agent_visible_single_user() -> None:
    agent = SimpleNamespace(
        id="a1", operator_authored=False, session_id=None, created_by=RESERVED_USER_LOCAL
    )
    require_user_agent_visible(agent, None)
