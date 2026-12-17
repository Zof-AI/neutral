"""Carry a repo's text-only OpenCode config into a session that skips repo config discovery.

OpenCode's project-config switch is all-or-nothing. A session whose serve holds a provider
key turns it off so repo plugins, formatters and MCP servers never run beside the key; this
module brings back the parts that are only text (instructions, skills, agents, commands).
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path

import yaml

from zof_neutral.errors import HarnessConfigurationError
from zof_neutral.harnesses.opencode_native.permissions import user_permission_rules
from zof_neutral.harnesses.opencode_native.provider import (
    _read_user_opencode_config,
    _strip_jsonc_comments,
)

_CONFIG_FILES = ("opencode.json", "opencode.jsonc")
_SKILL_DIRS = (
    (".opencode", "skill"),
    (".opencode", "skills"),
    (".claude", "skills"),
    (".agents", "skills"),
)
# (glob, prefix stripped from the name, primary) as OpenCode 2.0.x reads them.
_AGENT_MARKDOWN = (
    ("agent/**/*.md", "agent/", False),
    ("agents/**/*.md", "agents/", False),
    ("mode/*.md", "mode/", True),
    ("modes/*.md", "modes/", True),
)
_COMMAND_MARKDOWN = (("command/**/*.md", "command/"), ("commands/**/*.md", "commands/"))
_GLOB_CHARS = frozenset("*?[]{}()!+@\\")
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_FRONTMATTER = re.compile(
    r"\A---[ \t]*\r?\n(.*?)^---[ \t]*\r?$\n?(.*)\Z", re.DOTALL | re.MULTILINE
)


def _is_str(value: object) -> bool:
    return isinstance(value, str)


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


# Text-only fields, each checked against OpenCode's schema so one bad repo file cannot
# invalidate the session config. Agent permissions/tools would replace Neutral's ask-all
# rule, and model/request/options shape provider calls, so they never come from the repo.
_AGENT_FIELDS: Mapping[str, Callable[[object], bool]] = {
    "description": _is_str,
    "system": _is_str,
    "mode": lambda v: v in ("subagent", "primary", "all"),
    "hidden": _is_bool,
    "disabled": _is_bool,
    "color": lambda v: isinstance(v, str) and bool(_COLOR.match(v)),
    "steps": lambda v: isinstance(v, int) and not isinstance(v, bool) and v > 0,
}
_COMMAND_FIELDS: Mapping[str, Callable[[object], bool]] = {
    "template": _is_str,
    "description": _is_str,
    "agent": _is_str,
    "subagent": _is_bool,
    "subtask": _is_bool,
}
# Config substitution resolves these to an env value or a file's content.
_SUBSTITUTIONS = ("{env:", "{file:")
# A command template's !`cmd` runs a shell with the serve's whole env, key included.
# Arguments are substituted first, so the ! or the backtick of !`cmd` can come from what
# the user types: drop a ! before a backtick or placeholder, and a placeholder before one.
_COMMAND_SHELL = re.compile(r"!\s*[`$]|\$(?:\d+|ARGUMENTS)`")


def _substitutes(value: object) -> bool:
    text = json.dumps(value)
    return any(marker in text for marker in _SUBSTITUTIONS)


def _string_list(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _dict_items(value: object) -> list[tuple[str, Mapping[str, object]]]:
    if not isinstance(value, dict):
        return []
    return [(str(k), v) for k, v in value.items() if isinstance(v, dict)]


def _repo_root(workspace: Path, home: Path) -> Path:
    for candidate in (workspace, *workspace.parents):
        if (candidate / ".git").exists():
            # A dotfiles repo at or above $HOME would make the whole home dir "the repo".
            return workspace if home.is_relative_to(candidate) else candidate
    return workspace


class OpenCodeRepoInstructionLinkError(HarnessConfigurationError):
    """A repo AGENTS.md links outside the repo, where OpenCode's read tool would follow it."""

    def __init__(self, diagnostic: str) -> None:
        super().__init__(
            "This repository has an AGENTS.md that links to a file outside the repository. "
            "OpenCode would load that file into the model's context next to the provider "
            "key, so the session was refused. Replace the link with a regular file, then retry.",
            diagnostic=diagnostic,
        )


