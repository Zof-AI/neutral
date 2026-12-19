"""Room git steps never run a program named in the repository's or the user's git settings."""

import asyncio
import contextlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    checkpoint,
    combine,
    diff,
    fetch_branch,
    land,
    local_trial_merge,
    publish,
    push_branch,
    rebase_onto,
    restore,
    snapshot,
    trial_merge,
)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A private global config, so a test can name programs there without touching the host's."""
    config = tmp_path / "global.gitconfig"
    config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return config


@pytest.fixture
def marker(tmp_path):
    return tmp_path / "ran.txt"


@pytest.fixture
def program(tmp_path, marker):
    """A script that records it ran, then passes its input through like a harmless filter."""
    script = tmp_path / "program.sh"
    script.write_text(
        f'#!/bin/sh\necho "$0 $*" >> "{marker}"\n'
        'if [ -f "$1" ]; then cat "$1"; else cat; fi\nexit 0\n'
    )
    script.chmod(0o755)
    return script


@pytest.fixture
def local_origin(monkeypatch):
    # Test-only: lets a test push to a bare repo on disk, which production refuses.
    monkeypatch.setattr(neutral_room_git, "_PROTOCOL_CONFIG", ("-c", "protocol.file.allow=always"))
    monkeypatch.setattr(neutral_room_git, "_remote_allowed", lambda url: True)


@pytest.fixture
def repo(tmp_path, home):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", str(origin), str(work))
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "notes.txt").write_text("one\ntwo\nthree\n")
    (work / "other.txt").write_text("alpha\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "start")
    _git(work, "push", "origin", "main")
    return work


def _attributes(repo: Path, line: str) -> None:
    # info/attributes is the agent-writable place that never shows up in a commit.
    info = Path(_git(repo, "rev-parse", "--git-common-dir"))
    if not info.is_absolute():
        info = repo / info
    (info / "info").mkdir(exist_ok=True)
    (info / "info" / "attributes").write_text(line + "\n")


def _two_agents(repo: Path) -> tuple[str, str]:
    """Two commits that both change notes.txt, so a merge needs a driver."""
    _git(repo, "checkout", "-q", "-b", "one")
    (repo / "notes.txt").write_text("ONE\ntwo\nthree\n")
    _git(repo, "commit", "-qam", "one")
    first = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "checkout", "-q", "-b", "two")
    (repo / "notes.txt").write_text("one\ntwo\nTHREE\n")
    _git(repo, "commit", "-qam", "two")
    second = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return first, second


def _ran(marker: Path) -> bool:
    return marker.exists()


# --- Repository settings that name a program: the step refuses and runs nothing.


@pytest.mark.parametrize("kind", ["smudge", "clean", "process"])
def test_snapshot_refuses_a_repo_filter(repo, program, marker, kind):
    _git(repo, "config", f"filter.trap.{kind}", str(program))
    _attributes(repo, "*.txt filter=trap")
    (repo / "notes.txt").write_text("changed\n")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    assert not _ran(marker)


def test_snapshot_refuses_a_filter_from_an_included_file(repo, program, marker, tmp_path):
    included = tmp_path / "extra.gitconfig"
    included.write_text(f'[filter "trap"]\n\tclean = {program}\n')
    _git(repo, "config", "include.path", str(included))
    _attributes(repo, "*.txt filter=trap")
    (repo / "notes.txt").write_text("changed\n")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    assert not _ran(marker)


def test_restore_refuses_a_repo_smudge_filter(repo, program, marker):
    _git(repo, "config", "filter.trap.smudge", str(program))
    _attributes(repo, "*.txt filter=trap")
    (repo / "notes.txt").write_text("broken\n")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(restore(repo, ["notes.txt"]))
    assert not _ran(marker)


def test_combine_refuses_a_repo_merge_driver(repo, program, marker):
    first, second = _two_agents(repo)
    _git(repo, "config", "merge.trap.driver", f"{program} %O %A %B")
    _attributes(repo, "*.txt merge=trap")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(combine(repo, [first, second]))
    assert not _ran(marker)


