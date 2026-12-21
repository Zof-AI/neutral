"""Land: fast-forward a room folder to a given commit, refusing anything unsafe."""

import asyncio
import subprocess
from pathlib import Path

import pytest

from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import RoomGitError, land, room_folder
from zof_neutral.server.feature_flags import Feature, FeatureFlags

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(folder: Path, path: str, text: str) -> str:
    (folder / path).write_text(text)
    _git(folder, "add", path)
    _git(folder, "commit", "-m", f"change {path}")
    return _git(folder, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    _commit(work, "checkout.py", "def receipt(order):\n    return order\n")
    return work.resolve()


def _checked(folder: Path) -> tuple[str, str]:
    """A combined commit on a side branch that descends from the folder's HEAD."""
    head = _git(folder, "rev-parse", "HEAD")
    _git(folder, "checkout", "-q", "-b", "combined")
    commit = _commit(folder, "payments.py", "def charge(order):\n    return order\n")
    _git(folder, "checkout", "-q", "main")
    return head, commit


def test_land_fast_forwards_room_folder(repo):
    head, commit = _checked(repo)

    assert asyncio.run(land(repo, repo, commit, head)) == {"landed": commit, "branch": "main"}

    assert _git(repo, "rev-parse", "HEAD") == commit
    assert _git(repo, "branch", "--show-current") == "main"
    assert (repo / "payments.py").read_text() == "def charge(order):\n    return order\n"
    assert _git(repo, "status", "--porcelain") == ""


def test_land_fast_forwards_a_created_room_folder(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    folder = Path(asyncio.run(room_folder(plain, "r1"))["folder"])
    _git(folder, "config", "user.email", "dev@example.com")
    _git(folder, "config", "user.name", "Dev")
    head, commit = _checked(folder)

    assert asyncio.run(land(plain, folder, commit, head)) == {"landed": commit, "branch": "main"}
    assert _git(folder, "rev-parse", "HEAD") == commit


def test_land_accepts_the_toplevel_of_a_subfolder_workspace(repo):
    head, commit = _checked(repo)
    (repo / "payments").mkdir()

    assert asyncio.run(land(repo / "payments", repo, commit, head))["landed"] == commit


@pytest.mark.parametrize("change", ["modified", "staged", "untracked", "untracked_in_new_dir"])
def test_land_refuses_dirty_folder(repo, change):
    head, commit = _checked(repo)
    if change == "modified":
        (repo / "checkout.py").write_text("changed\n")
    elif change == "staged":
        (repo / "notes.py").write_text("x\n")
        _git(repo, "add", "notes.py")
    elif change == "untracked":
        (repo / "notes.py").write_text("x\n")
    else:
        (repo / "drafts").mkdir()
        (repo / "drafts" / "notes.py").write_text("x\n")

    with pytest.raises(RoomGitError, match="uncommitted changes no agent in the room made"):
        asyncio.run(land(repo, repo, commit, head))
    assert _git(repo, "rev-parse", "HEAD") == head


def test_land_ignores_ignored_files(repo):
    _commit(repo, ".gitignore", "build/\n")
    head, commit = _checked(repo)
    (repo / "build").mkdir()
    (repo / "build" / "out.txt").write_text("x\n")

    assert asyncio.run(land(repo, repo, commit, head))["landed"] == commit


@pytest.mark.parametrize(
    "junk", ["__pycache__/checkout.cpython-313.pyc", "app/__pycache__/x.pyc", ".mypy_cache/x"]
)
def test_land_ignores_untracked_cache_files_without_a_gitignore(repo, junk):
    head, commit = _checked(repo)
    (repo / junk).parent.mkdir(parents=True, exist_ok=True)
    (repo / junk).write_bytes(b"cache")

    assert asyncio.run(land(repo, repo, commit, head))["landed"] == commit


def test_a_blocked_land_names_the_changes_and_how_to_set_them_aside(repo):
    head, commit = _checked(repo)
    for name in ("a.py", "b.py", "c.py", "d.py"):
        (repo / name).write_text("mine\n")

    with pytest.raises(RoomGitError) as raised:
        asyncio.run(land(repo, repo, commit, head))
    said = str(raised.value)
    assert "(a.py, b.py, c.py and 1 more)" in said and "git stash -u" in said


def test_land_still_refuses_an_untracked_file_beside_a_cache(repo):
    head, commit = _checked(repo)
    (repo / "__pycache__").mkdir()
    (repo / "__pycache__" / "x.pyc").write_bytes(b"cache")
    (repo / "notes.py").write_text("x\n")

    with pytest.raises(RoomGitError, match="uncommitted changes no agent in the room made"):
        asyncio.run(land(repo, repo, commit, head))


def test_land_refuses_moved_head(repo):
    head, commit = _checked(repo)
    moved = _commit(repo, "readme.md", "moved\n")

    with pytest.raises(RoomGitError, match=r"moved since Land started\. Run Land again"):
        asyncio.run(land(repo, repo, commit, head))
    assert _git(repo, "rev-parse", "HEAD") == moved


def test_land_refuses_non_descendant(repo):
    _git(repo, "checkout", "-q", "-b", "combined")
    commit = _commit(repo, "payments.py", "x\n")
    _git(repo, "checkout", "-q", "main")
    head = _commit(repo, "readme.md", "room moved on\n")

    with pytest.raises(
        RoomGitError,
        match=r"doesn't start from main\. Set the room's base branch to main\.",
    ):
        asyncio.run(land(repo, repo, commit, head))
    assert _git(repo, "rev-parse", "HEAD") == head


def test_land_refuses_detached_head(repo):
    head, commit = _checked(repo)
    _git(repo, "checkout", "-q", "--detach", head)

    with pytest.raises(RoomGitError, match="isn't on a branch"):
        asyncio.run(land(repo, repo, commit, head))
    assert _git(repo, "rev-parse", "HEAD") == head


def test_land_refuses_a_commit_the_folder_does_not_have(repo):
    head = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RoomGitError, match="combined work isn't in the room folder"):
        asyncio.run(land(repo, repo, "1" * 40, head))


@pytest.mark.parametrize("bad", ["", "HEAD", "main", "a" * 39, "A" * 40, "-" + "a" * 39])
def test_land_refuses_revisions_that_are_not_full_shas(repo, bad):
    head, commit = _checked(repo)
    with pytest.raises(RoomGitError, match="Invalid revision"):
        asyncio.run(land(repo, repo, bad, head))
    with pytest.raises(RoomGitError, match="Invalid revision"):
        asyncio.run(land(repo, repo, commit, bad))
    assert _git(repo, "rev-parse", "HEAD") == head


def _outside_repo(tmp_path: Path) -> Path:
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-b", "main")
    _git(other, "config", "user.email", "dev@example.com")
    _git(other, "config", "user.name", "Dev")
    _commit(other, "a.py", "a\n")
    return other.resolve()


@pytest.mark.parametrize("where", ["other_repo", "rooms_link", "room_link", "dotdot", "bad_slug"])
def test_land_refuses_folder_outside_workspace(tmp_path, where):
    plain = tmp_path / "plain"
    plain.mkdir()
    other = _outside_repo(tmp_path)
    head, commit = _checked(other)
    if where == "other_repo":
        folder = other
    elif where == "rooms_link":
        (plain / "rooms").symlink_to(tmp_path)
        folder = plain / "rooms" / "other"
    elif where == "room_link":
        (plain / "rooms").mkdir()
        (plain / "rooms" / "r1").symlink_to(other)
        folder = plain / "rooms" / "r1"
    elif where == "dotdot":
        (plain / "rooms").mkdir()
        folder = plain / "rooms" / ".." / ".." / "other"
    else:
        (plain / "rooms").mkdir()
        (plain / "rooms" / "Not_A_Slug").symlink_to(other)
        folder = plain / "rooms" / "Not_A_Slug"

    with pytest.raises(RoomGitError, match="must be the room's folder"):
        asyncio.run(land(plain, folder, commit, head))
    assert _git(other, "rev-parse", "HEAD") == head


def test_land_refuses_a_rooms_subfolder_that_is_not_its_own_repo(repo):
    head, commit = _checked(repo)
    (repo / "rooms" / "r1").mkdir(parents=True)

    with pytest.raises(RoomGitError, match="must be the room's folder"):
        asyncio.run(land(repo, repo / "rooms" / "r1", commit, head))
    assert _git(repo, "rev-parse", "HEAD") == head


def test_land_refuses_a_missing_workspace(tmp_path):
    with pytest.raises(RoomGitError):
        asyncio.run(land(tmp_path / "gone", tmp_path / "gone", "a" * 40, "b" * 40))


def test_land_runs_no_hooks(repo):
    head, commit = _checked(repo)
    marker = repo.parent / "hook-ran"
    hook = repo / ".git" / "hooks" / "post-merge"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)

    asyncio.run(land(repo, repo, commit, head))

    assert not marker.exists()