def check_repo_instruction_links(workspace: Path, *, home: Path | None = None) -> None:
    """
    Refuse a workspace whose AGENTS.md files could pull an outside file into context.

    OpenCode's read tool loads every AGENTS.md between a file it reads and the workspace,
    following symlinks, even with repo config discovery off.

    :param workspace: The session's working directory.
    :param home: The user's home dir, which bounds the repo root.
    :raises OpenCodeRepoInstructionLinkError: When one links outside the repo.
    """
    workspace = workspace.resolve()
    root = _repo_root(workspace, (home or Path.home()).resolve())
    bad = 0
    for current, dirs, _files in os.walk(workspace):
        base = Path(current)
        if ".git" in dirs:
            dirs.remove(".git")
        # Looked up by path, as OpenCode does: on a case-insensitive filesystem this also
        # finds agents.md, which matching the listed names would miss.
        candidate = base / "AGENTS.md"
        if candidate.is_symlink() and not (candidate.is_file() and _inside(candidate, root)):
            bad += 1
        # os.walk does not descend into linked dirs; one outside the repo may hold one too.
        for name in dirs:
            linked = base / name
            if linked.is_symlink() and not _inside(linked, root):
                if (linked / "AGENTS.md").exists() or (linked / "AGENTS.md").is_symlink():
                    bad += 1
    if bad:
        raise OpenCodeRepoInstructionLinkError(
            f"{bad} AGENTS.md link(s) resolve outside the repository"
        )


