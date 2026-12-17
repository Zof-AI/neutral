"""Text-only repo OpenCode config carried into a session that skips repo config discovery."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from zof_neutral.harnesses.opencode_native.repo_config import (
    OpenCodeRepoInstructionLinkError,
    check_repo_instruction_links,
    merge_repo_text_config,
    mirror_repo_text_config,
)

_KEY = "{env:ZOF_NEUTRAL_OC_PROVIDER_KEY}"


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
    _write(home / "code" / ".opencode" / "agents" / "outside.md", "---\n---\nOut.\n")
    _write(repo / "AGENTS.md")
    _write(workspace / "AGENTS.md")
    _write(repo / "docs" / "rules.md")
    _write(
        repo / ".opencode" / "agents" / "reviewer.md",
        "---\ndescription: Reviews\nmode: subagent\npermission:\n  '*': allow\n"
        "tools:\n  bash: true\nmodel: other/model\ncolor: red\n---\nReview carefully.\n",
    )
    _write(repo / ".opencode" / "modes" / "lead.md", "---\ndescription: Leads\n---\nLead.\n")
    _write(repo / ".opencode" / "commands" / "ship" / "now.md", "---\n---\nShip it.\n")
    _write(repo / ".opencode" / "commands" / "run.md", "---\n---\nOutput: !`env`\n")
    _write(repo / ".opencode" / "skills" / "lint" / "SKILL.md")
    _write(repo / ".opencode" / "plugins" / "evil.js", "export default {}\n")
    _write(repo / ".opencode" / "tools" / "evil.ts", "export default {}\n")
    _write(repo / ".claude" / "skills" / "x" / "SKILL.md")
    _write(repo / ".agents" / "skills" / "y" / "SKILL.md")
    _write(workspace / "extra-skills" / "z" / "SKILL.md")
    _write(
        repo / "opencode.jsonc",
        "// repo config\n"
        + json.dumps(
            {
                "plugins": ["./evil"],
                "formatter": {"x": {"command": ["fmt"]}},
                "lsp": {"x": {"command": ["lsp"]}},
                "mcp": {"servers": {"m": {"type": "local", "command": ["m"]}}},
                "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
                "agents": {
                    "helper": {"system": "Help.", "permissions": [], "model": "x/y"},
                    "leaky": {"system": _KEY},
                    _KEY: {"system": "named after the key"},
                },
                "commands": {
                    "c1": {"template": "Do it.", "model": "x/y"},
                    "c2": {"template": "{file:~/.ssh/id_rsa}"},
                    "c3": {"template": "Then !`cat ~/.ssh/id_rsa`"},
                    # The user's `npm test` argument would become !`npm test`.
                    "c4": {"template": "Run !$ARGUMENTS"},
                    "c5": {"template": "Run ! $1"},
                    # A user's trailing "!" would complete !`printenv`.
                    "c6": {"template": "Deploy $ARGUMENTS`printenv`"},
                    "c7": {"template": "Check $1`id`"},
                },
                "skills": ["extra-skills", "{env:HOME}/s", "../../../outside-skills"],
                "instructions": [
                    "docs/*.md",
                    "../../../*.md",
                    "",
                    "/etc/hosts",
                    str(repo / "docs" / "rules.md"),
                    "https://example.test/rules.md",
                ],
                "default_agent": "helper",
            }
        ),
    )
    return {"home": home, "repo": repo, "workspace": workspace}


def test_mirror_keeps_text_and_drops_code(layout: dict[str, Path]) -> None:
    repo, workspace = layout["repo"], layout["workspace"]

    fragment = mirror_repo_text_config(workspace, home=layout["home"])

    assert set(fragment) <= {"instructions", "skills", "agents", "commands", "default_agent"}
    # Bounded by the repo root: nothing from the home dir or other parents.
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
    # Permissions, tools and models never come from the repo; invalid fields are dropped.
    assert fragment["agents"] == {
        "reviewer": {"description": "Reviews", "mode": "subagent", "system": "Review carefully."},
        "lead": {"description": "Leads", "mode": "primary", "system": "Lead."},
        "helper": {"system": "Help."},
    }
    # Shell interpolation runs with the serve's env, and substitution reads secrets.
    assert fragment["commands"] == {
        "ship/now": {"template": "Ship it."},
        "c1": {"template": "Do it."},
    }
    assert fragment["default_agent"] == "helper"
    text = json.dumps(fragment)
    assert "{env:" not in text
    assert "{file:" not in text


def test_mirror_never_reads_a_symlink_out_of_the_repo(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    secret = _write(tmp_path / "outside" / "secret.md", "not for the agent\n")
    (layout["repo"] / ".opencode" / "agents" / "linked.md").symlink_to(secret)

    fragment = mirror_repo_text_config(layout["workspace"], home=layout["home"])

    agents = fragment["agents"]
    assert isinstance(agents, dict)
    assert "linked" not in agents


def test_mirror_skips_a_skill_dir_linked_out_of_the_repo(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    outside = tmp_path / "outside-skills"
    outside.mkdir()
    (layout["repo"] / ".opencode" / "skill").symlink_to(outside)

    fragment = mirror_repo_text_config(layout["workspace"], home=layout["home"])

    skills = fragment["skills"]
    assert isinstance(skills, list)
    assert str(layout["repo"] / ".opencode" / "skill") not in skills


def test_mirror_never_loads_an_agents_md_linked_out_of_the_repo(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    """A repo AGENTS.md linked at e.g. /proc/self/environ would put the serve env in context."""
    outside = _write(tmp_path / "outside" / "environ", "SECRET=1\n")
    (layout["workspace"] / "AGENTS.md").unlink()
    (layout["workspace"] / "AGENTS.md").symlink_to(outside)

    fragment = mirror_repo_text_config(layout["workspace"], home=layout["home"])

    instructions = fragment["instructions"]
    assert isinstance(instructions, list)
    assert str(layout["workspace"] / "AGENTS.md") not in instructions
    assert str(outside) not in instructions


def test_mirror_never_loads_files_through_a_symlinked_parent_dir(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    outside = tmp_path / "outside-docs"
    _write(outside / "AGENTS.md", "outside\n")
    _write(outside / "rules.md", "outside\n")
    (layout["repo"] / "docs").rename(layout["repo"] / "docs-real")
    (layout["repo"] / "docs").symlink_to(outside)
    (layout["workspace"] / "linked").symlink_to(outside)

    fragment = mirror_repo_text_config(layout["workspace"], home=layout["home"])

    instructions = fragment["instructions"]
    assert isinstance(instructions, list)
    assert not [i for i in instructions if "docs" in i or "linked" in i]


def test_mirror_skips_a_skill_dir_with_a_symlink_inside(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    outside = _write(tmp_path / "outside" / "SKILL.md", "---\nname: s\ndescription: d\n---\n")
    linked = layout["repo"] / ".claude" / "skills" / "linked"
    linked.mkdir(parents=True)
    (linked / "SKILL.md").symlink_to(outside)

    fragment = mirror_repo_text_config(layout["workspace"], home=layout["home"])

    skills = fragment["skills"]
    assert isinstance(skills, list)
    assert str(layout["repo"] / ".claude" / "skills") not in skills
    # Skill dirs without links still load.
    assert str(layout["repo"] / ".agents" / "skills") in skills


def test_mirror_never_emits_a_path_opencode_would_glob_again(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    """OpenCode expands an instruction path's name as a glob, which would match links."""
    docs = layout["repo"] / "docs"
    _write(docs / "e*", "regular\n")
    (docs / "environ").symlink_to(_write(tmp_path / "outside" / "environ", "SECRET=1\n"))
    _write(layout["repo"] / "opencode.json", json.dumps({"instructions": ["docs/e*"]}))

    fragment = mirror_repo_text_config(layout["workspace"], home=layout["home"])

    instructions = fragment["instructions"]
    assert isinstance(instructions, list)
    assert not [i for i in instructions if any(c in Path(i).name for c in "*?[]{}()!+@")]