def test_land_fails_closed_when_the_merge_fails(repo, monkeypatch):
    head, commit = _checked(repo)
    real = neutral_room_git._git_sync

    def failing_merge(args, cwd, **kwargs):
        if "merge" in args:
            return neutral_room_git._Result(1, "", "error")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(neutral_room_git, "_git_sync", failing_merge)

    with pytest.raises(RoomGitError, match="couldn't land"):
        asyncio.run(land(repo, repo, commit, head))
    assert _git(repo, "rev-parse", "HEAD") == head


def test_land_fails_closed_when_status_cannot_be_read(repo, monkeypatch):
    head, commit = _checked(repo)
    real = neutral_room_git._git_sync

    def failing_status(args, cwd, **kwargs):
        if "status" in args:
            return neutral_room_git._Result(128, "", "fatal")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(neutral_room_git, "_git_sync", failing_status)

    with pytest.raises(RoomGitError, match="couldn't read the room folder"):
        asyncio.run(land(repo, repo, commit, head))
    assert _git(repo, "rev-parse", "HEAD") == head


def test_the_runner_serves_land(repo):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    head, commit = _checked(repo)
    app = FastAPI()

    async def workspace_for(session_id):
        return str(repo) if session_id == "s1" else None

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    client = TestClient(app)
    url = "/v1/sessions/s1/neutral/land"
    body = {"folder": str(repo), "commit": commit, "expected_head": head}

    for bad in ({**body, "commit": 1}, {**body, "folder": None}, {"commit": commit}):
        refused = client.post(url, json=bad)
        assert refused.status_code == 409 and refused.json()["error"] == "room_git"
    assert client.post("/v1/sessions/s2/neutral/land", json=body).status_code == 409
    assert _git(repo, "rev-parse", "HEAD") == head

    landed = client.post(url, json=body)
    assert landed.status_code == 200
    assert landed.json() == {"landed": commit, "branch": "main"}

    again = client.post(url, json=body)
    assert again.status_code == 409
    assert "Run Land again" in again.json()["detail"]


