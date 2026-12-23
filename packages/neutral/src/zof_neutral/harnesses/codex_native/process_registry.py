"""Crash-safe process registry for native Codex app-server children."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import signal
import subprocess
import time
import uuid
from collections.abc import Generator, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from zof_neutral.harnesses.codex_native.state import _codex_native_state_root

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock.
    fcntl = None  # type: ignore[assignment]

_logger = logging.getLogger(__name__)
_REGISTRY_FILE = "process-registry.json"
_OWNER_LOCK_DIR = "process-owners"
_PROC_ROOT = Path("/proc")
_MAX_PID = 2**31 - 1
_CLOCK_SECONDS = re.compile(r"\d\d:\d\d:(\d\d)")
_TAG_ARG_PREFIX = "zof_neutral_crash_teardown_tag="


@dataclass(frozen=True)
class CodexNativeProcessEntry:
    """
    One crash-reapable native Codex subprocess registry entry.

    :param pid: Child process id.
    :param pgid: Child process group id.
    :param tmux_session_name: Optional tmux session name owned by the child.
    :param session_tag: Unique tag also embedded in the child command line.
    :param process_start_identity: Kernel-backed process birth identity used
        to distinguish the registered child from a later process reusing its
        PID. ``None`` is accepted for entries written by older versions.
    :param owner_lock_path: Lock file held by the parent while it owns
        the child. If the lock is still held during reconciliation, the
        child is a live sibling and must not be reaped.
    :param members: The other processes of the group, each with its birth
        identity. A wrapper may end before the app-server it started.
    """

    pid: int
    pgid: int
    tmux_session_name: str | None
    session_tag: str
    process_start_identity: str | None = None
    owner_lock_path: str | None = None
    members: tuple[tuple[int, str], ...] = ()


@dataclass
class CodexNativeProcessOwnerLock:
    """
    Kernel-backed liveness handle for a native Codex launcher process.

    :param path: Path to the owner lock file.
    :param fd: Open file descriptor holding an exclusive flock.
    """

    path: Path
    fd: int

    def close(self) -> None:
        """
        Release the owner lock.

        :returns: None.
        """
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(self.fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(self.fd)
        with contextlib.suppress(OSError):
            self.path.unlink()


def codex_native_process_registry_path() -> Path:
    """
    Return the stable on-disk registry file path.

    :returns: Registry path under the existing codex-native state root.
    """
    return _codex_native_state_root() / _REGISTRY_FILE


def acquire_codex_native_process_owner_lock() -> CodexNativeProcessOwnerLock | None:
    """
    Acquire a per-launcher owner lock for crash-safe reconciliation.

    The lock is intentionally held by an open file descriptor for the
    launcher process lifetime. If the launcher crashes, the OS releases
    the flock, making its children eligible for the next reconciliation
    sweep. A healthy concurrent launcher still holds the lock, so its
    child entries are skipped even when their child PID/tag are live.

    :returns: Held owner lock, or ``None`` if it could not be created.
    """
    if fcntl is None:
        return None
    root = _codex_native_state_root() / _OWNER_LOCK_DIR
    fd: int | None = None
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root / f"{uuid.uuid4().hex}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0), 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _logger.warning("codex-native process owner lock create failed", exc_info=True)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        return None
    assert fd is not None
    return CodexNativeProcessOwnerLock(path=path, fd=fd)


def codex_native_session_tag_cmdline_arg(session_tag: str) -> str:
    """
    Return an inert command-line marker carrying the crash-reap tag.

    :param session_tag: Unique per-process tag.
    :returns: Command-line marker value.
    :raises ValueError: If *session_tag* is empty.
    """
    if not session_tag:
        raise ValueError("session_tag must be non-empty")
    return f"{_TAG_ARG_PREFIX}{session_tag}"


def register_codex_native_process(
    *,
    pid: int,
    pgid: int,
    session_tag: str,
    owner_lock_path: Path | str | None,
    tmux_session_name: str | None = None,
    registry_path: Path | None = None,
) -> None:
    """
    Add or replace one native Codex process registry entry.

    :param pid: Child process id.
    :param pgid: Child process group id.
    :param session_tag: Unique tag embedded in the child command line.
    :param owner_lock_path: Lock file held by the launcher process.
    :param tmux_session_name: Optional tmux session name owned by the child.
    :param registry_path: Test override for the registry file path.
    :returns: None.
    """
    if pid <= 0 or pgid <= 0 or not session_tag:
        return
    entry = CodexNativeProcessEntry(
        pid=pid,
        pgid=pgid,
        tmux_session_name=tmux_session_name,
        session_tag=session_tag,
        process_start_identity=_process_start_identity(pid),
        owner_lock_path=str(owner_lock_path) if owner_lock_path is not None else None,
    )
    path = registry_path or codex_native_process_registry_path()
    with _registry_lock(path):
        entries = [
            existing for existing in _read_registry(path) if existing.session_tag != session_tag
        ]
        entries.append(entry)
        _write_registry(path, entries)


def unregister_codex_native_process(
    session_tag: str,
    *,
    registry_path: Path | None = None,
) -> None:
    """
    Remove one native Codex process registry entry, unless some of it still runs.

    :param session_tag: Unique per-process registry tag.
    :param registry_path: Test override for the registry file path.
    :returns: None.
    """
    if not session_tag:
        return
    path = registry_path or codex_native_process_registry_path()
    with _registry_lock(path):
        entries = [
            entry
            for entry in _read_registry(path)
            if entry.session_tag != session_tag or _process_matches_entry(entry) is not False
        ]
        _write_registry(path, entries)


def record_codex_native_process_members(
    session_tag: str,
    *,
    registry_path: Path | None = None,
) -> None:
    """
    Record what a started child has started, such as the server behind a wrapper.

    :param session_tag: Unique per-process registry tag.
    :param registry_path: Test override for the registry file path.
    :returns: None.
    """
    path = registry_path or codex_native_process_registry_path()
    with _registry_lock(path):
        entries = [
            _with_members(entry) if entry.session_tag == session_tag else entry
            for entry in _read_registry(path)
        ]
        _write_registry(path, entries)


def reconcile_codex_native_process_registry(*, registry_path: Path | None = None) -> None:
    """
    Reap crash-leftover native Codex children recorded by prior runs.

    PID reuse is guarded by comparing the process birth identity recorded at
    spawn. Older entries without that identity retain the command-line tag
    fallback.

    :param registry_path: Test override for the registry file path.
    :returns: None.
    """
    path = registry_path or codex_native_process_registry_path()
    with _registry_lock(path):
        survivors: list[CodexNativeProcessEntry] = []
        for entry in _read_registry(path):
            if _owner_lock_held(entry.owner_lock_path):
                survivors.append(entry)
                continue
            matches_entry = _process_matches_entry(entry)
            if matches_entry is None:
                survivors.append(entry)
                continue
            if not matches_entry:
                continue
            # Kept until it is gone: only the record proves that Neutral started it.
            entry = _with_members(entry)
            survivors.append(entry)
            if _terminate_process_group(entry):
                _reap_tmux_session(entry.tmux_session_name)
        _write_registry(path, survivors)


@contextlib.contextmanager
def _registry_lock(path: Path) -> Generator[None, None, None]:
    """
    Serialize the read-modify-write on the shared registry file.

    The registry is a single host-global file mutated by every concurrent
    launcher, so an unlocked read-modify-write can drop an entry written by
    another launcher between its read and its write — leaving an orphan that
    crash reconciliation can never reap. An exclusive flock on a sibling lock
    file makes the whole sequence atomic across processes. Degrades to a no-op
    when locking is unavailable (Windows, or a lock-file failure).

    :param path: Registry file path being mutated.
    :returns: Context manager guarding the mutation.
    """
    if fcntl is None:
        yield
        return
    fd = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        _logger.warning("codex-native process registry lock failed", exc_info=True)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
            fd = None
    try:
        yield
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(fd)


def _read_registry(path: Path) -> list[CodexNativeProcessEntry]:
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError:
        _logger.warning("codex-native process registry read failed", exc_info=True)
        return []
    except UnicodeDecodeError:
        return _set_aside_damaged(path)
    try:
        payload = json.loads(raw)
    except ValueError:
        return _set_aside_damaged(path)
    if not isinstance(payload, list):
        return _set_aside_damaged(path)
    entries: list[CodexNativeProcessEntry] = []
    for item in payload:
        entry = _entry_from_json(item)
        if entry is not None:
            entries.append(entry)
    return entries


def _set_aside_damaged(path: Path) -> list[CodexNativeProcessEntry]:
    """Move an unreadable registry away, so that it is reported once and stops nobody."""
    damaged = path.with_suffix(".damaged.json")
    with contextlib.suppress(OSError):
        os.replace(path, damaged)
    _logger.warning("codex-native process registry is damaged; moved it to %s", damaged)
    return []


def _write_registry(path: Path, entries: list[CodexNativeProcessEntry]) -> None:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        payload = []
        for entry in entries:
            item = asdict(entry)
            if entry.process_start_identity is None:
                item.pop("process_start_identity")
            if not entry.members:
                item.pop("members")
            payload.append(item)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        _logger.warning("codex-native process registry write failed", exc_info=True)


def _entry_from_json(item: object) -> CodexNativeProcessEntry | None:
    if not isinstance(item, dict):
        return None
    pid = item.get("pid")
    pgid = item.get("pgid")
    session_tag = item.get("session_tag")
    process_start_identity = item.get("process_start_identity")
    tmux_session_name = item.get("tmux_session_name")
    owner_lock_path = item.get("owner_lock_path")
    if not isinstance(pid, int) or not 0 < pid <= _MAX_PID:
        return None
    if not isinstance(pgid, int) or not 0 < pgid <= _MAX_PID:
        return None
    if not isinstance(session_tag, str) or not session_tag:
        return None
    if process_start_identity is not None and not isinstance(process_start_identity, str):
        process_start_identity = None
    if tmux_session_name is not None and not isinstance(tmux_session_name, str):
        tmux_session_name = None
    if owner_lock_path is not None and not isinstance(owner_lock_path, str):
        owner_lock_path = None
    raw_members = item.get("members")
    members = tuple(
        (member[0], member[1])
        for member in (raw_members if isinstance(raw_members, list) else [])
        if isinstance(member, list)
        and len(member) == 2
        and isinstance(member[0], int)
        and 0 < member[0] <= _MAX_PID
        and isinstance(member[1], str)
    )
    return CodexNativeProcessEntry(
        pid=pid,
        pgid=pgid,
        tmux_session_name=tmux_session_name,
        session_tag=session_tag,
        process_start_identity=process_start_identity,
        owner_lock_path=owner_lock_path,
        members=members,
    )


def _owner_lock_held(owner_lock_path: str | None) -> bool:
    if not owner_lock_path:
        return False
    if fcntl is None:
        return False
    try:
        fd = os.open(owner_lock_path, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return True
        return False
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            os.close(fd)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _process_matches_entry(entry: CodexNativeProcessEntry) -> bool | None:
    """Whether a recorded process still runs, or ``None`` when that isn't certain."""
    leader = _leader_matches_entry(entry)
    # A group's id is never given to a new process, so a reused one means that the group ended.
    if leader is not False or _pid_alive(entry.pid):
        return leader
    if not _process_group_exists(entry.pgid):
        return False
    return True if _recorded_pid_in_group(entry) is not None else None


