"""Reading one file as a room snapshot has it."""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    file_at,
    register_neutral_room_routes,
)
from zof_neutral.server.feature_flags import Feature, FeatureFlags

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "payments").mkdir()
    (work / "payments" / "retry.py").write_text("def charge(order):\n    return bank(order)\n")
    (work / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    (work / "latin.txt").write_bytes("caf\xe9\n".encode("latin-1"))
    os.symlink("/etc/hosts", work / "hosts-link")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "start")
    return work


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD")


def test_file_at_reads_text(repo):
    commit = _head(repo)
    (repo / "payments" / "retry.py").write_text("changed after the snapshot\n")

    result = asyncio.run(file_at(repo, commit, "payments/retry.py"))

    assert result == {
        "text": "def charge(order):\n    return bank(order)\n",
        "binary": False,
        "missing": False,
    }


def test_file_at_binary_flagged(repo):
    commit = _head(repo)
    for path in ("logo.png", "latin.txt"):
        assert asyncio.run(file_at(repo, commit, path)) == {
            "text": None,
            "binary": True,
            "missing": False,
        }


def test_file_at_missing(repo):
    commit = _head(repo)
    (repo / "later.py").write_text("x = 1\n")
    for path in ("later.py", "payments/nope.py", "nope/retry.py"):
        assert asyncio.run(file_at(repo, commit, path)) == {
            "text": None,
            "binary": False,
            "missing": True,
        }


def test_file_at_symlink_returns_its_target_not_the_linked_file(repo):
    result = asyncio.run(file_at(repo, _head(repo), "hosts-link"))
    assert result == {"text": "/etc/hosts", "binary": False, "missing": False}


def test_file_at_refuses_a_folder(repo):
    with pytest.raises(RoomGitError, match="folder"):
        asyncio.run(file_at(repo, _head(repo), "payments"))


def test_file_at_refuses_a_submodule(repo):
    head = _head(repo)
    _git(repo, "update-index", "--add", "--cacheinfo", f"160000,{head},vendor")
    _git(repo, "commit", "-m", "submodule")
    with pytest.raises(RoomGitError, match="submodule"):
        asyncio.run(file_at(repo, _head(repo), "vendor"))


def test_file_at_never_reads_a_git_failure_as_missing(repo, monkeypatch):
    commit = _head(repo)
    real = neutral_room_git._git_sync

    def failing(args, cwd, **kwargs):
        if "ls-tree" in args:
            return neutral_room_git._Result(128, "", "fatal: bad object")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(neutral_room_git, "_git_sync", failing)
    with pytest.raises(RoomGitError):
        asyncio.run(file_at(repo, commit, "payments/retry.py"))


def test_file_at_ignores_replace_objects(repo):
    commit = _head(repo)
    original = _git(repo, "rev-parse", f"{commit}:payments/retry.py")
    swapped = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=repo,
        input="swapped\n",
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _git(repo, "replace", original, swapped)

    result = asyncio.run(file_at(repo, commit, "payments/retry.py"))

    assert result["text"] == "def charge(order):\n    return bank(order)\n"


@pytest.mark.parametrize(
    "path",
    [
        "",
        "../work/payments/retry.py",
        "payments/../../etc/passwd",
        "payments/..",
        "./payments/retry.py",
        "payments//retry.py",
        "/etc/passwd",
        "-p",
        "--output=x",
        "payments/retry.py\x00",
        "payments\\..\\retry.py",
        "a" * 5000,
    ],
)
def test_file_at_rejects_escape(repo, path):
    with pytest.raises(RoomGitError):
        asyncio.run(file_at(repo, _head(repo), path))


@pytest.mark.parametrize("commit", ["", "HEAD", "main", "-p", "0" * 39, "A" * 40, "0" * 40])
def test_file_at_rejects_a_commit_that_is_not_a_known_sha(repo, commit):
    with pytest.raises(RoomGitError):
        asyncio.run(file_at(repo, commit, "payments/retry.py"))


def test_file_at_caps_size(repo, monkeypatch):
    monkeypatch.setattr(neutral_room_git, "MAX_FILE_BYTES", 16)
    (repo / "big.txt").write_text("x" * 17)
    (repo / "fits.txt").write_text("x" * 16)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "sizes")
    commit = _head(repo)

    assert asyncio.run(file_at(repo, commit, "fits.txt"))["text"] == "x" * 16
    with pytest.raises(RoomGitError, match="too large"):
        asyncio.run(file_at(repo, commit, "big.txt"))


def test_the_runner_serves_file_at_for_its_session(repo):
    app = FastAPI()

    async def workspace_for(session_id):
        return str(repo) if session_id == "s1" else None

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    client = TestClient(app)
    url = "/v1/sessions/s1/neutral/file_at"
    commit = _head(repo)

    read = client.post(url, json={"commit": commit, "path": "payments/retry.py"})
    assert read.status_code == 200
    assert read.json()["text"].startswith("def charge(order):")
    assert client.post(url, json={"commit": commit, "path": "../x"}).status_code == 409
    assert client.post(url, json={"commit": commit, "path": ["x"]}).status_code == 409
    assert client.post(url, json={"commit": "HEAD", "path": "logo.png"}).status_code == 409
    unknown = client.post(
        "/v1/sessions/s2/neutral/file_at", json={"commit": commit, "path": "logo.png"}
    )
    assert unknown.status_code == 409
