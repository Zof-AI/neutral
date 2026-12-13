"""Ready-made catalog entries: one reviewed YAML file per official vendor MCP server."""

from __future__ import annotations

from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError, field_validator

from zof_neutral.tools.connectors.types import SignIn, ToolRisk

CONNECTORS_PACKAGE = "zof_neutral.resources.connectors"
_SEMVER = r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(-[0-9A-Za-z.-]+)?$"
_HOSTNAME = r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$"


class TemplateError(ValueError):
    """An entry file is invalid; raised at startup so a bad file never ships quietly."""


class ConnectorTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    version: str = Field(pattern=_SEMVER)
    title: str = Field(min_length=1)
    description: str
    vendor: str = Field(min_length=1)
    official_server_docs: HttpUrl
    url: HttpUrl
    sign_in: SignIn
    oauth_scopes: list[str] = Field(default_factory=list)
    tools: dict[str, ToolRisk]
    egress_host: str = Field(max_length=253, pattern=_HOSTNAME)
    #: How far the entry was checked: ``probe`` (docs plus an unauthenticated probe) until a
    #: real member sign-in has been done against the vendor, then ``sign_in``.
    verified: Literal["probe", "sign_in"] = "probe"

    @field_validator("id")
    @classmethod
    def _no_namespace_separator(cls, value: str) -> str:
        if "__" in value:
            raise ValueError("ids cannot contain the tool namespace separator '__'")
        return value

    @field_validator("url", "official_server_docs")
    @classmethod
    def _https_only(cls, value: HttpUrl) -> HttpUrl:
        parsed = urlsplit(str(value))
        if parsed.scheme != "https" or parsed.username or parsed.password or parsed.fragment:
            raise ValueError("entry URLs must be plain HTTPS")
        return value


def load_templates(root: Traversable | Path | None = None) -> dict[str, ConnectorTemplate]:
    """Every ``*.yaml`` entry under *root* (the packaged catalog by default), keyed by id."""
    folder = files(CONNECTORS_PACKAGE) if root is None else root
    templates: dict[str, ConnectorTemplate] = {}
    for item in sorted(folder.iterdir(), key=lambda t: t.name):
        if not item.is_file() or not item.name.endswith(".yaml"):
            continue
        try:
            template = ConnectorTemplate.model_validate(yaml.safe_load(item.read_text()))
        except (yaml.YAMLError, ValidationError) as exc:
            raise TemplateError(f"connector entry {item.name} is invalid: {exc}") from None
        if template.id in templates:
            raise TemplateError(f"connector entry {item.name}: duplicate id {template.id!r}")
        if item.name != f"{template.id}.yaml":
            raise TemplateError(
                f"connector entry {item.name}: file name must be {template.id}.yaml"
            )
        templates[template.id] = template
    return templates