def _leader_matches_entry(entry: CodexNativeProcessEntry) -> bool | None:
    if entry.process_start_identity is not None:
        return _started_as(entry.pid, entry.process_start_identity)
    if not _pid_alive(entry.pid):
        return False
    cmdline = _process_cmdline(entry.pid)
    if not cmdline:
        return None
    return codex_native_session_tag_cmdline_arg(entry.session_tag) in cmdline


def _started_as(pid: int, recorded: str) -> bool | None:
    """Whether *pid* is the process with the *recorded* birth identity, if that is certain."""
    current = _process_start_identity(pid)
    if current is None:
        return None if _pid_alive(pid) else False
    if current == recorded:
        return True
    if recorded.startswith("ps:"):
        # Written by an older version, in the language and time zone it ran with.
        local = _ps_start_time(pid, os.environ)
        if local == recorded.removeprefix("ps:"):
            return True
        before, now = (_CLOCK_SECONDS.search(text or "") for text in (recorded, local))
        # No language or time zone changes the seconds.
        return False if before and now and before[1] != now[1] else None
    return False if current.split(":")[0] == recorded.split(":")[0] else None


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _recorded_pid_in_group(entry: CodexNativeProcessEntry) -> int | None:
    """Return a recorded process that certainly still runs in the entry's group."""
    leader = (entry.pid, entry.process_start_identity)
    for pid, identity in (leader, *entry.members):
        if identity is None or _started_as(pid, identity) is not True:
            continue
        with contextlib.suppress(OSError):
            if os.getpgid(pid) == entry.pgid:
                return pid
    return None


