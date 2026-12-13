"""Restoring chosen files in an agent's worktree to its last commit."""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    register_neutral_room_routes,
    restore,
)
from zof_neutral.server.feature_flags import Feature, FeatureFlags

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))

_BINARY = bytes(range(256)) * 4


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def work(tmp_path):
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "payments").mkdir()
    (work / "payments" / "retry.py").write_text("def charge(order):\n    return bank(order)\n")
    (work / "checkout.py").write_text("def receipt(order):\n    return order\n")
    (work / "logo.png").write_bytes(_BINARY)
    (work / "run.sh").write_text("echo hi\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "start")
    return work


def _status(work: Path) -> str:
    return _git(work, "status", "--porcelain", "--untracked-files=all")


def test_restore_tracked_file(work):
    (work / "payments" / "retry.py").write_text("broken\n")
    (work / "checkout.py").write_text("kept\n")
    _git(work, "add", "payments/retry.py")
    (work / "payments" / "retry.py").write_text("broken again\n")

    result = asyncio.run(restore(work, ["payments/retry.py"]))

    assert result == {"restored": ["payments/retry.py"], "missing": []}
    assert (work / "payments" / "retry.py").read_text() == (
        "def charge(order):\n    return bank(order)\n"
    )
    # Only the named path changes; the other edit stays.
    assert (work / "checkout.py").read_text() == "kept\n"
    assert _status(work) == "M checkout.py"


def test_restore_brings_back_a_deleted_file(work):
    (work / "checkout.py").unlink()

    assert asyncio.run(restore(work, ["checkout.py"]))["restored"] == ["checkout.py"]
    assert (work / "checkout.py").read_text() == "def receipt(order):\n    return order\n"
    assert _status(work) == ""


def test_restore_removes_untracked(work):
    (work / "payments" / "keys.py").write_text("KEY = 1\n")
    (work / "notes.txt").write_text("keep me\n")
    (work / "staged.py").write_text("x\n")
    _git(work, "add", "staged.py")

    result = asyncio.run(restore(work, ["payments/keys.py", "staged.py"]))

    assert result == {"restored": ["payments/keys.py", "staged.py"], "missing": []}
    assert not (work / "payments" / "keys.py").exists()
    assert not (work / "staged.py").exists()
    assert (work / "notes.txt").read_text() == "keep me\n"
    assert _status(work) == "?? notes.txt"


def test_restore_lists_a_path_that_is_neither_tracked_nor_present(work):
    (work / "checkout.py").write_text("changed\n")

    (work / "payments" / "retry.py").write_text("changed too\n")

    # Names are literal: a wildcard never widens the request.
    result = asyncio.run(restore(work, ["gone.py", "checkout.py", "*.py", ":(glob)**"]))

    assert result == {"restored": ["checkout.py"], "missing": ["gone.py", "*.py", ":(glob)**"]}
    assert _status(work) == "M payments/retry.py"


def test_restore_undoes_a_rename(work):
    _git(work, "mv", "checkout.py", "receipts.py")
    (work / "payments" / "retry.py").rename(work / "payments" / "charge.py")

    result = asyncio.run(
        restore(work, ["checkout.py", "receipts.py", "payments/retry.py", "payments/charge.py"])
    )

    assert result["missing"] == []
    assert (work / "checkout.py").exists() and (work / "payments" / "retry.py").exists()
    assert not (work / "receipts.py").exists()
    assert not (work / "payments" / "charge.py").exists()
    assert _status(work) == ""


def test_restore_binary_and_mode(work):
    (work / "logo.png").write_bytes(b"\x00\xff" * 10)
    os.chmod(work / "run.sh", 0o755)
    assert _status(work) == "M logo.png\n M run.sh"

    asyncio.run(restore(work, ["logo.png", "run.sh"]))

    assert (work / "logo.png").read_bytes() == _BINARY
    assert not os.access(work / "run.sh", os.X_OK)
    assert _status(work) == ""


def test_restore_removes_a_link_but_not_what_it_points_to(work, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n")
    (work / "link.txt").symlink_to(outside)

    assert asyncio.run(restore(work, ["link.txt"]))["restored"] == ["link.txt"]
    assert not (work / "link.txt").is_symlink()
    assert outside.read_text() == "secret\n"


def test_restore_never_follows_a_linked_folder_out_of_the_worktree(work, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data.txt").write_text("secret\n")
    (work / "linked").symlink_to(outside, target_is_directory=True)

    with pytest.raises(RoomGitError):
        asyncio.run(restore(work, ["linked/data.txt"]))
    assert (outside / "data.txt").read_text() == "secret\n"


@pytest.mark.parametrize(
    "path",
    [
        "../outside.txt",
        "payments/../../outside.txt",
        "/etc/passwd",
        "-rf",
        "./checkout.py",
        "payments//retry.py",
        "payments/",
        "",
        "payments\\retry.py",
        "a\x00b",
        ".git",
        ".git/config",
        "payments/.GIT/hooks",
        "x" * 5000,
        "x" * 300,
        "payments/\ud800.py",
    ],
)
def test_restore_rejects_escape(work, path):
    (work / "checkout.py").write_text("changed\n")

    with pytest.raises(RoomGitError):
        asyncio.run(restore(work, ["checkout.py", path]))
    # A bad path refuses the whole request before anything changes.
    assert (work / "checkout.py").read_text() == "changed\n"


@pytest.mark.parametrize("loop", [["l"], ["p", "q"]])
def test_restore_refuses_link_loop(work, loop):
    for name, points_to in zip(loop, [*loop[1:], loop[0]], strict=True):
        os.symlink(points_to, work / name)
    (work / "checkout.py").write_text("changed\n")

    with pytest.raises(RoomGitError):
        asyncio.run(restore(work, ["checkout.py", f"{loop[0]}/x.txt"]))
    assert (work / "checkout.py").read_text() == "changed\n"


def test_restore_refuses_a_folder(work):
    (work / "payments" / "retry.py").write_text("changed\n")
    (work / "drafts").mkdir()
    (work / "drafts" / "a.txt").write_text("a\n")

    for folder in ("payments", "drafts"):
        with pytest.raises(RoomGitError):
            asyncio.run(restore(work, [folder]))
    assert (work / "payments" / "retry.py").read_text() == "changed\n"
    assert (work / "drafts" / "a.txt").exists()


def test_restore_refuses_bad_path_lists(work):
    for paths in ([], [f"f{i}.py" for i in range(201)], "checkout.py"):
        with pytest.raises(RoomGitError):
            asyncio.run(restore(work, paths))
    with pytest.raises(RoomGitError):
        asyncio.run(restore(work, [1]))


def test_restore_accepts_two_hundred_paths_and_repeats(work):
    (work / "checkout.py").write_text("changed\n")
    paths = ["checkout.py", "checkout.py"] + [f"none{i}.py" for i in range(198)]

    result = asyncio.run(restore(work, paths))

    assert result["restored"] == ["checkout.py"] and len(result["missing"]) == 198


def test_the_runner_serves_restore_for_its_session(work):
    app = FastAPI()

    async def workspace_for(session_id):
        return str(work) if session_id == "s1" else None

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    client = TestClient(app)
    (work / "checkout.py").write_text("changed\n")

    done = client.post("/v1/sessions/s1/neutral/restore", json={"paths": ["checkout.py", "x.py"]})
    assert done.status_code == 200
    assert done.json() == {"restored": ["checkout.py"], "missing": ["x.py"]}
    assert _status(work) == ""

    for payload in ({"paths": "checkout.py"}, {"paths": ["../x"]}, {}):
        refused = client.post("/v1/sessions/s1/neutral/restore", json=payload)
        assert refused.status_code == 409 and refused.json()["error"] == "room_git"
    unknown = client.post("/v1/sessions/s2/neutral/restore", json={"paths": ["checkout.py"]})
    assert unknown.status_code == 409


def test_restore_never_removes_a_tracked_file_named_in_another_case(work):
    if not (work / "CHECKOUT.PY").exists():
        pytest.skip("needs a case-insensitive file system")
    (work / "checkout.py").write_text("changed\n")

    for path in ("CHECKOUT.PY", "Payments/retry.py"):
        with pytest.raises(RoomGitError):
            asyncio.run(restore(work, [path]))
    assert (work / "checkout.py").read_text() == "changed\n"
    assert (work / "payments" / "retry.py").exists()