def test_land_runs_no_fsmonitor(repo):
    head, commit = _checked(repo)
    marker = repo.parent / "fsmonitor-ran"
    monitor = repo.parent / "monitor.sh"
    monitor.write_text(f"#!/bin/sh\ntouch {marker}\n")
    monitor.chmod(0o755)
    _git(repo, "config", "core.fsmonitor", str(monitor))

    asyncio.run(land(repo, repo, commit, head))

    assert not marker.exists()


@pytest.mark.parametrize("where", ["loop", "rooms/loop", "loop/x", "nul", "surrogate"])
def test_the_runner_refuses_unreadable_folders(repo, where):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    head, commit = _checked(repo)
    (repo / "rooms").mkdir()
    for link in (repo / "loop", repo / "rooms" / "loop"):
        link.symlink_to(link.name)
    folder = {"nul": "a\u0000b", "surrogate": "\ud800"}.get(where, str(repo / where))
    app = FastAPI()

    async def workspace_for(session_id):
        return str(repo)

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    client = TestClient(app, raise_server_exceptions=False)
    raw = "\\ud800" if where == "surrogate" else folder.replace("\u0000", "\\u0000")
    payload = f'{{"folder": "{raw}", "commit": "{commit}", "expected_head": "{head}"}}'

    refused = client.post(
        "/v1/sessions/s1/neutral/land",
        content=payload,
        headers={"content-type": "application/json"},
    )

    assert refused.status_code == 409 and refused.json()["error"] == "room_git"
    assert _git(repo, "rev-parse", "HEAD") == head