def _with_members(entry: CodexNativeProcessEntry) -> CodexNativeProcessEntry:
    """Return *entry* with the processes that its group has now, if it is certainly its group."""
    if os.name != "posix":
        return entry
    try:
        listing = subprocess.run(
            ["ps", "-ax", "-o", "pid=,pgid="],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5.0,
        ).stdout
    except (OSError, subprocess.TimeoutExpired):
        return entry
    members = []
    for line in listing.splitlines():
        pid_text, _, pgid_text = line.strip().partition(" ")
        if pgid_text.strip() != str(entry.pgid) or pid_text == str(entry.pid):
            continue
        pid = int(pid_text)
        identity = _process_start_identity(pid)
        with contextlib.suppress(OSError):
            if identity is not None and os.getpgid(pid) == entry.pgid:
                members.append((pid, identity))
    # Checked last: the group was then the recorded one while its processes were read.
    if _recorded_pid_in_group(entry) is None:
        return entry
    return replace(entry, members=tuple(members))


def _process_start_identity(pid: int) -> str | None:
    proc_stat = _PROC_ROOT / str(pid) / "stat"
    with contextlib.suppress(OSError, IndexError):
        raw = proc_stat.read_text(encoding="utf-8")
        fields_after_name = raw.rsplit(")", 1)[1].split()
        start_ticks = fields_after_name[19]
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
        if boot_id:
            return f"linux:{boot_id}:{start_ticks}"
    # Its text depends on the language and time zone, which differ between a shell and a service.
    started_at = _ps_start_time(pid, {**os.environ, "LC_ALL": "C", "TZ": "UTC"})
    return f"ps-utc:{started_at}" if started_at else None


