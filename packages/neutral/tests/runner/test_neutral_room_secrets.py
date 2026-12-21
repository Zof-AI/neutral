"""Secret-looking files stay out of every carry and Land, matched as git's pathspecs match."""

import asyncio
import subprocess
from pathlib import Path

import pytest

from zof_neutral.runner.neutral_room_carry import carry_edits
from zof_neutral.runner.neutral_room_git import combine_local, land, room_folder, snapshot
from zof_neutral.runner.neutral_room_secrets import SECRETS, looks_secret

PATHS = [
    ".env",
    ".env.local",
    "app/.ENV",
    "secrets/prod.key",
    "certs/site.pem",
    ".ssh/id_ed25519",
    "deploy/.aws/credentials",
    "infra/prod.tfvars",
    "gcp/service-account-ci.json",
    "app/pricing.py",
    "NOTES.md",
    "env.py",
    "keys/README.md",
    "app/environment.ts",
]
DUMMY = "DEMO_TOKEN=dummy-not-a-secret\n"
KEY = "dummy key material\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _write(root: Path, path: str, text: str) -> None:
    (root / path).parent.mkdir(parents=True, exist_ok=True)
    (root / path).write_text(text)


def test_looks_secret_agrees_with_the_git_pathspecs(tmp_path):
    _git(tmp_path, "init", "-q")
    for path in PATHS:
        _write(tmp_path, path, "x\n")
    listed = _git(tmp_path, "ls-files", "--others", "--", *SECRETS).splitlines()

    assert sorted(path for path in PATHS if looks_secret(path)) == sorted(listed)
    assert {"secrets/prod.key", ".env", "app/.ENV"} <= set(listed)
    assert "app/pricing.py" not in listed


@pytest.fixture
def room(tmp_path):
    """A room folder with a commit and no remote, and the room agent's own copy of it."""
    plain = tmp_path / "plain"
    plain.mkdir()
    folder = Path(asyncio.run(room_folder(plain, "r1"))["folder"])
    _git(folder, "config", "user.email", "dev@example.com")
    _git(folder, "config", "user.name", "Dev")
    _write(folder, "app/pricing.py", "PRICE = 1\n")
    _git(folder, "add", ".")
    _git(folder, "commit", "-q", "-m", "start")
    lane = tmp_path / "claude"
    _git(folder, "worktree", "add", "-q", "-b", "neutral/r1/claude", str(lane))
    return plain, folder, lane.resolve()


def _landed_paths(folder: Path) -> list[str]:
    return _git(folder, "log", "--format=", "--name-only", "main").splitlines()


def test_carry_then_land_never_commits_the_room_folders_secret_files(room):
    """The live-check path: the session's .env and key file sat in the room folder."""
    plain, folder, lane = room
    _write(folder, ".env", DUMMY)
    _write(folder, "secrets/prod.key", KEY)
    _write(folder, "NOTES.md", "notes\n")
    _write(folder, "app/pricing.py", "PRICE = 2\n")

    carried = asyncio.run(carry_edits(lane, folder, "refs/neutral/carried/r1"))

    assert carried["carried"] is True and carried["cleared"] is True
    assert carried["withheld"] == [".env", "secrets/prod.key"]
    # The secrets stay where the person left them, untouched; only the work moved.
    assert (folder / ".env").read_text() == DUMMY
    assert (folder / "secrets/prod.key").read_text() == KEY
    assert not (lane / ".env").exists() and not (lane / "secrets").exists()
    assert (lane / "NOTES.md").read_text() == "notes\n"
    assert _git(folder, "show", "refs/neutral/carried/r1:NOTES.md") == "notes"
    with pytest.raises(subprocess.CalledProcessError):
        _git(folder, "cat-file", "-e", "refs/neutral/carried/r1:.env")

    head = _git(folder, "rev-parse", "HEAD")
    commit = asyncio.run(snapshot(lane, "refs/neutral/r1/claude"))["commit"]
    found = asyncio.run(combine_local(plain, folder, {"claude": commit}))
    assert found["commit"] is not None
    landed = asyncio.run(land(plain, folder, found["commit"], head, message="Land work"))

    assert sorted(_landed_paths(folder)) == ["NOTES.md", "app/pricing.py", "app/pricing.py"]
    assert _git(folder, "rev-parse", "HEAD") == landed["landed"]
    assert (folder / ".env").read_text() == DUMMY