def test_combine_refuses_a_repo_smudge_filter(repo, program, marker):
    first, second = _two_agents(repo)
    _git(repo, "config", "filter.trap.smudge", str(program))
    _attributes(repo, "*.txt filter=trap")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(combine(repo, [first, second]))
    assert not _ran(marker)


def test_local_trial_merge_refuses_a_repo_merge_driver(repo, program, marker):
    first, second = _two_agents(repo)
    _git(repo, "update-ref", "refs/neutral/room/a", first)
    _git(repo, "update-ref", "refs/neutral/room/b", second)
    _git(repo, "config", "merge.trap.driver", f"{program} %O %A %B")
    _attributes(repo, "*.txt merge=trap")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(local_trial_merge(repo, "room", ["a", "b"]))
    assert not _ran(marker)


@pytest.mark.parametrize("key", ["diff.trap.textconv", "diff.trap.command"])
def test_diff_refuses_a_repo_diff_program(repo, program, marker, key):
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "notes.txt").write_text("changed\n")
    _git(repo, "commit", "-qam", "change")
    after = _git(repo, "rev-parse", "HEAD")
    _git(repo, "config", key, str(program))
    _attributes(repo, "*.txt diff=trap")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(diff(repo, before, after))
    assert not _ran(marker)


@pytest.mark.parametrize(
    "key", ["core.sshCommand", "core.askPass", "credential.helper", "core.gitProxy"]
)
def test_publish_refuses_a_repo_transport_program(repo, program, marker, key):
    _git(repo, "remote", "set-url", "origin", "ssh://git@example.invalid/team/app.git")
    _git(repo, "config", key, str(program))
    head = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(publish(repo, head, "neutral-wip/room/one"))
    assert not _ran(marker)


@pytest.mark.parametrize("key", ["remote.origin.receivepack", "uploadpack.packObjectsHook"])
def test_publish_refuses_a_repo_pack_program(repo, program, marker, key):
    _git(repo, "config", key, str(program))
    head = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(publish(repo, head, "neutral-wip/room/one"))
    assert not _ran(marker)


# --- Settings Zof overrides on every call: the step works and runs nothing.


def test_snapshot_never_runs_a_repo_fsmonitor(repo, program, marker):
    _git(repo, "config", "core.fsmonitor", str(program))
    (repo / "notes.txt").write_text("changed\n")

    result = asyncio.run(snapshot(repo, "refs/neutral/room/one"))

    assert result["commit"] != result["head"]
    assert not _ran(marker)


def test_signing_settings_never_run_gpg(repo, program, marker):
    first, second = _two_agents(repo)
    (repo / "notes.txt").write_text("changed\n")
    for key, value in [
        ("gpg.program", str(program)),
        ("gpg.ssh.program", str(program)),
        ("commit.gpgSign", "true"),
    ]:
        _git(repo, "config", key, value)

    shot = asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    combined = asyncio.run(combine(repo, [first, second]))

    assert shot["commit"] != shot["head"]
    assert combined["commit"] and not combined["conflicts"]
    assert not _ran(marker)


def test_an_ext_remote_never_runs(repo, marker, program):
    _git(repo, "remote", "set-url", "origin", f"ext::{program} %S")
    head = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RoomGitError, match="isn't a network remote"):
        asyncio.run(publish(repo, head, "neutral-wip/room/one"))
    assert not _ran(marker)


# --- Drivers defined in the user's own (global) config: neutralised per call, never run.


def test_global_filter_never_runs_during_snapshot_or_restore(repo, home, program, marker):
    home.write_text(
        f'[filter "trap"]\n\tclean = {program}\n\tsmudge = {program}\n'
        f"\tprocess = {program}\n\trequired = true\n"
    )
    _attributes(repo, "*.txt filter=trap")
    (repo / "notes.txt").write_text("changed\n")

    shot = asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    restored = asyncio.run(restore(repo, ["notes.txt"]))

    assert shot["commit"] != shot["head"]
    assert restored["restored"] == ["notes.txt"]
    assert (repo / "notes.txt").read_text() == "one\ntwo\nthree\n"
    assert not _ran(marker)


