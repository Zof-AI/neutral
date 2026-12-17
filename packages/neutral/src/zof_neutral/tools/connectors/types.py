"""Enums and frozen records shared by the connector catalog, store and resolver."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Literal


class ConnectorKind(StrEnum):
    MCP = "mcp"
    DATABASE = "database"


class SignIn(StrEnum):
    NONE = "none"
    API_KEY = "api_key"
    BEARER = "bearer"
    OAUTH = "oauth"
    # The member's existing built-in GitHub connection, not a new credential.
    GITHUB = "github"


class ToolRule(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    BLOCK = "block"


class ToolRisk(StrEnum):
    READ = "read"
    WRITE = "write"
    DESTRUCTIVE = "destructive"


class ConnectorSource(StrEnum):
    TEMPLATE = "template"
    CUSTOM = "custom"
    OPERATOR = "operator"


@dataclass(frozen=True)
class Connector:
    id: str
    workspace_id: int
    kind: ConnectorKind
    title: str
    url: str
    sign_in: SignIn
    source: ConnectorSource
    template_id: str | None
    template_version: str | None
    shared_account: bool
    egress_host: str | None
    created_by: str
    created_at: int
    tools_refreshed_at: int | None
    last_ok_at: int | None
    last_error_kind: str | None
    disabled: bool


@dataclass(frozen=True)
class ConnectorTool:
    connector_id: str
    name: str
    risk: ToolRisk | None
    schema_sha256: str
    first_seen_at: int
    needs_review: bool
    removed: bool
    #: The server's own name for people to read, already cut to one short plain line.
    title: str | None = None


@dataclass(frozen=True)
class RuleRow:
    """A stored rule; ``rule`` stays a raw string so the resolver can fail closed on junk."""

    connector_id: str
    tool: str
    scope: Literal["workspace", "user"]
    user_id: str | None
    rule: str
    set_by: str
    set_at: int
