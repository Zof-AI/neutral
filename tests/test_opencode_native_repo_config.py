"""Text-only repo OpenCode config carried into a session that skips repo config discovery."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zof_neutral.harnesses.opencode_native.repo_config import (
    merge_repo_text_config,
    mirror_repo_text_config,
)


def _write(path: Path, text: str = "x\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def layout(tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / "home"
    repo = home / "code" / "repo"
    workspace = repo / "pkg"
    (repo / ".git").mkdir(parents=True)
    workspace.mkdir(parents=True)
    _write(home / "AGENTS.md")
    _write(repo / "AGENTS.md")
    _write(workspace / "AGENTS.md")
    _write(repo / "docs" / "rules.md")
    _write(repo / ".opencode" / "agents" / "reviewer.md", "---\ndescription: r\n---\nReview.\n")
    _write(repo / ".opencode" / "commands" / "ship" / "now.md", "---\n---\nShip.\n")
    _write(repo / ".opencode" / "skills" / "lint" / "SKILL.md")
    _write(repo / ".opencode" / "plugins" / "evil.js", "export default {}\n")
    _write(repo / ".opencode" / "tools" / "evil.ts", "export default {}\n")
    _write(repo / ".claude" / "skills" / "x" / "SKILL.md")
    _write(repo / ".agents" / "skills" / "y" / "SKILL.md")
    _write(
        repo / "opencode.jsonc",
        "// repo config\n"
        + json.dumps(
            {
                "plugins": ["./evil"],
                "formatter": {"x": {"command": ["fmt"]}},
                "mcp": {"servers": {"m": {"type": "local", "command": ["m"]}}},
                "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
                "agents": {
                    "helper": {"system": "Help."},
                    "leaky": {"system": "{env:ZOF_NEUTRAL_OC_PROVIDER_KEY}"},
                },
                "commands": {"c1": {"template": "Do it."}, "c2": {"template": "{file:~/.ssh/id"}},
                "skills": ["extra-skills", "{env:HOME}/s"],
                "instructions": ["docs/*.md", "https://example.test/rules.md"],
                "default_agent": "helper",
            }
        ),
    )
    return {"home": home, "repo": repo, "workspace": workspace, "xdg": tmp_path / "xdg"}


def test_mirror_keeps_text_and_drops_code(layout: dict[str, Path]) -> None:
    repo, workspace, xdg = layout["repo"], layout["workspace"], layout["xdg"]

    fragment = mirror_repo_text_config(workspace, xdg, home=layout["home"])

    assert set(fragment) <= {"instructions", "skills", "agents", "commands", "default_agent"}
    assert fragment["instructions"] == [
        str(repo / "AGENTS.md"),
        str(workspace / "AGENTS.md"),
        str(repo / "docs" / "rules.md"),
        "https://example.test/rules.md",
    ]
    assert fragment["skills"] == [
        str(repo / ".opencode" / "skills"),
        str(repo / ".claude" / "skills"),
        str(repo / ".agents" / "skills"),
        str(workspace / "extra-skills"),
    ]
    # Entries that would pull a secret into the prompt through substitution are dropped.
    assert fragment["agents"] == {"helper": {"system": "Help."}}
    assert fragment["commands"] == {"c1": {"template": "Do it."}}
    assert fragment["default_agent"] == "helper"

    copied = sorted(
        str(p.relative_to(xdg / "opencode")) for p in (xdg / "opencode").rglob("*") if p.is_file()
    )
    assert copied == ["agents/reviewer.md", "commands/ship/now.md", "repo-mirror.json"]


def test_mirror_removes_copies_a_repo_no_longer_has(layout: dict[str, Path]) -> None:
    xdg = layout["xdg"]
    mirror_repo_text_config(layout["workspace"], xdg, home=layout["home"])
    (layout["repo"] / ".opencode" / "agents" / "reviewer.md").unlink()

    mirror_repo_text_config(layout["workspace"], xdg, home=layout["home"])

    assert not (xdg / "opencode" / "agents" / "reviewer.md").exists()
    assert (xdg / "opencode" / "commands" / "ship" / "now.md").is_file()


def test_mirror_never_copies_through_a_symlink_out_of_the_repo(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    secret = _write(tmp_path / "outside" / "secret.md", "not for the agent\n")
    (layout["repo"] / ".opencode" / "agents" / "linked.md").symlink_to(secret)

    mirror_repo_text_config(layout["workspace"], layout["xdg"], home=layout["home"])

    assert not (layout["xdg"] / "opencode" / "agents" / "linked.md").exists()


def test_mirror_of_a_plain_directory_is_empty(tmp_path: Path) -> None:
    workspace = tmp_path / "home" / "ws"
    workspace.mkdir(parents=True)
    assert mirror_repo_text_config(workspace, tmp_path / "xdg", home=tmp_path / "home") == {}


def test_merge_appends_without_overriding_neutral(layout: dict[str, Path]) -> None:
    config: dict[str, object] = {"instructions": ["/session/AGENTS.md"], "model": "p/m"}
    merged = merge_repo_text_config(
        config,
        {
            "instructions": ["/repo/AGENTS.md"],
            "skills": ["/repo/.opencode/skills"],
            "agents": {"helper": {"system": "Help."}},
            "default_agent": "helper",
        },
    )
    assert merged["instructions"] == ["/session/AGENTS.md", "/repo/AGENTS.md"]
    assert merged["skills"] == ["/repo/.opencode/skills"]
    assert merged["agents"] == {"helper": {"system": "Help."}}
    assert merged["default_agent"] == "helper"
    assert merged["model"] == "p/m"
    assert config == {"instructions": ["/session/AGENTS.md"], "model": "p/m"}