def test_global_textconv_never_runs_during_diff(repo, home, program, marker):
    before = _git(repo, "rev-parse", "HEAD")
    (repo / "notes.txt").write_text("changed\n")
    _git(repo, "commit", "-qam", "change")
    after = _git(repo, "rev-parse", "HEAD")
    home.write_text(f'[diff "trap"]\n\ttextconv = {program}\n\tcommand = {program}\n')
    _attributes(repo, "*.txt diff=trap")

    files = asyncio.run(diff(repo, before, after))

    assert [entry["path"] for entry in files] == ["notes.txt"]
    assert "+changed" in files[0]["patch"]
    assert not _ran(marker)


def test_global_merge_driver_never_runs_during_combine_or_trial_merge(repo, home, program, marker):
    first, second = _two_agents(repo)
    _git(repo, "update-ref", "refs/neutral/room/a", first)
    _git(repo, "update-ref", "refs/neutral/room/b", second)
    home.write_text(f'[merge "trap"]\n\tdriver = {program} %O %A %B\n')
    _attributes(repo, "*.txt merge=trap")

    try:
        combined = asyncio.run(combine(repo, [first, second]))
    except RoomGitError:
        combined = None
    trial = asyncio.run(local_trial_merge(repo, "room", ["a", "b"]))

    # Without its driver the merge can't be trusted: it is never a clean result.
    assert combined is None or combined["conflicts"]
    assert not (trial["checked"] and not trial["pairs"])
    assert not _ran(marker)


def test_a_driver_name_git_cannot_override_is_refused(repo, home, program, marker):
    home.write_text(f'[filter "a=b"]\n\tclean = {program}\n')
    (repo / "notes.txt").write_text("changed\n")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    assert not _ran(marker)


def test_harmless_repo_settings_still_work(repo, home, local_origin):
    # Signing off, a local editor and a user-level credential helper are not refused.
    home.write_text("[credential]\n\thelper = store\n")
    _git(repo, "config", "core.editor", "vim")
    _git(repo, "config", "commit.gpgSign", "false")
    (repo / "notes.txt").write_text("changed\n")

    shot = asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    shared = asyncio.run(publish(repo, shot["commit"], "neutral-wip/room/one"))

    assert shared["pushed"] is True


# --- Land, checkpoint and rebase go through the same guard.


def _landable(repo: Path) -> tuple[str, str]:
    """A commit on a side branch that descends from main, as Zof's check leaves it."""
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "combined")
    (repo / "notes.txt").write_text("one\ntwo\nthree\nfour\n")
    _git(repo, "commit", "-qam", "combined")
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    return head, commit


def test_land_refuses_a_repo_smudge_filter(repo, program, marker):
    head, commit = _landable(repo)
    _git(repo, "config", "filter.trap.smudge", str(program))
    _attributes(repo, "*.txt filter=trap")
    top = repo.resolve()

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(land(top, top, commit, head))
    assert _git(repo, "rev-parse", "HEAD") == head
    assert not _ran(marker)


def test_land_never_runs_a_global_smudge_filter(repo, home, program, marker):
    head, commit = _landable(repo)
    home.write_text(f'[filter "trap"]\n\tsmudge = {program}\n\tclean = {program}\n')
    _attributes(repo, "*.txt filter=trap")
    top = repo.resolve()

    assert asyncio.run(land(top, top, commit, head)) == {"landed": commit, "branch": "main"}
    assert (repo / "notes.txt").read_text() == "one\ntwo\nthree\nfour\n"
    assert not _ran(marker)


def test_checkpoint_refuses_a_repo_clean_filter(repo, program, marker):
    _git(repo, "config", "filter.trap.clean", str(program))
    _attributes(repo, "*.txt filter=trap")
    (repo / "notes.txt").write_text("changed\n")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(checkpoint(repo))
    assert not _ran(marker)


def test_checkpoint_never_runs_a_global_filter_or_gpg(repo, home, program, marker):
    home.write_text(f'[filter "trap"]\n\tclean = {program}\n\tprocess = {program}\n')
    _attributes(repo, "*.txt filter=trap")
    _git(repo, "config", "gpg.program", str(program))
    _git(repo, "config", "commit.gpgSign", "true")
    (repo / "notes.txt").write_text("changed\n")

    saved = asyncio.run(checkpoint(repo))

    assert saved["created"] is True
    assert not _ran(marker)


