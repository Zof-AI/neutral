"""Carry a repo's text-only OpenCode config into a session that skips repo config discovery.

OpenCode's project-config switch is all-or-nothing. A session whose serve holds a provider
key turns it off so repo plugins, formatters and MCP servers never run beside the key; this
module brings back the parts that are only text (instructions, skills, agents, commands).
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
from collections.abc import Iterator, Mapping
from pathlib import Path

from zof_neutral.harnesses.opencode_native.provider import _strip_jsonc_comments

_CONFIG_FILES = ("opencode.json", "opencode.jsonc")
# The markdown OpenCode 2.0.x reads from a config directory; plugins/ and tools/ are code.
_MARKDOWN_PATTERNS = (
    "agent/**/*.md",
    "agents/**/*.md",
    "mode/*.md",
    "modes/*.md",
    "command/**/*.md",
    "commands/**/*.md",
)
_SKILL_DIRS = (
    (".opencode", "skill"),
    (".opencode", "skills"),
    (".claude", "skills"),
    (".agents", "skills"),
)
_TEXT_KEYS = ("agents", "commands")
_MANIFEST = "repo-mirror.json"
# Config substitution would resolve these to an env value or a file's content.
_SUBSTITUTIONS = ("{env:", "{file:")


def _substitutes(value: object) -> bool:
    return any(marker in json.dumps(value) for marker in _SUBSTITUTIONS)


def _string_list(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _dirs_up(start: Path) -> list[Path]:
    """Return *start* and its ancestors, outermost first (nearer dirs then win)."""
    return list(reversed([start, *start.parents]))


def _instruction_stop(workspace: Path, home: Path) -> Path:
    """Mirror OpenCode: AGENTS.md is searched up to the home dir, else the repo root."""
    if workspace.is_relative_to(home) and workspace != home:
        return home
    for candidate in (workspace, *workspace.parents):
        if (candidate / ".git").exists():
            return candidate.parent
    return workspace.parent


def _read_config(path: Path) -> Mapping[str, object]:
    try:
        data = json.loads(_strip_jsonc_comments(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _config_files(directory: Path) -> Iterator[Path]:
    for base in (directory, directory / ".opencode"):
        for name in _CONFIG_FILES:
            if (base / name).is_file():
                yield base / name


def _copy_markdown(source_root: Path, dest_root: Path, copied: list[str]) -> None:
    root = source_root.resolve()
    for pattern in _MARKDOWN_PATTERNS:
        for source in sorted(source_root.glob(pattern)):
            # A symlink could point the copy at any file the runner can read.
            if source.is_symlink() or not source.resolve().is_relative_to(root):
                continue
            relative = source.relative_to(source_root)
            dest = dest_root / relative
            dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(source, dest)
            copied.append(relative.as_posix())


def clear_repo_text_mirror(xdg_config_home: Path) -> None:
    """Remove the markdown an earlier launch copied, so a stale copy never shadows the repo."""
    dest_root = xdg_config_home / "opencode"
    _clear_previous_copies(dest_root)
    (dest_root / _MANIFEST).unlink(missing_ok=True)


def _clear_previous_copies(dest_root: Path) -> None:
    manifest = dest_root / _MANIFEST
    try:
        previous = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    for relative in previous if isinstance(previous, list) else []:
        target = (dest_root / str(relative)).resolve()
        if target.is_relative_to(dest_root.resolve()):
            with contextlib.suppress(OSError):
                target.unlink()


def mirror_repo_text_config(
    workspace: Path, xdg_config_home: Path, *, home: Path
) -> dict[str, object]:
    """
    Copy the repo's agent and command markdown into the session config dir.

    :param workspace: The session's working directory.
    :param xdg_config_home: The per-session ``XDG_CONFIG_HOME``.
    :param home: The user's home dir; its own ``.claude``/``.agents`` already load.
    :returns: Config keys to merge (see :func:`merge_repo_text_config`); never plugins,
        formatters, MCP servers or permissions.
    """
    workspace = workspace.resolve()
    home = home.resolve()
    dest_root = xdg_config_home / "opencode"
    dest_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _clear_previous_copies(dest_root)

    stop = _instruction_stop(workspace, home)
    search = [d for d in _dirs_up(workspace) if d.is_relative_to(stop) and d != stop]
    instructions = [str(d / "AGENTS.md") for d in search if (d / "AGENTS.md").is_file()]
    skills: list[str] = []
    copied: list[str] = []
    text: dict[str, dict[str, object]] = {}
    default_agent: str | None = None
    for directory in _dirs_up(workspace):
        for parent, child in _SKILL_DIRS:
            if directory == home and parent != ".opencode":
                continue
            if (directory / parent / child).is_dir():
                skills.append(str(directory / parent / child))
        if (directory / ".opencode").is_dir():
            _copy_markdown(directory / ".opencode", dest_root, copied)
        for config_file in _config_files(directory):
            config = _read_config(config_file)
            for key in _TEXT_KEYS:
                entries = config.get(key)
                if isinstance(entries, dict):
                    text.setdefault(key, {}).update(
                        {str(k): v for k, v in entries.items() if not _substitutes(v)}
                    )
            agent = config.get("default_agent")
            if isinstance(agent, str) and not _substitutes(agent):
                default_agent = agent
            for skill in _string_list(config.get("skills")):
                if not _substitutes(skill):
                    expanded = os.path.expanduser(skill) if skill.startswith("~/") else skill
                    is_url = "://" in expanded
                    skills.append(expanded if is_url else str(workspace / expanded))
            for pattern in _string_list(config.get("instructions")):
                if _substitutes(pattern):
                    continue
                if "://" in pattern or os.path.isabs(pattern):
                    instructions.append(pattern)
                    continue
                for base in [config_file.parent, *search]:
                    instructions.extend(str(p) for p in sorted(base.glob(pattern)) if p.is_file())

    if copied:
        (dest_root / _MANIFEST).write_text(json.dumps(sorted(copied)), encoding="utf-8")
    else:
        (dest_root / _MANIFEST).unlink(missing_ok=True)
    fragment: dict[str, object] = {}
    if instructions:
        fragment["instructions"] = list(dict.fromkeys(instructions))
    if skills:
        fragment["skills"] = list(dict.fromkeys(skills))
    fragment.update({key: value for key, value in text.items() if value})
    if default_agent is not None:
        fragment["default_agent"] = default_agent
    return fragment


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
    for key in _TEXT_KEYS:
        extra = fragment.get(key)
        if isinstance(extra, dict) and extra:
            existing = merged.get(key)
            merged[key] = {**extra, **(existing if isinstance(existing, dict) else {})}
    if "default_agent" in fragment:
        merged.setdefault("default_agent", fragment["default_agent"])
    return merged