def test_land_leaves_out_secret_files_an_agent_wrote(room):
    plain, folder, lane = room
    head = _git(folder, "rev-parse", "HEAD")
    _write(lane, ".env", DUMMY)
    _write(lane, "secrets/prod.key", KEY)
    # Snapshots leave secrets out, so only an agent's own commit can carry them here.
    _git(lane, "add", "-f", ".env", "secrets/prod.key")
    _git(lane, "commit", "-q", "-m", "agent's own commit")
    _write(lane, "app/pricing.py", "PRICE = 3\n")
    commit = asyncio.run(snapshot(lane, "refs/neutral/r1/claude"))["commit"]

    found = asyncio.run(combine_local(plain, folder, {"claude": commit}))

    assert found["withheld"] == [".env", "secrets/prod.key"]
    assert found["total"] == {"files": 1, "added": 1, "removed": 1}
    assert _git(folder, "ls-tree", "-r", "--name-only", found["commit"]) == "app/pricing.py"
    asyncio.run(land(plain, folder, found["commit"], head))
    assert not (folder / ".env").exists()
    assert ".env" not in _landed_paths(folder)


def test_combine_with_only_secret_files_has_nothing_to_land(room):
    plain, folder, lane = room
    _write(lane, ".env", DUMMY)
    _git(lane, "add", "-f", ".env")
    _git(lane, "commit", "-q", "-m", "agent's own commit")
    commit = asyncio.run(snapshot(lane, "refs/neutral/r1/claude"))["commit"]

    found = asyncio.run(combine_local(plain, folder, {"claude": commit}))

    assert (found["agents"], found["commit"], found["withheld"]) == ({}, None, [".env"])


def test_a_snapshot_of_only_secret_files_changes_nothing(room):
    _, _, lane = room
    _write(lane, ".env", DUMMY)

    snap = asyncio.run(snapshot(lane, "refs/neutral/r1/claude"))

    assert snap["commit"] == snap["head"]


@pytest.mark.parametrize("message", [None, "Land work"])
def test_land_itself_drops_secret_files_from_any_commit(room, message):
    """The last guard: an agent's own commit, or one Zof checked, still lands without them."""
    plain, folder, lane = room
    head = _git(folder, "rev-parse", "HEAD")
    _write(lane, ".env", DUMMY)
    _write(lane, "app/pricing.py", "PRICE = 4\n")
    _git(lane, "add", ".")
    _git(lane, "commit", "-q", "-m", "agent's own commit")
    commit = _git(lane, "rev-parse", "HEAD")

    landed = asyncio.run(land(plain, folder, commit, head, message=message))

    assert landed["withheld"] == [".env"]
    assert landed["landed"] != commit
    # One commit on the old head, so not even history holds the file.
    assert _git(folder, "rev-parse", "HEAD^") == head
    assert _landed_paths(folder) == ["app/pricing.py", "app/pricing.py"]
    assert (folder / "app/pricing.py").read_text() == "PRICE = 4\n"
    assert not (folder / ".env").exists()


def test_secret_files_in_the_room_folder_do_not_block_land(room):
    plain, folder, lane = room
    head = _git(folder, "rev-parse", "HEAD")
    _write(folder, ".env", DUMMY)
    _write(lane, "app/pricing.py", "PRICE = 5\n")
    commit = asyncio.run(snapshot(lane, "refs/neutral/r1/claude"))["commit"]

    found = asyncio.run(combine_local(plain, folder, {"claude": commit}))
    asyncio.run(land(plain, folder, found["commit"], head, message="Land work"))

    assert (folder / "app/pricing.py").read_text() == "PRICE = 5\n"
    assert (folder / ".env").read_text() == DUMMY