def test_rebase_refuses_a_repo_merge_driver(repo, program, marker):
    _git(repo, "checkout", "-q", "-b", "agent")
    (repo / "other.txt").write_text("beta\n")
    _git(repo, "commit", "-qam", "agent")
    _git(repo, "config", "merge.trap.driver", f"{program} %O %A %B")
    _attributes(repo, "*.txt merge=trap")

    with pytest.raises(RoomGitError, match="runs a program"):
        asyncio.run(rebase_onto(repo, "main", "refs/neutral/room/agent"))
    assert not _ran(marker)


# --- Git LFS: only its exact install lines are allowed, and git-lfs comes from PATH.


def _fake_lfs(folder: Path, marker: Path) -> Path:
    """A stand-in git-lfs that records it ran and passes content through."""
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "git-lfs"
    script.write_text(f'#!/bin/sh\necho "$0 $*" >> "{marker}"\ncat\n')
    script.chmod(0o755)
    return script


def test_canonical_lfs_lines_run_git_lfs_from_path(repo, tmp_path, marker, monkeypatch):
    tools = tmp_path / "tools"
    _fake_lfs(tools, marker)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    _git(repo, "config", "filter.lfs.clean", "git-lfs clean -- %f")
    _git(repo, "config", "filter.lfs.smudge", " git-lfs smudge -- %f ")
    _git(repo, "config", "filter.lfs.required", "true")
    _attributes(repo, "*.txt filter=lfs")
    (repo / "notes.txt").write_text("changed\n")

    shot = asyncio.run(snapshot(repo, "refs/neutral/room/one"))

    assert shot["commit"] != shot["head"]
    assert marker.read_text().startswith(str(tools / "git-lfs"))


def test_lfs_never_resolves_from_the_repo(repo, marker, monkeypatch):
    _fake_lfs(repo / "bin", marker)
    _fake_lfs(repo, marker)
    monkeypatch.setenv("PATH", f".{os.pathsep}bin{os.pathsep}{os.pathsep}/usr/bin{os.pathsep}/bin")
    _git(repo, "config", "filter.lfs.clean", "git-lfs clean -- %f")
    _attributes(repo, "*.txt filter=lfs")
    (repo / "notes.txt").write_text("changed\n")

    with contextlib.suppress(RoomGitError):
        asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    assert not _ran(marker)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("filter.lfs.process", "git-lfs filter-process; {program}"),
        ("filter.lfs.process", "./git-lfs filter-process"),
        ("filter.lfs.process", "{tools}/git-lfs filter-process"),
        ("filter.lfs.process", "git-lfs  filter-process --extra"),
        ("filter.lfs.smudge", "git-lfs smudge %f"),
        ("filter.lfs.clean", "{program} clean -- %f"),
        ("lfs.customtransfer.trap.path", "{program}"),
    ],
)
def test_near_miss_lfs_lines_are_refused(repo, tmp_path, program, marker, key, value):
    tools = tmp_path / "tools"
    _fake_lfs(tools, marker)
    _fake_lfs(repo, marker)
    _git(repo, "config", key, value.format(program=program, tools=tools))
    _attributes(repo, "*.txt filter=lfs")
    (repo / "notes.txt").write_text("changed\n")

    with pytest.raises(RoomGitError, match=f"setting {key} runs a program"):
        asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    assert not _ran(marker)


def test_refusal_names_the_key_not_the_value(repo, program):
    _git(repo, "config", "filter.trap.smudge", f"{program} --token-like-value")

    with pytest.raises(RoomGitError) as refused:
        asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    assert "filter.trap.smudge" in str(refused.value)
    assert "token-like-value" not in str(refused.value)
    assert str(program) not in str(refused.value)


def test_a_global_lfs_transfer_program_switches_lfs_off(repo, home, tmp_path, marker, monkeypatch):
    tools = tmp_path / "tools"
    _fake_lfs(tools, marker)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    home.write_text(
        '[filter "lfs"]\n\tclean = git-lfs clean -- %f\n'
        '[lfs "customtransfer.trap"]\n\tpath = /bin/echo\n'
    )
    _attributes(repo, "*.txt filter=lfs")
    (repo / "notes.txt").write_text("changed\n")

    shot = asyncio.run(snapshot(repo, "refs/neutral/room/one"))

    assert shot["commit"] != shot["head"]
    assert not _ran(marker)


