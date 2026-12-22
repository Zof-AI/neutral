"""Answers Codex's PreToolUse hook with the verdict of the session's policies."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shlex
import shutil
import socket
import sys
import sysconfig
import tempfile
from collections.abc import Awaitable, Callable, Iterable
from pathlib import Path
from typing import Any, Protocol

from zof_neutral.inner.codex_policy_gate_hook import UNCHECKED

logger = logging.getLogger(__name__)

HOOK_SCRIPT = Path(__file__).with_name("codex_policy_gate_hook.py")
_SOCKET_NAME = "policy.sock"
# Codex runs the tool when its hook times out, so each wait ends before the one around it.
_VERDICT_TIMEOUT_S = 86_000
_HOOK_TIMEOUT_S = 86_400
_MAX_REQUEST_BYTES = 16 * 1024 * 1024
_MAX_REASON_LENGTH = 4000
# The shortest limit on a socket address, on macOS, with its ending zero byte.
_MAX_SOCKET_PATH_BYTES = 103
_ALLOWED = frozenset({"POLICY_ACTION_ALLOW", "POLICY_ACTION_UNSPECIFIED"})
# What Codex calls its own tools; a Neutral tool never takes one of these over.
_CODEX_TOOLS = frozenset({"Bash", "apply_patch"})
_CODEX_MCP_PREFIX = "mcp__"

# With ``unified_exec_tty`` off, or before it ``unified_exec``, an agent can't type into a
# running command, which Codex doesn't ask its hook about.
CONFIG_OVERRIDES = (
    "features.hooks=true",
    "features.unified_exec=false",
    "features.unified_exec_tty=false",
)
# These keep ``unified_exec`` on whatever the setting, and don't know the other one yet.
_UNCHECKABLE_VERSIONS = ((0, 150, 0), (0, 154, 0))
_MIN_VERSION = (0, 137, 0)


class _Verdict(Protocol):
    action: str
    reason: str | None


PolicyEvaluator = Callable[  # type: ignore[explicit-any]  # the adapter's own shape
    [str, dict[str, Any]], Awaitable[_Verdict]
]


class CodexPolicyGateError(RuntimeError):
    """Codex can't be made to ask before it runs a command."""


def gate_supported() -> bool:
    """Whether the gate works on this system; it needs Unix sockets."""
    return sys.platform != "win32"


def require_checkable_version(version: tuple[int, int, int] | None) -> None:
    """Refuse a Codex whose commands can't all be checked."""
    first, fixed = _UNCHECKABLE_VERSIONS
    if version is not None and version >= _MIN_VERSION and not first <= version < fixed:
        return
    name = ".".join(map(str, version)) if version else "of an unknown version"
    raise CodexPolicyGateError(
        f"Neutral can't check every command of Codex {name}, so it didn't start. "
        f"Update Codex to {'.'.join(map(str, fixed))} or later."
    )


