"""What a pushed pack adds, read on the server: a tampered box can't push a secret-looking file."""

from __future__ import annotations

import asyncio
import base64
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Final

from zof_neutral.runner.neutral_room_secrets import looks_secret

_SHA: Final = re.compile(r"[0-9a-f]{40}\Z")
# The whole check, every git step together; a push that takes longer is refused.
DEADLINE_S: Final = 60.0
# A Land push is one combined commit over the agents' work; far more is not a Land.
MAX_COMMITS: Final = 1000


class PushUnreadable(Exception):
    """The pack, or the commits it builds on, couldn't be read; the push is refused."""


def pack_of(body: bytes) -> bytes:
    """The pack after a receive-pack request's command list; empty when nothing new is sent."""
    at = 0
    while True:
        if at + 4 > len(body):
            raise PushUnreadable("no flush after the commands")
        try:
            size = int(body[at : at + 4], 16)
        except ValueError:
            raise PushUnreadable("bad pkt-line") from None
        if size == 0:
            pack = body[at + 4 :]
            if pack and not pack.startswith(b"PACK"):
                raise PushUnreadable("not a pack")
            return pack
        if size < 4:
            raise PushUnreadable("bad pkt-line")
        at += size


# How this server reaches the upstream: its CA bundle (a GitHub Enterprise or TLS proxy CA)
# and its outbound proxy. Not config, so a box can't set them.
_TRANSPORT_ENV: Final = (
    "GIT_SSL_CAINFO",
    "GIT_SSL_CAPATH",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


def _env(scratch: str, remote: str, token: str | None) -> dict[str, str]:
    # No user or system config, prompts or helpers: only what is set here applies.
    env = {name: value for name in _TRANSPORT_ENV if (value := os.environ.get(name))}
    env |= {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": scratch,
        "GIT_DIR": scratch,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "credential.helper",
        "GIT_CONFIG_VALUE_0": "",
    }
    if token and remote.startswith("https://"):
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        env |= {
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_1": "http.extraHeader",
            "GIT_CONFIG_VALUE_1": f"Authorization: Basic {basic}",
        }
    return env


def _git(env: dict[str, str], deadline: float, *args: str, stdin: bytes | None = None) -> bytes:
    left = deadline - time.monotonic()
    if left <= 0:
        raise PushUnreadable("the check ran out of time")
    try:
        done = subprocess.run(
            ["git", *args],
            input=stdin,
            env=env,
            cwd=env["HOME"],
            capture_output=True,
            timeout=left,
            check=False,
        )
    except FileNotFoundError:
        raise PushUnreadable("git is not installed on this server") from None
    except (OSError, subprocess.TimeoutExpired):
        raise PushUnreadable(f"git {args[0]} failed") from None
    if done.returncode != 0:
        # stderr may quote a URL; only the step is named.
        raise PushUnreadable(f"git {args[0]} failed")
    return done.stdout


def _secret_paths_sync(
    pack: bytes, remote: str, token: str | None, deadline: float, max_commits: int
) -> list[str]:
    with tempfile.TemporaryDirectory(prefix="neutral-push-") as scratch:
        env = _env(scratch, remote, token)
        _git(
            {k: v for k, v in env.items() if k != "GIT_DIR"},
            deadline,
            "init",
            "-q",
            "--bare",
            scratch,
        )
        for key, value in (
            ("core.repositoryformatversion", "1"),
            ("extensions.partialClone", "origin"),
            ("remote.origin.url", remote),
            ("remote.origin.promisor", "true"),
            ("remote.origin.partialclonefilter", "blob:none"),
        ):
            _git(env, deadline, "config", key, value)
        # Thin packs name bases the remote holds; a partial clone fetches only those.
        indexed = _git(
            env, deadline, "index-pack", "--stdin", "--fix-thin", "--fsck-objects", stdin=pack
        ).decode()
        # Fetched bases land in packs of their own; only the pushed pack's objects are new.
        name = indexed.strip().rpartition("\t")[2]
        index = Path(scratch) / "objects" / "pack" / f"pack-{name}.idx"
        if not re.fullmatch(r"[0-9a-f]{40,64}", name) or not index.is_file():
            raise PushUnreadable("no pack index")
        listed = _git(env, deadline, "show-index", stdin=index.read_bytes()).decode()
        objects = [line.split()[1] for line in listed.splitlines() if len(line.split()) >= 2]
        typed = _git(
            env,
            deadline,
            "cat-file",
            "--batch-check=%(objectname) %(objecttype)",
            stdin="".join(f"{sha}\n" for sha in objects).encode(),
        ).decode()
        commits = [line[:40] for line in typed.splitlines() if line.endswith(" commit")]
        if not all(_SHA.fullmatch(sha) for sha in commits):
            raise PushUnreadable("bad object id")
        if len(commits) > max_commits:
            raise PushUnreadable("too many commits")
        in_pack = set(commits)
        parents: set[str] = set()
        for commit in commits:
            text = _git(env, deadline, "cat-file", "commit", commit).decode("utf-8", "replace")
            for line in text.split("\n\n", 1)[0].splitlines():
                if line.startswith("parent "):
                    parents.add(line[7:47])
        outside = sorted(parents - in_pack)
        if outside:
            # The trees each new commit is compared with, in one round trip, without blobs.
            _git(env, deadline, "fetch", "-q", "--no-tags", "--depth=1", "origin", *outside)
        found: set[str] = set()
        for commit in commits:
            names = _git(
                env,
                deadline,
                *("diff-tree", "-r", "-m", "--root", "--no-renames", "--no-commit-id"),
                *("--name-only", "-z", commit),
            )
            for name in names.decode("utf-8", "surrogateescape").split("\0"):
                if name and looks_secret(name):
                    found.add(name)
        return sorted(found)


async def secret_paths(
    body: bytes,
    *,
    remote: str,
    token: str | None,
    deadline_s: float = DEADLINE_S,
    max_commits: int = MAX_COMMITS,
) -> list[str]:
    """Secret-looking paths that any commit in the pushed pack adds or changes.

    *remote* is the upstream repo the pack builds on, read with *token* on this server only.

    :raises PushUnreadable: When the pack or its bases can't be read in *deadline_s*, or it
        holds more than *max_commits* commits, so nothing is pushed.
    """
    pack = pack_of(body)
    if not pack:
        return []
    deadline = time.monotonic() + deadline_s
    return await asyncio.to_thread(_secret_paths_sync, pack, remote, token, deadline, max_commits)


__all__ = ["DEADLINE_S", "MAX_COMMITS", "PushUnreadable", "pack_of", "secret_paths"]