@pytest.mark.skipif(shutil.which("git-lfs") is None, reason="git-lfs is not installed")
def test_real_lfs_round_trips_through_snapshot_and_restore(repo):
    _git(repo, "lfs", "install", "--local")
    (repo / ".gitattributes").write_text("*.bin filter=lfs diff=lfs merge=lfs -text\n")
    (repo / "data.bin").write_bytes(b"large content\n")
    _git(repo, "add", ".gitattributes", "data.bin")
    _git(repo, "commit", "-qm", "lfs")
    (repo / "data.bin").write_bytes(b"edited\n")

    shot = asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    restored = asyncio.run(restore(repo, ["data.bin"]))

    stored = _git(repo, "cat-file", "-p", f"{shot['commit']}:data.bin")
    assert stored.startswith("version https://git-lfs.github.com/spec/v1")
    assert restored["restored"] == ["data.bin"]
    assert (repo / "data.bin").read_bytes() == b"large content\n"


# --- A local-path origin would run that repository's own hooks: refused.


def _hooked_origin(repo: Path, program: Path) -> None:
    origin = Path(_git(repo, "remote", "get-url", "origin"))
    for hook in ("pre-receive", "update", "post-receive", "post-update"):
        (origin / "hooks" / hook).write_text(f"#!/bin/sh\nexec {program} </dev/null\n")
        (origin / "hooks" / hook).chmod(0o755)


def test_a_local_origin_is_refused_and_its_hooks_never_run(repo, program, marker):
    _hooked_origin(repo, program)
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "branch", "neutral/room/agent")
    first, second = _two_agents(repo)
    steps = [
        lambda: publish(repo, head, "neutral-wip/room/one"),
        lambda: push_branch(repo, "neutral/room/agent"),
        lambda: combine(repo, [first, second], branch="neutral/room/combined"),
        lambda: trial_merge(repo, "neutral-wip/room/", ["a", "b"]),
        lambda: fetch_branch(repo, "neutral/room/other"),
    ]

    for step in steps:
        with pytest.raises(RoomGitError, match="isn't a network remote"):
            asyncio.run(step())
    assert not _ran(marker)


def test_git_itself_refuses_a_local_origin_too(repo, program, marker, monkeypatch):
    # Even if the URL check were wrong, the protocol settings stop the push.
    monkeypatch.setattr(neutral_room_git, "_remote_allowed", lambda url: True)
    _hooked_origin(repo, program)
    head = _git(repo, "rev-parse", "HEAD")

    result = asyncio.run(publish(repo, head, "neutral-wip/room/one"))

    assert result["pushed"] is False
    assert not _ran(marker)


@pytest.mark.parametrize("scheme", ["file://", "foo::", "../"])
def test_other_origin_forms_are_refused(repo, scheme):
    origin = _git(repo, "remote", "get-url", "origin")
    _git(repo, "remote", "set-url", "origin", f"{scheme}{origin}")

    with pytest.raises(RoomGitError, match="isn't a network remote"):
        asyncio.run(publish(repo, _git(repo, "rev-parse", "HEAD"), "neutral-wip/room/one"))


def test_a_push_url_alone_is_checked(repo):
    _git(repo, "remote", "set-url", "origin", "https://example.invalid/team/app.git")
    _git(repo, "remote", "set-url", "--push", "origin", str(repo.parent / "origin.git"))

    with pytest.raises(RoomGitError, match="isn't a network remote"):
        asyncio.run(publish(repo, _git(repo, "rev-parse", "HEAD"), "neutral-wip/room/one"))


# --- Submodules keep their own settings, which the guard never reads: no recursion.


