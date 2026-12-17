"""Warn when a source checkout serves a web UI bundle older than ``apps/web/``.

The bundle is gitignored build output, so a ``git pull`` updates ``apps/web/`` but
not what the server serves; the Vite build stamps ``build-info.json`` so the
CLI can notice.
"""

from __future__ import annotations

import html
import json
import re
import subprocess
from pathlib import Path

from zof_neutral.util.checkout import checkout_path

BUILD_INFO_FILE = "build-info.json"
_GIT_TIMEOUT_S = 2.0
_REBUILD_COMMAND = "pnpm install --frozen-lockfile --filter web && pnpm --filter web run build"
_REBUILD_HINT = f"Run `{_REBUILD_COMMAND}`, then restart."


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    # Best effort: a missing, slow or broken git must never delay or break startup.
    try:
        return subprocess.run(
            ["git", "-C", str(repo_root), *args],
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _stamped_commit(dist: Path) -> tuple[bool, str | None]:
    """Return ``(stamp_present, commit)``; a stamp without a commit was built outside git."""
    try:
        data = json.loads((dist / BUILD_INFO_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError):
        return True, None
    commit = data.get("commit") if isinstance(data, dict) else None
    return True, commit if isinstance(commit, str) and commit else None


def stale_web_ui_warning(dist: Path, repo_root: Path) -> str | None:
    """Return a warning when ``dist`` predates the latest ``apps/web/`` commit, else ``None``.

    Only applies to a git source checkout with a built bundle; any error means no warning.
    """
    try:
        if not (dist / "index.html").is_file():
            return None
        web_dir = checkout_path("web", root=repo_root)
        if not (repo_root / ".git").exists() or web_dir is None or not web_dir.is_dir():
            return None
        web_rel = web_dir.relative_to(repo_root).as_posix()
        present, built = _stamped_commit(dist)
        if present and built is None:
            return None
        log = _git(repo_root, "log", "-1", "--format=%H", "--", web_rel)
        web_commit = log.stdout.strip() if log is not None and log.returncode == 0 else ""
        if not web_commit:
            return None
        if built is not None:
            if built == web_commit:
                return None
            ancestor = _git(repo_root, "merge-base", "--is-ancestor", built, web_commit)
            if ancestor is None or ancestor.returncode != 0:
                return None
        built_label = built[:7] if built is not None else "an unstamped commit"
        return (
            f"  ⚠ web UI is out of date (built from {built_label}, "
            f"apps/web/ changed since {web_commit[:7]}). {_REBUILD_HINT}"
        )
    except Exception:  # noqa: BLE001 - a freshness hint must never block server startup.
        return None


def with_stale_notice(index_html: str) -> str:
    """Return the page with a notice on top that the web app needs a rebuild.

    The server adds it because the old bundle being served can't know it is old.
    """
    command = html.escape(_REBUILD_COMMAND)
    notice = (
        '<div role="status" id="neutral-web-ui-stale" style="position:fixed;top:0;left:0;right:0;'
        "z-index:2147483647;display:flex;flex-wrap:wrap;gap:8px;align-items:center;"
        "justify-content:center;padding:8px 12px;background:#111;color:#fff;"
        'font:13px/1.4 system-ui,sans-serif">'
        "<span>Neutral was updated. In its folder, rebuild the web app with "
        f"<code>{command}</code>, then restart the server.</span>"
        '<button type="button" onclick="this.parentNode.remove()" style="padding:4px 10px;'
        'border:1px solid #777;border-radius:6px;background:none;color:inherit;font:inherit">'
        "Dismiss</button></div>"
    )
    return re.sub(r"<body\b[^>]*>", lambda body: body.group(0) + notice, index_html, count=1)
