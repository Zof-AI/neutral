"""The server reads a pushed pack itself, so a tampered box can't push a secret-looking file."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from zof_neutral.inner.git_push_inspect import PushUnreadable, pack_of, secret_paths

REF = "refs/heads/neutral/room-1/combined"
ZERO = "0" * 40


def _git(cwd: Path, *args: str, stdin: bytes | None = None) -> str:
    return (
        subprocess.run(["git", *args], cwd=cwd, input=stdin, check=True, capture_output=True)
        .stdout.decode()
        .strip()
    )


def _pkt(text: bytes) -> bytes:
    return f"{len(text) + 4:04x}".encode() + text


@pytest.fixture
def repos(tmp_path):
    """An upstream with main (one tracked secret-looking file) and a clone that pushes to it."""
    upstream = tmp_path / "upstream.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(upstream))
    for key in ("uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"):
        _git(upstream, "config", key, "true")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(upstream), str(work))
    _git(work, "config", "user.email", "dev@example.test")
    _git(work, "config", "user.name", "Dev")
    (work / "app.py").write_text("".join(f"line {n}\n" for n in range(400)))
    (work / "deploy.tfvars").write_text("region = 1\n")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "start")
    _git(work, "push", "-q", "origin", "main")
    return upstream, work


def _commit(work: Path, files: dict[str, str], message: str = "change") -> str:
    for name, text in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _git(work, "add", "-f", ".")
    _git(work, "commit", "-qm", message)
    return _git(work, "rev-parse", "HEAD")


def _push_body(work: Path, new: str, *, have: str = "origin/main", old: str = ZERO) -> bytes:
    """What git push sends: one command, a flush, then a thin pack against what the remote has."""
    pack = subprocess.run(
        ["git", "pack-objects", "--stdout", "--thin", "--revs", "-q"],
        cwd=work,
        input=f"{new}\n^{_git(work, 'rev-parse', have)}\n".encode(),
        check=True,
        capture_output=True,
    ).stdout
    return _pkt(f"{old} {new} {REF}\0report-status\n".encode()) + b"0000" + pack


async def _found(upstream: Path, body: bytes) -> list[str]:
    return await secret_paths(body, remote=str(upstream), token=None)


async def test_an_ordinary_change_passes(repos):
    upstream, work = repos
    text = (work / "app.py").read_text().replace("line 7\n", "line seven\n")
    new = _commit(work, {"app.py": text, "docs/notes.md": "notes\n"})
    assert await _found(upstream, _push_body(work, new)) == []


@pytest.mark.parametrize(
    "name", [".env", "config/id_ed25519", "deploy/prod.tfvars", "service-account-prod.json"]
)
async def test_a_new_secret_looking_file_is_found(repos, name):
    upstream, work = repos
    new = _commit(work, {"app.py": "changed\n", name: "not a real secret\n"})
    assert await _found(upstream, _push_body(work, new)) == [name]


async def test_a_secret_added_and_removed_in_history_is_still_found(repos):
    upstream, work = repos
    _commit(work, {".env": "TOKEN=placeholder\n"}, "add")
    (work / ".env").unlink()
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "remove")
    new = _git(work, "rev-parse", "HEAD")
    assert await _found(upstream, _push_body(work, new)) == [".env"]


async def test_a_secret_on_a_merged_side_branch_is_found(repos):
    upstream, work = repos
    base = _git(work, "rev-parse", "HEAD")
    _git(work, "checkout", "-q", "-b", "side")
    _commit(work, {".npmrc": "//registry/:_authToken=placeholder\n"}, "side")
    _git(work, "checkout", "-q", "main")
    _commit(work, {"app.py": "main change\n"}, "main")
    _git(work, "merge", "-q", "--no-edit", "--no-ff", "side")
    new = _git(work, "rev-parse", "HEAD")
    assert base != new
    assert await _found(upstream, _push_body(work, new)) == [".npmrc"]


async def test_an_unchanged_tracked_secret_looking_file_is_not_flagged(repos):
    upstream, work = repos
    new = _commit(work, {"app.py": "only this\n"})
    assert "deploy.tfvars" in _git(work, "ls-tree", "-r", "--name-only", new)
    assert await _found(upstream, _push_body(work, new)) == []


async def test_a_push_of_commits_the_remote_has_sends_no_pack(repos):
    upstream, work = repos
    head = _git(work, "rev-parse", "HEAD")
    body = _pkt(f"{ZERO} {head} {REF}\0report-status\n".encode()) + b"0000"
    assert await _found(upstream, body) == []


async def test_a_pack_built_on_commits_the_remote_lacks_is_refused(repos):
    upstream, work = repos
    _commit(work, {"a.txt": "a\n"}, "local only")
    new = _commit(work, {"b.txt": "b\n"}, "on top")
    # Leaves out the parent the remote has never seen, as a tampered box might.
    body = _push_body(work, new, have="HEAD~1")
    with pytest.raises(PushUnreadable):
        await _found(upstream, body)


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"zzzz",
        _pkt(b"x" * 10),
        _pkt(f"{ZERO} {'a' * 40} {REF}\0x\n".encode()) + b"0000" + b"NOTAPACK",
    ],
)
def test_a_body_without_a_readable_pack_is_refused(body):
    with pytest.raises(PushUnreadable):
        pack_of(body)


async def test_a_truncated_pack_is_refused(repos):
    upstream, work = repos
    new = _commit(work, {"app.py": "changed\n"})
    body = _push_body(work, new)
    with pytest.raises(PushUnreadable):
        await _found(upstream, body[: len(body) - 30])


async def test_a_push_with_too_many_commits_is_refused(repos):
    upstream, work = repos
    for n in range(3):
        _commit(work, {"app.py": f"change {n}\n"}, f"change {n}")
    body = _push_body(work, _git(work, "rev-parse", "HEAD"))
    with pytest.raises(PushUnreadable):
        await secret_paths(body, remote=str(upstream), token=None, max_commits=2)
    assert await secret_paths(body, remote=str(upstream), token=None, max_commits=3) == []


async def test_the_whole_check_has_one_deadline(repos):
    upstream, work = repos
    new = _commit(work, {"app.py": "changed\n"})
    with pytest.raises(PushUnreadable):
        await secret_paths(_push_body(work, new), remote=str(upstream), token=None, deadline_s=0)


async def test_a_malformed_object_in_the_pack_is_refused(repos):
    upstream, work = repos
    blob = _git(work, "hash-object", "-w", "--stdin", stdin=b"x\n")
    entry = b"100644 a.txt\0" + bytes.fromhex(blob)
    # The same name twice: git fsck's duplicateEntries, which only a strict index-pack checks.
    tree = (
        subprocess.run(
            ["git", "hash-object", "-t", "tree", "-w", "--literally", "--stdin"],
            cwd=work,
            input=entry + entry,
            check=True,
            capture_output=True,
        )
        .stdout.decode()
        .strip()
    )
    parent = _git(work, "rev-parse", "HEAD")
    new = _git(work, "commit-tree", tree, "-p", parent, "-m", "bad tree")
    with pytest.raises(PushUnreadable):
        await _found(upstream, _push_body(work, new))


async def test_a_server_without_git_says_so(repos, monkeypatch):
    upstream, work = repos
    body = _push_body(work, _commit(work, {"docs/notes.md": "notes\n"}))
    monkeypatch.setenv("PATH", "/nonexistent")

    with pytest.raises(PushUnreadable, match="git is not installed"):
        await _found(upstream, body)