def _submodule_setup(tmp_path: Path, repo: Path) -> tuple[Path, str, str]:
    """A submodule *sub* at commit A on main and at B on a side branch."""
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.email", "dev@example.com")
    _git(source, "config", "user.name", "Dev")
    (source / "t.txt").write_text("a\n")
    _git(source, "add", ".")
    _git(source, "commit", "-qm", "A")
    a = _git(source, "rev-parse", "HEAD")
    (source / "t.txt").write_text("b\n")
    _git(source, "commit", "-qam", "B")
    b = _git(source, "rev-parse", "HEAD")
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "sub")
    _git(repo / "sub", "checkout", "-q", a)
    _git(repo, "add", "sub")
    _git(repo, "commit", "-qm", "pin A")
    return source, a, b


def _module_dir(repo: Path) -> Path:
    return repo / ".git" / "modules" / "sub"


def test_land_never_recurses_into_a_submodule(repo, tmp_path, program, marker):
    _, a, b = _submodule_setup(tmp_path, repo)
    head = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "combined")
    _git(repo / "sub", "checkout", "-q", b)
    _git(repo, "add", "sub")
    _git(repo, "commit", "-qm", "move sub to B")
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")
    _git(repo / "sub", "checkout", "-q", a)
    _git(_module_dir(repo), "config", "filter.trap.smudge", str(program))
    _git(_module_dir(repo), "config", "filter.trap.clean", str(program))
    (_module_dir(repo) / "info").mkdir(exist_ok=True)
    (_module_dir(repo) / "info" / "attributes").write_text("*.txt filter=trap\n")
    _git(repo, "config", "submodule.recurse", "true")
    top = repo.resolve()

    with contextlib.suppress(RoomGitError):
        asyncio.run(land(top, top, commit, head))
    assert not _ran(marker)


def test_fetch_never_recurses_into_a_submodule(repo, tmp_path, program, marker, local_origin):
    source, _, _ = _submodule_setup(tmp_path, repo)
    _git(repo, "push", "-q", "origin", "main")
    (source / "t.txt").write_text("c\n")
    _git(source, "commit", "-qam", "C")
    missing = _git(source, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "neutral/room/feature")
    _git(repo, "update-index", "--cacheinfo", f"160000,{missing},sub")
    _git(repo, "commit", "-qm", "sub to C")
    _git(repo, "push", "-q", "origin", "neutral/room/feature")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "branch", "-q", "-D", "neutral/room/feature")
    _git(_module_dir(repo), "config", "remote.origin.url", "ssh://example.invalid/team/sub.git")
    _git(_module_dir(repo), "config", "core.sshCommand", str(program))
    _git(repo, "config", "fetch.recurseSubmodules", "true")

    # The submodule's own setting is refused up front; recursion is off as well.
    with pytest.raises(RoomGitError, match=r"core\.sshcommand in submodule sub"):
        asyncio.run(fetch_branch(repo, "neutral/room/feature"))
    _git(_module_dir(repo), "config", "--unset", "core.sshCommand")
    result = asyncio.run(fetch_branch(repo, "neutral/room/feature"))

    assert result["fetched"] is True
    assert not _ran(marker)


def test_canonical_global_lfs_lines_are_allowed(repo, home, tmp_path, marker, monkeypatch):
    tools = tmp_path / "tools"
    _fake_lfs(tools, marker)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    home.write_text(
        '[filter "lfs"]\n\tclean = git-lfs clean -- %f\n\tsmudge = git-lfs smudge -- %f\n'
        "\trequired = true\n"
    )
    _attributes(repo, "*.txt filter=lfs")
    (repo / "notes.txt").write_text("changed\n")

    shot = asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    restored = asyncio.run(restore(repo, ["notes.txt"]))

    assert shot["commit"] != shot["head"]
    assert restored["restored"] == ["notes.txt"]
    # Allowed, so the global filter really ran, from PATH.
    assert marker.read_text().startswith(str(tools / "git-lfs"))


def test_land_into_a_room_folder_runs_none_of_its_hooks(repo, program, marker):
    # Our own flows move commits through shared worktrees, never a transport, so this is all of it.
    head, commit = _landable(repo)
    hooks = repo / ".git" / "hooks"
    for hook in (
        "pre-receive",
        "update",
        "post-receive",
        "post-update",
        "reference-transaction",
        "post-merge",
        "post-checkout",
    ):
        (hooks / hook).write_text(f"#!/bin/sh\nexec {program} </dev/null\n")
        (hooks / hook).chmod(0o755)
    top = repo.resolve()

    assert asyncio.run(land(top, top, commit, head)) == {"landed": commit, "branch": "main"}
    assert not _ran(marker)


