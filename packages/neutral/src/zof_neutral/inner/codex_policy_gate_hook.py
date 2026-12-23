"""Codex PreToolUse hook that asks the Neutral harness before a tool runs.

Codex runs the tool unless its hook blocks it, so this exits 0 only for a clear yes. Any
other outcome exits 2 with a reason, which is how a Codex hook says no.
"""

from __future__ import annotations

import json
import os
import socket
import sys

UNCHECKED = "Neutral couldn't check this, so it didn't run."
ANSWER_TIMEOUT_S = 86_200
_MAX_REPLY_BYTES = 64 * 1024


def ask(socket_path: str, request: bytes) -> str | None:
    """Return why the call may not run, or ``None`` when it may."""
    # The path can be longer than a socket address may be, so connect from its directory.
    os.chdir(os.path.dirname(socket_path))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(ANSWER_TIMEOUT_S)
        client.connect(os.path.basename(socket_path))
        client.sendall(request)
        client.shutdown(socket.SHUT_WR)
        with client.makefile("rb") as stream:
            reply = json.loads(stream.read(_MAX_REPLY_BYTES))
    if reply == {"allow": True}:
        return None
    reason = reply.get("reason")
    return reason if isinstance(reason, str) and reason.strip() else UNCHECKED


def main() -> None:
    try:
        reason = ask(sys.argv[1], sys.stdin.buffer.read())
    except BaseException:  # noqa: BLE001 -- whatever went wrong, the tool must not run
        reason = UNCHECKED
    if reason is not None:
        # Codex adds its own full stop.
        sys.stderr.write(reason.rstrip().removesuffix(".") + "\n")
        sys.stderr.flush()
        os._exit(2)


if __name__ == "__main__":
    main()