def hook_runtime_roots() -> list[Path]:
    """What a sandboxed Codex must be able to read to run the hook."""
    listed = (sys.executable, sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib"))
    roots = [Path(entry).resolve() for entry in listed if entry]
    return [*dict.fromkeys([*roots, Path(sys.base_prefix).resolve() / "lib", HOOK_SCRIPT.parent])]


class CodexPolicyGate:
    """
    The harness's side of the hook: a socket in Codex's private home.

    Codex and its sub-agents share the hook, so all of them are asked here.
    """

    def __init__(self, home: Path, evaluate: PolicyEvaluator) -> None:
        self.socket_path = home / _SOCKET_NAME
        self._evaluate = evaluate
        self._server: asyncio.AbstractServer | None = None
        self._handlers: set[asyncio.Task[None]] = set()
        self._allowed_calls: set[str] = set()
        self._neutral_tools: frozenset[str] = frozenset()
        self._in_turn = False

    @property
    def config_override(self) -> str:
        """The ``-c`` value that registers the hook, beside any the user has."""
        python = str(Path(sys.executable))
        hook = shlex.join([python, "-I", "-S", str(HOOK_SCRIPT), str(self.socket_path)])
        # Also says no when Python itself can't start. The user's shell may not be a POSIX one.
        script = f"{hook} || {{ [ $? -eq 2 ] || echo {shlex.quote(UNCHECKED)} >&2; exit 2; }}"
        command = json.dumps(shlex.join(["/bin/sh", "-c", script]))
        entry = f'{{type="command",command={command},timeout={_HOOK_TIMEOUT_S}}}'
        return f"hooks.PreToolUse=[{{hooks=[{entry}]}}]"

    async def start(self) -> None:
        listener = _listen(self.socket_path)
        try:
            self._server = await asyncio.start_unix_server(self._serve, sock=listener)
        except BaseException:
            listener.close()
            raise

    def begin_turn(self, neutral_tools: Iterable[str]) -> None:
        """Start answering; *neutral_tools* are checked where Neutral runs them."""
        self._neutral_tools = frozenset(
            name
            for name in neutral_tools
            if name not in _CODEX_TOOLS and not name.startswith(_CODEX_MCP_PREFIX)
        )
        self._in_turn = True

    def end_turn(self) -> None:
        self._in_turn = False

    def allowed(self, call_id: object) -> bool:
        """Whether the policies let this call run."""
        return call_id in self._allowed_calls

    async def close(self) -> None:
        self._in_turn = False
        server, self._server = self._server, None
        if server is not None:
            server.close()
        # One may be waiting for a person; without an answer its hook says no.
        pending = list(self._handlers)
        for handler in pending:
            handler.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        with contextlib.suppress(OSError):
            self.socket_path.unlink()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._handlers.add(task)
        try:
            reason = await self._answer(reader)
            reply = {"allow": True} if reason is None else {"reason": reason[:_MAX_REASON_LENGTH]}
            writer.write(json.dumps(reply).encode())
            with contextlib.suppress(ConnectionError, OSError):
                await writer.drain()
        except Exception:  # without a reply the hook says no
            logger.exception("Codex policy gate failed")
        finally:
            self._handlers.discard(task)
            writer.close()

    async def _answer(self, reader: asyncio.StreamReader) -> str | None:
        """Return why the call may not run, or ``None`` when it may."""
        raw = await asyncio.wait_for(reader.read(-1), timeout=30)
        if len(raw) > _MAX_REQUEST_BYTES:
            return "This call is too large for Neutral to check, so it didn't run."
        try:
            call = json.loads(raw)
        except ValueError:
            return UNCHECKED
        name = call.get("tool_name") if isinstance(call, dict) else None
        if not isinstance(name, str) or not name:
            return UNCHECKED
        if name in self._neutral_tools:
            return None
        if not self._in_turn:
            return "Neutral only checks calls while a turn is running, so this one didn't run."
        data = {"name": name, "arguments": call.get("tool_input")}
        verdict = await asyncio.wait_for(
            self._evaluate("PHASE_TOOL_CALL", data), timeout=_VERDICT_TIMEOUT_S
        )
        if getattr(verdict, "action", None) not in _ALLOWED:
            return getattr(verdict, "reason", None) or "Blocked by a policy."
        call_id = call.get("tool_use_id")
        if isinstance(call_id, str):
            self._allowed_calls.add(call_id)
        return None


def _listen(path: Path) -> socket.socket:
    """Listen on *path*, which may be longer than a socket address."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    link_dir: str | None = None
    try:
        address = path
        if len(os.fsencode(path)) > _MAX_SOCKET_PATH_BYTES:
            link_dir = tempfile.mkdtemp(prefix="neutral-", dir="/tmp")
            address = Path(link_dir, "d", path.name)
            (Path(link_dir) / "d").symlink_to(path.parent)
        listener.bind(str(address))
        path.chmod(0o600)
    except BaseException:
        listener.close()
        raise
    finally:
        if link_dir is not None:
            shutil.rmtree(link_dir, ignore_errors=True)
    return listener