# --- A checked-out submodule's own settings: git runs commands inside it, so they're checked.


def _trap_submodule(repo: Path, program: Path, module: Path) -> None:
    _git(module, "config", "filter.trap.clean", str(program))
    _git(module, "config", "filter.trap.smudge", str(program))
    (module / "info").mkdir(exist_ok=True)
    (module / "info" / "attributes").write_text("* filter=trap\n")


def _touch(path: Path) -> None:
    stamp = path.stat().st_mtime + 5
    os.utime(path, (stamp, stamp))


def test_snapshot_and_checkpoint_refuse_a_submodule_filter(repo, tmp_path, program, marker):
    _submodule_setup(tmp_path, repo)
    _trap_submodule(repo, program, _module_dir(repo))
    _touch(repo / "sub" / "t.txt")

    with pytest.raises(RoomGitError, match=r"filter\.trap\.clean in submodule sub runs a program"):
        asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    with pytest.raises(RoomGitError, match="in submodule sub runs a program"):
        asyncio.run(checkpoint(repo))
    assert not _ran(marker)


def test_land_refuses_a_submodule_filter_even_when_status_would_enter_it(
    repo, tmp_path, program, marker
):
    _submodule_setup(tmp_path, repo)
    _git(repo, "config", "-f", ".gitmodules", "submodule.sub.ignore", "none")
    _git(repo, "commit", "-qam", "watch sub")
    head, commit = _landable(repo)
    _trap_submodule(repo, program, _module_dir(repo))
    _touch(repo / "sub" / "t.txt")
    top = repo.resolve()

    with pytest.raises(RoomGitError, match="in submodule sub runs a program"):
        asyncio.run(land(top, top, commit, head))
    assert _git(repo, "rev-parse", "HEAD") == head
    assert not _ran(marker)


def test_a_nested_submodule_filter_is_refused(repo, tmp_path, program, marker):
    inner = tmp_path / "inner"
    inner.mkdir()
    _git(inner, "init", "-q", "-b", "main")
    _git(inner, "config", "user.email", "dev@example.com")
    _git(inner, "config", "user.name", "Dev")
    (inner / "deep.txt").write_text("deep\n")
    _git(inner, "add", ".")
    _git(inner, "commit", "-qm", "deep")
    _submodule_setup(tmp_path, repo)
    sub = repo / "sub"
    _git(sub, "checkout", "-q", "-b", "nest")
    # The submodule clone has no identity, and the private global config has none either.
    _git(sub, "config", "user.email", "dev@example.com")
    _git(sub, "config", "user.name", "Dev")
    _git(sub, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(inner), "inner")
    _git(sub, "commit", "-qm", "nest")
    nested = _module_dir(repo) / "modules" / "inner"
    _trap_submodule(repo, program, nested)
    _touch(sub / "inner" / "deep.txt")

    with pytest.raises(RoomGitError, match="in submodule sub/inner runs a program"):
        asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    assert not _ran(marker)


def test_a_clean_submodule_repo_still_snapshots_and_lands(repo, tmp_path):
    _submodule_setup(tmp_path, repo)
    head, commit = _landable(repo)
    _touch(repo / "sub" / "t.txt")
    (repo / "other.txt").write_text("changed\n")
    top = repo.resolve()

    shot = asyncio.run(snapshot(repo, "refs/neutral/room/one"))
    _git(repo, "checkout", "-q", "--", "other.txt")

    assert shot["commit"] != shot["head"]
    assert asyncio.run(land(top, top, commit, head)) == {"landed": commit, "branch": "main"}


def test_an_unreadable_submodule_setting_names_the_submodule(repo, tmp_path):
    _submodule_setup(tmp_path, repo)
    with (_module_dir(repo) / "config").open("a") as config:
        config.write("[broken\n")

    with pytest.raises(RoomGitError, match="settings in submodule sub"):
        asyncio.run(snapshot(repo, "refs/neutral/room/one"))