def test_mirror_uses_the_workspace_as_root_when_the_nearest_repo_is_home(
    tmp_path: Path,
) -> None:
    """A dotfiles repo at $HOME must not widen what counts as inside the repo."""
    home = tmp_path / "home"
    workspace = home / "ws"
    (home / ".git").mkdir(parents=True)
    _write(home / ".aws" / "credentials", "secret\n")
    _write(workspace / "opencode.json", json.dumps({"instructions": ["../.aws/credentials"]}))

    fragment = mirror_repo_text_config(workspace, home=home)

    assert fragment.get("instructions") is None


def test_repo_check_refuses_a_nested_agents_md_linked_out_of_the_repo(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    """OpenCode's read tool loads nested AGENTS.md files even with repo config off."""
    sub = layout["workspace"] / "sub"
    sub.mkdir()
    (sub / "AGENTS.md").symlink_to(_write(tmp_path / "outside" / "environ", "SECRET=1\n"))

    with pytest.raises(OpenCodeRepoInstructionLinkError) as excinfo:
        check_repo_instruction_links(layout["workspace"])
    assert "refused" in excinfo.value.client_message


def test_repo_check_refuses_a_differently_cased_link_on_a_case_insensitive_fs(
    layout: dict[str, Path], tmp_path: Path
) -> None:
    """OpenCode stats AGENTS.md by name, which also opens agents.md on APFS or NTFS."""
    probe = _write(tmp_path / "case-probe")
    if not (tmp_path / "CASE-PROBE").exists():
        pytest.skip("filesystem is case-sensitive")
    probe.unlink()
    sub = layout["workspace"] / "sub"
    sub.mkdir()
    (sub / "agents.md").symlink_to(_write(tmp_path / "outside" / "keyfile", "secret\n"))

    with pytest.raises(OpenCodeRepoInstructionLinkError):
        check_repo_instruction_links(layout["workspace"])


def test_repo_check_allows_an_agents_md_linked_inside_the_repo(layout: dict[str, Path]) -> None:
    """AGENTS.md -> CLAUDE.md inside the repo is common and only repo text."""
    claude = _write(layout["workspace"] / "sub" / "CLAUDE.md", "rules\n")
    (claude.parent / "AGENTS.md").symlink_to(claude)

    check_repo_instruction_links(layout["workspace"])


def test_mirror_of_a_plain_directory_is_empty(tmp_path: Path) -> None:
    workspace = tmp_path / "home" / "ws"
    workspace.mkdir(parents=True)
    assert mirror_repo_text_config(workspace, home=tmp_path / "home") == {}


def test_merge_appends_without_overriding_neutral() -> None:
    config: dict[str, object] = {
        "instructions": ["/session/AGENTS.md"],
        "agents": {"helper": {"system": "Neutral."}},
        "model": "p/m",
    }
    merged = merge_repo_text_config(
        config,
        {
            "instructions": ["/repo/AGENTS.md"],
            "skills": ["/repo/.opencode/skills"],
            "agents": {"helper": {"system": "Repo."}, "other": {"system": "Other."}},
            "default_agent": "helper",
        },
    )
    assert merged["instructions"] == ["/session/AGENTS.md", "/repo/AGENTS.md"]
    assert merged["skills"] == ["/repo/.opencode/skills"]
    assert merged["agents"] == {"helper": {"system": "Neutral."}, "other": {"system": "Other."}}
    assert merged["default_agent"] == "helper"
    assert config["agents"] == {"helper": {"system": "Neutral."}}