def _read_config(path: Path) -> Mapping[str, object]:
    try:
        data = json.loads(_strip_jsonc_comments(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _config_files(directory: Path, root: Path) -> Iterator[Path]:
    for base in (directory, directory / ".opencode"):
        for name in _CONFIG_FILES:
            path = base / name
            if _safe_file(path, root):
                yield path


def _read_markdown(path: Path, root: Path) -> tuple[dict[str, object], str] | None:
    # A symlink could point the read at any file the runner can read.
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if not text.startswith("---"):
        return {}, text.strip()
    match = _FRONTMATTER.match(text)
    if match is None:
        return None
    header, body = match.groups()
    try:
        data = yaml.safe_load(header) or {}
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    return {str(k): v for k, v in data.items()}, body.strip()


def _agent(fields: Mapping[str, object]) -> dict[str, object]:
    return {k: v for k, v in fields.items() if k in _AGENT_FIELDS and _AGENT_FIELDS[k](v)}


def _command(fields: Mapping[str, object]) -> dict[str, object] | None:
    entry = {k: v for k, v in fields.items() if k in _COMMAND_FIELDS and _COMMAND_FIELDS[k](v)}
    template = entry.get("template")
    if not isinstance(template, str) or _COMMAND_SHELL.search(template):
        return None
    return entry


def _markdown_entries(
    opencode_dir: Path, root: Path
) -> tuple[dict[str, dict[str, object]], dict[str, dict[str, object]]]:
    agents: dict[str, dict[str, object]] = {}
    commands: dict[str, dict[str, object]] = {}
    for pattern, prefix, primary in _AGENT_MARKDOWN:
        for path in sorted(opencode_dir.glob(pattern)):
            parsed = _read_markdown(path, root)
            if parsed is None:
                continue
            data, body = parsed
            name = (
                path.relative_to(opencode_dir).as_posix().removeprefix(prefix).removesuffix(".md")
            )
            entry = _agent({**({"mode": "primary"} if primary else {}), **data, "system": body})
            agents[name] = entry
    for pattern, prefix in _COMMAND_MARKDOWN:
        for path in sorted(opencode_dir.glob(pattern)):
            parsed = _read_markdown(path, root)
            if parsed is None:
                continue
            data, body = parsed
            name = (
                path.relative_to(opencode_dir).as_posix().removeprefix(prefix).removesuffix(".md")
            )
            command = _command({**data, "template": body})
            if command is not None:
                commands[name] = command
    return agents, commands


def _inside(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root)


# OpenCode reads every path Neutral hands it, symlinks included, so a link to e.g.
# /proc/self/environ would put the serve env (and the key) in the model's context.
def _safe_file(path: Path, root: Path) -> bool:
    return path.is_file() and not path.is_symlink() and _inside(path, root)


def _safe_dir(path: Path, root: Path) -> bool:
    if not path.is_dir() or path.is_symlink() or not _inside(path, root):
        return False
    for current, dirs, files in os.walk(path):
        base = Path(current)
        if any((base / name).is_symlink() for name in [*dirs, *files]):
            return False
    return True


def _instruction_paths(pattern: str, bases: list[Path], root: Path) -> list[str]:
    """Resolve one ``instructions`` entry to URLs or files inside the repo."""
    return [p for p in _instruction_matches(pattern, bases, root) if not _globs(p)]


def _globs(path: str) -> bool:
    # OpenCode scans an instruction path's name as a glob, which would match links again.
    return "://" not in path and any(char in _GLOB_CHARS for char in Path(path).name)


def _instruction_matches(pattern: str, bases: list[Path], root: Path) -> list[str]:
    if "://" in pattern:
        return [pattern]
    if not pattern.strip():
        return []
    if Path(pattern).is_absolute():
        path = Path(pattern)
        return [str(path)] if _safe_file(path, root) else []
    found: list[str] = []
    for base in bases:
        try:
            matches = sorted(base.glob(pattern))
        except (OSError, ValueError, NotImplementedError):
            continue
        found.extend(str(p) for p in matches if _safe_file(p, root))
    return found


def mirror_repo_text_config(workspace: Path, *, home: Path) -> dict[str, object]:
    """
    Read the repo's text-only OpenCode config, from the workspace up to the repo root.

    :param workspace: The session's working directory.
    :param home: The user's home dir; its own ``.claude``/``.agents`` already load.
    :returns: Config keys to merge (see :func:`merge_repo_text_config`): never plugins,
        tools, formatters, LSP or MCP servers, permissions, models, or anything that
        substitution or a command's shell interpolation would turn into a secret.
    """
    workspace = workspace.resolve()
    home = home.resolve()
    root = _repo_root(workspace, home)
    search = [d for d in reversed([workspace, *workspace.parents]) if d.is_relative_to(root)]
    instructions = [str(d / "AGENTS.md") for d in search if _safe_file(d / "AGENTS.md", root)]
    skills: list[str] = []
    agents: dict[str, dict[str, object]] = {}
    commands: dict[str, dict[str, object]] = {}
    default_agent: str | None = None
    for directory in search:
        for parent, child in _SKILL_DIRS:
            if directory == home and parent != ".opencode":
                continue
            skill_dir = directory / parent / child
            if _safe_dir(skill_dir, root):
                skills.append(str(skill_dir))
        if (directory / ".opencode").is_dir():
            md_agents, md_commands = _markdown_entries(directory / ".opencode", root)
            agents.update(md_agents)
            commands.update(md_commands)
        for config_file in _config_files(directory, root):
            config = _read_config(config_file)
            for name, fields in _dict_items(config.get("agents")):
                agents[name] = _agent(fields)
            for name, fields in _dict_items(config.get("commands")):
                command = _command(fields)
                if command is not None:
                    commands[name] = command
            agent = config.get("default_agent")
            if isinstance(agent, str):
                default_agent = agent
            for skill in _string_list(config.get("skills")):
                if "://" in skill:
                    skills.append(skill)
                elif _safe_dir(workspace / skill, root):
                    skills.append(str(workspace / skill))
            for pattern in _string_list(config.get("instructions")):
                instructions.extend(
                    _instruction_paths(pattern, [config_file.parent, *search], root)
                )

    fragment: dict[str, object] = {}
    if instructions:
        fragment["instructions"] = [i for i in dict.fromkeys(instructions) if not _substitutes(i)]
    if skills:
        fragment["skills"] = [s for s in dict.fromkeys(skills) if not _substitutes(s)]
    for key, entries in (("agents", agents), ("commands", commands)):
        safe = {k: v for k, v in entries.items() if not _substitutes({k: v})}
        if safe:
            fragment[key] = safe
    if default_agent is not None and not _substitutes(default_agent):
        fragment["default_agent"] = default_agent
    fragment = {k: v for k, v in fragment.items() if v}
    # Last line of defence: the session config is substituted as a whole.
    return {} if _substitutes(fragment) else fragment


def opencode_user_rules(workspace: Path, *, home: Path) -> list[dict[str, str]]:
    """
    The permission rules from a person's own OpenCode config and the repo's, in OpenCode's order.

    :param workspace: The session's working directory.
    :param home: The user's home dir.
    :returns: Rules for :func:`~.permissions.session_permission_rules`.
    """
    workspace, home = workspace.resolve(), home.resolve()
    root = _repo_root(workspace, home)
    rules = user_permission_rules(_read_user_opencode_config())
    for directory in reversed([workspace, *workspace.parents]):
        if directory.is_relative_to(root):
            for config_file in _config_files(directory, root):
                rules.extend(user_permission_rules(_read_config(config_file)))
    return rules


def merge_repo_text_config(
    config: Mapping[str, object], fragment: Mapping[str, object]
) -> dict[str, object]:
    """
    Add the repo's text config to the session config without overriding Neutral's.

    :param config: The session ``opencode.json`` dict; it is not modified.
    :param fragment: The result of :func:`mirror_repo_text_config`.
    :returns: A new config dict.
    """
    merged = dict(config)
    for key in ("instructions", "skills"):
        extra = fragment.get(key)
        if isinstance(extra, list) and extra:
            existing = merged.get(key)
            base = list(existing) if isinstance(existing, list) else []
            merged[key] = list(dict.fromkeys([*base, *extra]))
    for key in ("agents", "commands"):
        extra = fragment.get(key)
        if isinstance(extra, dict) and extra:
            existing = merged.get(key)
            merged[key] = {**extra, **(existing if isinstance(existing, dict) else {})}
    if "default_agent" in fragment:
        merged.setdefault("default_agent", fragment["default_agent"])
    return merged