def test_the_runner_refuses_a_workspace_link_loop(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    loop = tmp_path / "ws"
    loop.symlink_to("ws")
    app = FastAPI()

    async def workspace_for(session_id):
        return str(loop)

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    client = TestClient(app, raise_server_exceptions=False)
    body = {"folder": str(loop), "commit": "a" * 40, "expected_head": "b" * 40}

    refused = client.post("/v1/sessions/s1/neutral/land", json=body)

    assert refused.status_code == 409 and refused.json()["error"] == "room_git"


@pytest.mark.parametrize("where", ["long_name", "long_path", "locked"])
def test_the_runner_refuses_folders_it_cannot_stat(repo, where):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    head, commit = _checked(repo)
    locked = repo.parent / "locked"
    (locked / "inner").mkdir(parents=True)
    locked.chmod(0o000)
    folder = {
        "long_name": "x" * 300,
        "long_path": "/" + "y" * 300 + "/z",
        "locked": str(locked / "inner"),
    }[where]
    app = FastAPI()

    async def workspace_for(session_id):
        return str(repo)

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    client = TestClient(app, raise_server_exceptions=False)
    body = {"folder": folder, "commit": commit, "expected_head": head}

    try:
        refused = client.post("/v1/sessions/s1/neutral/land", json=body)
    finally:
        locked.chmod(0o755)

    assert refused.status_code == 409 and refused.json()["error"] == "room_git"
    assert _git(repo, "rev-parse", "HEAD") == head


@pytest.mark.parametrize("where", ["long_name", "locked"])
def test_land_refuses_a_workspace_it_cannot_stat(tmp_path, where):
    locked = tmp_path / "locked"
    (locked / "inner").mkdir(parents=True)
    locked.chmod(0o000)
    workspace = tmp_path / ("x" * 300) if where == "long_name" else locked / "inner"

    try:
        with pytest.raises(RoomGitError):
            asyncio.run(land(workspace, workspace, "a" * 40, "b" * 40))
    finally:
        locked.chmod(0o755)


def test_the_runner_refuses_a_deeply_nested_body(repo):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    app = FastAPI()

    async def workspace_for(session_id):
        return str(repo)

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    client = TestClient(app, raise_server_exceptions=False)

    refused = client.post(
        "/v1/sessions/s1/neutral/land",
        content=b"[" * 100_000 + b"]" * 100_000,
        headers={"content-type": "application/json"},
    )

    assert refused.status_code == 409 and refused.json()["error"] == "room_git"


def _two_commits(folder: Path) -> tuple[str, str]:
    """Combined work of several commits, as agents' snapshots and merges leave it."""
    head = _git(folder, "rev-parse", "HEAD")
    _git(folder, "checkout", "-q", "-b", "combined")
    _commit(folder, "payments.py", "def charge(order):\n    return order\n")
    commit = _commit(folder, "refunds.py", "def refund(order):\n    return order\n")
    _git(folder, "checkout", "-q", "main")
    return head, commit


PERSON = {"name": "Sam Rivera", "email": "sam@example.com"}


def test_land_with_a_message_lands_one_commit_by_the_person(repo):
    head, commit = _two_commits(repo)

    answer = asyncio.run(land(repo, repo, commit, head, message="Add refunds", author=PERSON))

    landed = _git(repo, "rev-parse", "HEAD")
    assert answer == {"landed": landed, "combined": commit, "branch": "main"}
    assert _git(repo, "rev-parse", "HEAD~1") == head
    assert _git(repo, "rev-parse", "HEAD^{tree}") == _git(repo, "rev-parse", f"{commit}^{{tree}}")
    assert _git(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>|%B") == (
        "Sam Rivera <sam@example.com>|Sam Rivera <sam@example.com>|Add refunds"
    )
    assert _git(repo, "status", "--porcelain") == ""


def test_land_without_a_person_uses_the_folders_own_git_identity(repo):
    head, commit = _two_commits(repo)

    asyncio.run(land(repo, repo, commit, head, message="Add refunds"))

    assert _git(repo, "log", "-1", "--format=%an <%ae>") == "Dev <dev@example.com>"


def test_land_without_any_identity_says_neutral_landed_it(repo, monkeypatch, tmp_path):
    head, commit = _two_commits(repo)
    _git(repo, "config", "--unset", "user.name")
    _git(repo, "config", "--unset", "user.email")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    asyncio.run(land(repo, repo, commit, head, message="Add refunds"))

    assert _git(repo, "log", "-1", "--format=%an <%ae>") == (
        "Neutral user <neutral-user@neutral.invalid>"
    )


@pytest.mark.parametrize(
    ("message", "author"),
    [
        ("", PERSON),
        ("   \n", PERSON),
        ("x" * 5001, PERSON),
        ("nul\x00byte", PERSON),
        ("ok", {"name": "Sam <x>", "email": "sam@example.com"}),
        ("ok", {"name": "Sam", "email": "not an email"}),
        ("ok", {"name": "", "email": "sam@example.com"}),
        ("ok", {"name": "Sam"}),
        ("ok", "Sam"),
    ],
)
def test_land_refuses_a_bad_message_or_author(repo, message, author):
    head, commit = _two_commits(repo)

    with pytest.raises(RoomGitError, match=r"Invalid Land (message|author)"):
        asyncio.run(land(repo, repo, commit, head, message=message, author=author))
    assert _git(repo, "rev-parse", "HEAD") == head


def test_the_runner_lands_one_commit_when_asked(repo):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    head, commit = _two_commits(repo)
    app = FastAPI()

    async def workspace_for(session_id):
        return str(repo)

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    body = {
        "folder": str(repo),
        "commit": commit,
        "expected_head": head,
        "message": "Add refunds",
        "author": PERSON,
    }
    answer = TestClient(app).post("/v1/sessions/s1/neutral/land", json=body).json()

    assert answer["combined"] == commit and answer["landed"] == _git(repo, "rev-parse", "HEAD")
    assert _git(repo, "rev-list", "--count", f"{head}..HEAD") == "1"


def test_land_keeps_only_the_newest_squash_records(repo, monkeypatch):
    monkeypatch.setattr(neutral_room_git, "_KEEP_LANDED_FROM", 3)
    landed = []
    for index in range(5):
        head = _git(repo, "rev-parse", "HEAD")
        _git(repo, "checkout", "-q", "-b", f"combined-{index}")
        commit = _commit(repo, f"f{index}.py", f"{index}\n")
        _git(repo, "checkout", "-q", "main")
        answer = asyncio.run(land(repo, repo, commit, head, message=f"Land {index}"))
        landed.append(answer["landed"])

    kept = _git(repo, "for-each-ref", "--format=%(refname:lstrip=3)", "refs/neutral/landed-from/")
    assert sorted(kept.split()) == sorted(landed[-3:])
