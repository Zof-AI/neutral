from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from zof_neutral.server import web_ui_freshness
from zof_neutral.server.web_ui_freshness import stale_web_ui_warning


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_web(repo: Path, content: str) -> str:
    (repo / "web" / "app.ts").write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", content)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "web").mkdir(parents=True)
    _git(root.parent, "init", "-q", str(root))
    _git(root, "config", "user.email", "t@example.com")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "commit.gpgsign", "false")
    return root


def _dist(tmp_path: Path, commit: str | None, *, stamp: bool = True) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text("<html></html>")
    if stamp:
        (dist / "build-info.json").write_text(
            json.dumps({"commit": commit, "built_at": "2026-12-11T00:00:00Z"})
        )
    return dist


def test_stale_stamp_warns(repo: Path, tmp_path: Path) -> None:
    old = _commit_web(repo, "v1")
    new = _commit_web(repo, "v2")
    msg = stale_web_ui_warning(_dist(tmp_path, old), repo)
    assert msg is not None
    assert "web UI is out of date" in msg
    assert old[:7] in msg and new[:7] in msg
    assert "pnpm --filter web run build" in msg


def test_fresh_stamp_no_warning(repo: Path, tmp_path: Path) -> None:
    head = _commit_web(repo, "v1")
    assert stale_web_ui_warning(_dist(tmp_path, head), repo) is None


def test_stamp_newer_than_web_change_no_warning(repo: Path, tmp_path: Path) -> None:
    _commit_web(repo, "v1")
    (repo / "README").write_text("x")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "docs")
    assert stale_web_ui_warning(_dist(tmp_path, _git(repo, "rev-parse", "HEAD")), repo) is None


def test_missing_stamp_in_checkout_warns(repo: Path, tmp_path: Path) -> None:
    _commit_web(repo, "v1")
    msg = stale_web_ui_warning(_dist(tmp_path, None, stamp=False), repo)
    assert msg is not None and "web UI is out of date" in msg


def test_stamp_without_commit_skips_check(repo: Path, tmp_path: Path) -> None:
    _commit_web(repo, "v1")
    assert stale_web_ui_warning(_dist(tmp_path, None), repo) is None


def test_not_a_git_checkout_no_warning(tmp_path: Path) -> None:
    release_root = tmp_path / "site-packages"
    (release_root / "web").mkdir(parents=True)
    assert stale_web_ui_warning(_dist(tmp_path, None, stamp=False), release_root) is None


def test_git_timeout_no_warning(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _commit_web(repo, "v1")
    _commit_web(repo, "v2")

    def _timeout(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=2)

    monkeypatch.setattr(web_ui_freshness.subprocess, "run", _timeout)
    assert stale_web_ui_warning(_dist(tmp_path, old), repo) is None


def test_git_missing_no_warning(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _commit_web(repo, "v1")
    _commit_web(repo, "v2")

    def _missing(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(web_ui_freshness.subprocess, "run", _missing)
    assert stale_web_ui_warning(_dist(tmp_path, old), repo) is None


def test_unbuilt_bundle_left_to_not_built_warning(repo: Path, tmp_path: Path) -> None:
    _commit_web(repo, "v1")
    empty = tmp_path / "empty"
    empty.mkdir()
    assert stale_web_ui_warning(empty, repo) is None


@pytest.mark.parametrize("stale", [True, False], ids=["stale", "fresh"])
def test_the_served_page_says_when_the_web_app_needs_a_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stale: bool
) -> None:
    """A notice in the terminal alone is easy to miss, and the old bundle can't know it is old."""
    from starlette.testclient import TestClient

    from zof_neutral.server import app as app_module

    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text('<html><head></head><body class="x"><p>app</p></body></html>')
    monkeypatch.setattr(
        app_module, "stale_web_ui_warning", lambda *_: "out of date" if stale else None
    )

    page = TestClient(app_module._SPAStaticFiles(directory=dist, html=True)).get("/c/any").text

    assert ("Neutral was updated" in page) is stale
    assert ("pnpm --filter web run build" in page) is stale
    assert "<p>app</p>" in page


def test_stale_stamp_warns_in_new_layout(repo: Path, tmp_path: Path) -> None:
    (repo / "web").rmdir()
    web = repo / "apps" / "web"
    web.mkdir(parents=True)
    (web / "app.ts").write_text("v1")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "v1")
    old = _git(repo, "rev-parse", "HEAD")
    (web / "app.ts").write_text("v2")
    _git(repo, "commit", "-q", "-am", "v2")
    msg = stale_web_ui_warning(_dist(tmp_path, old), repo)
    assert msg is not None and "web UI is out of date" in msg
