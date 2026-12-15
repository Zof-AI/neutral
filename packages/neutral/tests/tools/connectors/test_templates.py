from pathlib import Path

import pytest
import yaml

from zof_neutral.tools.connectors.templates import (
    ConnectorTemplate,
    TemplateError,
    load_templates,
)
from zof_neutral.tools.connectors.types import SignIn, ToolRisk


def entry(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "notes",
        "version": "1.0.0",
        "title": "Notes",
        "description": "Read and write notes.",
        "vendor": "Example Inc.",
        "official_server_docs": "https://docs.example.com/mcp",
        "url": "https://mcp.example.com/mcp",
        "sign_in": "oauth",
        "oauth_scopes": ["notes:read"],
        "tools": {"search": "read", "create_note": "write"},
        "egress_host": "mcp.example.com",
    }
    return {**base, **over}


def write(root: Path, name: str, data: dict[str, object]) -> None:
    (root / name).write_text(yaml.safe_dump(data))


def test_loads_a_valid_entry(tmp_path: Path) -> None:
    write(tmp_path, "notes.yaml", entry())
    templates = load_templates(tmp_path)
    assert list(templates) == ["notes"]
    notes = templates["notes"]
    assert notes.sign_in is SignIn.OAUTH
    assert notes.tools == {"search": ToolRisk.READ, "create_note": ToolRisk.WRITE}


def test_github_sign_in_wraps_the_built_in_connection(tmp_path: Path) -> None:
    write(tmp_path, "notes.yaml", entry(sign_in="github"))
    assert load_templates(tmp_path)["notes"].sign_in is SignIn.GITHUB


def test_packaged_catalog_loads_with_no_entry_files() -> None:
    templates = load_templates()
    assert all(isinstance(t, ConnectorTemplate) for t in templates.values())


def test_load_templates_rejects_http_url(tmp_path: Path) -> None:
    write(tmp_path, "notes.yaml", entry(url="http://mcp.example.com/mcp"))
    with pytest.raises(TemplateError, match=r"notes\.yaml"):
        load_templates(tmp_path)


def test_rejects_unknown_field(tmp_path: Path) -> None:
    write(tmp_path, "notes.yaml", entry(tenant="example-workspace"))
    with pytest.raises(TemplateError, match=r"notes\.yaml"):
        load_templates(tmp_path)


def test_rejects_duplicate_id(tmp_path: Path) -> None:
    write(tmp_path, "notes.yaml", entry())
    write(tmp_path, "notes2.yaml", entry())
    with pytest.raises(TemplateError, match="duplicate"):
        load_templates(tmp_path)


def test_file_name_must_match_id(tmp_path: Path) -> None:
    write(tmp_path, "other.yaml", entry())
    with pytest.raises(TemplateError, match="file name"):
        load_templates(tmp_path)


@pytest.mark.parametrize(
    "override",
    [
        {"version": "1"},
        {"id": "Bad Id"},
        {"id": "a__b"},
        {"sign_in": "password"},
        {"tools": {"search": "harmless"}},
        {"egress_host": "https://mcp.example.com"},
        {"url": "https://user:pass@mcp.example.com/mcp"},
    ],
)
def test_rejects_invalid_values(tmp_path: Path, override: dict[str, object]) -> None:
    data = entry(**override)
    write(tmp_path, f"{data['id']}.yaml", data)
    with pytest.raises(TemplateError):
        load_templates(tmp_path)


@pytest.mark.parametrize("content", ["- just\n- a list\n", "id: [unclosed\n", ""])
def test_rejects_unreadable_file(tmp_path: Path, content: str) -> None:
    (tmp_path / "notes.yaml").write_text(content)
    with pytest.raises(TemplateError, match=r"notes\.yaml"):
        load_templates(tmp_path)


def test_templates_are_frozen(tmp_path: Path) -> None:
    write(tmp_path, "notes.yaml", entry())
    notes = load_templates(tmp_path)["notes"]
    with pytest.raises(ValueError):
        notes.url = "https://elsewhere.example.com"  # type: ignore[misc]  # frozen model