def _ps_start_time(pid: int, env: Mapping[str, str]) -> str | None:
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-ww", "-o", "lstart="],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() or None if proc.returncode == 0 else None


def _process_cmdline_has_tag(pid: int, session_tag: str) -> bool:
    needle = codex_native_session_tag_cmdline_arg(session_tag)
    cmdline = _process_cmdline(pid)
    return needle in cmdline


def _process_cmdline(pid: int) -> str:
    proc_cmdline = _PROC_ROOT / str(pid) / "cmdline"
    with contextlib.suppress(OSError):
        raw = proc_cmdline.read_bytes()
        if raw:
            return raw.replace(b"\x00", b" ").decode("utf-8", errors="replace")
    try:
        proc = subprocess.run(
            ["ps", "-p", str(pid), "-ww", "-o", "command="],
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _terminate_process_group(entry: CodexNativeProcessEntry) -> bool:
    if not _process_group_matches_entry(entry):
        return False
    try:
        os.killpg(entry.pgid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except (PermissionError, OSError):
        return False
    return True


def _process_group_matches_entry(entry: CodexNativeProcessEntry) -> bool:
    if os.name != "posix" or entry.pgid <= 1 or entry.pgid == os.getpgrp():
        return False
    if entry.process_start_identity is not None:
        return _recorded_pid_in_group(entry) is not None
    try:
        return os.getpgid(entry.pid) == entry.pgid
    except OSError:
        return False


def _reap_tmux_session(tmux_session_name: str | None) -> None:
    if not tmux_session_name:
        return
    if _tmux_session_exists(tmux_session_name):
        _kill_tmux_session(tmux_session_name)


def _tmux_session_exists(tmux_session_name: str) -> bool:
    try:
        proc = subprocess.run(
            ["tmux", "has-session", "-t", tmux_session_name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _kill_tmux_session(tmux_session_name: str) -> None:
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(
            ["tmux", "kill-session", "-t", tmux_session_name],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2.0,
        )


def _live_codex_app_server_processes(state_dir: Path) -> dict[int, int] | None:
    """
    Map live Codex app-server pids to pgids for *state_dir*'s session.

    This only reads what a command says, which a person's own may say too, so
    it is never enough to stop a process.
    Identity is the session state dir baked into the app-server command
    line (its ``-c`` config overrides name the bridge dir), which — unlike
    the argv0 crash tag — survives the npm shim's ``exec``.

    :param state_dir: The session's codex-native state dir, e.g.
        ``~/.zof-neutral/codex-native/<sha256(session)[:32]>``.
    :returns: ``pid -> pgid`` for matching live processes, or ``None`` when
        the process table could not be listed (non-posix, or ``ps`` failed
        or exited nonzero).
    """
    if os.name != "posix":
        return None
    raw = str(state_dir)
    # The bridge MCP args reach the command line JSON-encoded (see
    # ``bridge.codex_mcp_config_overrides``), which escapes non-ASCII as
    # ``\uXXXX``: match that spelling too so a live owner is never missed.
    needles = {raw, json.dumps(raw)[1:-1]}
    try:
        # macOS ps passes raw argv bytes through, so decode leniently: one
        # foreign process with non-UTF-8 argv must not crash the caller.
        result = subprocess.run(
            ["ps", "-axww", "-o", "pid=,pgid=,command="],
            check=False,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5.0,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        # An unsuccessful listing is unknown, never "no owner".
        return None
    listing = result.stdout or ""
    own_pgid = os.getpgid(0)
    matches: dict[int, int] = {}
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) != 3:
            continue
        pid_text, pgid_text, command = parts
        try:
            pid, pgid = int(pid_text), int(pgid_text)
        except ValueError:
            continue
        # "app-server" scopes the match to the codex app-server itself (the
        # session's bridge MCP child also carries the state dir, but it is a
        # member of the app-server's process group and dies with it).
        if "app-server" not in command or not any(n in command for n in needles):
            continue
        if pid == os.getpid() or pgid <= 0 or pgid == own_pgid:
            continue
        matches[pid] = pgid
    return matches


def codex_native_process_alive_for_state_dir(state_dir: Path) -> bool:
    """
    Report whether a live Codex app-server is still bound to *state_dir*.

    :param state_dir: The session's codex-native state dir.
    :returns: ``True`` when a matching process is live — or when liveness
        could not be determined, so callers that need proof of death treat
        the unknown case as alive.
    """
    live = _live_codex_app_server_processes(state_dir)
    return live is None or bool(live)


def _recorded_process_groups(pgids: set[int]) -> set[int]:
    """Return those of *pgids* with a recorded process that still runs, by id and start time."""
    path = codex_native_process_registry_path()
    with _registry_lock(path):
        entries = _read_registry(path)
    return {
        entry.pgid
        for entry in entries
        if entry.pgid in pgids
        and entry.process_start_identity is not None
        and _process_matches_entry(entry) is True
        and _process_group_matches_entry(entry)
    }


def reap_codex_native_processes_for_state_dir(
    state_dir: Path,
    *,
    grace_s: float = 1.5,
) -> int:
    """
    Kill any live Codex app-server still bound to *state_dir*'s session.

    A runner that dies without finishing graceful shutdown (host restart,
    hard exit) strands its app-server: the process runs in its own
    session, survives, and keeps holding the codex thread's writer lock —
    so every later ``thread/resume`` for the session is refused with
    "already has an active writer". Launch time is when that matters, so
    the launch path calls this first. The command line tells which session a
    process serves; it is stopped only if it is in the group of a process that
    the registry recorded, with the same start time. The group takes its
    bridge/hook children with it.

    :param state_dir: The session's codex-native state dir, e.g.
        ``~/.zof-neutral/codex-native/<sha256(session)[:32]>``.
    :param grace_s: Seconds to wait after SIGTERM before escalating the
        survivors to SIGKILL, e.g. ``1.5``.
    :returns: Number of matched processes signalled.
    """
    matches = _live_codex_app_server_processes(state_dir)
    if not matches:
        return 0
    recorded = _recorded_process_groups(set(matches.values()))
    # A recorded wrapper may end before its app-server, so each is known by its own start time.
    victims = {
        pid: (pgid, identity)
        for pid, pgid in matches.items()
        if pgid in recorded and (identity := _process_start_identity(pid)) is not None
    }
    if len(victims) < len(matches):
        _logger.info(
            "left %d process(es) that Neutral has no record of starting",
            len(matches) - len(victims),
        )
    if not victims:
        return 0
    for pgid in sorted({pgid for pgid, _identity in victims.values()}):
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline and any(_pid_alive(pid) for pid in victims):
        time.sleep(0.05)
    for pid, (pgid, identity) in victims.items():
        if _pid_alive(pid) and _process_start_identity(pid) == identity:
            with contextlib.suppress(OSError):
                os.killpg(pgid, signal.SIGKILL)
    _logger.warning(
        "reaped %d stale codex app-server process(es) for state dir %s",
        len(victims),
        state_dir.name,
    )
    return len(victims)
