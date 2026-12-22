"""Prove that a session cookie came from a browser sign-in.

The session cookie and every bearer token are HS256 tokens signed with the
cookie secret. That secret persists (in the environment or in
``<data_dir>/accounts-cookie-secret``) so CLI tokens, client credentials and
device grants survive a restart, and a process running as the same OS user can
read it. Signing alone therefore cannot tell a browser sign-in apart from a
token that an agent re-signed with ``browser_session`` added.

A browser sign-in also carries ``browser_proof``: an HMAC of its claims under a
key that lives only in the server's memory. The key is generated when the
server starts, is never written to disk or to the environment, and the two
planes of a two-process server receive it over a private pipe. A restart
creates a new key, so browser sessions end and the person signs in again;
bearer tokens are unaffected.

A multi-replica deployment whose agents never run as the server's OS user can
share one key by setting ``ZOF_NEUTRAL_BROWSER_SESSION_KEY`` (64+ hex chars) on
every replica. The server takes it out of its environment at startup.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from collections.abc import Mapping
from typing import Any

from zof_neutral.runner.identity import BROWSER_SESSION_KEY_ENV_VAR, SERVER_SIGNING_SECRET_ENV_VARS

BROWSER_PROOF_CLAIM = "browser_proof"
KEY_BYTES = 32
_PROOF_CONTEXT = b"zof-neutral/browser-session/v1\n"

_lock = threading.Lock()
_key: bytes | None = None
# When this process got its key, i.e. when it started.
_key_since = 0.0


def _parse_key(raw: str) -> bytes:
    try:
        key = bytes.fromhex(raw.strip())
    except ValueError as exc:
        raise RuntimeError(f"{BROWSER_SESSION_KEY_ENV_VAR} must be a hex string") from exc
    if len(key) < KEY_BYTES:
        raise RuntimeError(
            f"{BROWSER_SESSION_KEY_ENV_VAR} must be at least 32 bytes (64 hex chars)"
        )
    return key


def install(key: bytes) -> None:
    """Use *key* for this process, e.g. the key a plane received from its supervisor.

    :param key: At least 32 random bytes.
    """
    global _key, _key_since
    if len(key) < KEY_BYTES:
        raise ValueError("browser session key must be at least 32 bytes")
    with _lock:
        _key = bytes(key)
        _key_since = time.time()


def current() -> bytes:
    """Return this process's key, creating it on first use."""
    global _key, _key_since
    with _lock:
        if _key is None:
            configured = os.environ.pop(BROWSER_SESSION_KEY_ENV_VAR, None)
            _key = _parse_key(configured) if configured else secrets.token_bytes(KEY_BYTES)
            _key_since = time.time()
        return _key


def take_server_secrets_from_environment() -> None:
    """Fix this process's key, then remove every server signing secret from ``os.environ``.

    Call once the auth config has been read, before the server starts anything.
    Every child inherits ``os.environ`` unless its spawn path builds another
    one, so removing the secrets here keeps them out of agents, panes, shells,
    bridges and tools without relying on each spawn path to filter.
    """
    current()
    for name in SERVER_SIGNING_SECRET_ENV_VARS:
        os.environ.pop(name, None)


def _message(claims: Mapping[str, Any]) -> bytes:
    # Every other claim is bound, so a proof copied onto different claims fails.
    proven = {name: value for name, value in claims.items() if name != BROWSER_PROOF_CLAIM}
    return _PROOF_CONTEXT + json.dumps(proven, sort_keys=True, separators=(",", ":")).encode()


def proof_for(claims: Mapping[str, Any]) -> str:
    """Return the ``browser_proof`` value for a browser cookie's claims.

    :param claims: The token's claims, e.g. ``{"sub": "alice@example.com", "iat": 1, ...}``.
    :returns: A hex HMAC-SHA256 digest.
    """
    return hmac.new(current(), _message(claims), hashlib.sha256).hexdigest()


def is_proven(claims: Mapping[str, Any]) -> bool:
    """Whether *claims* carry a ``browser_proof`` this process minted."""
    proof = claims.get(BROWSER_PROOF_CLAIM)
    if not isinstance(proof, str):
        return False
    return hmac.compare_digest(proof, proof_for(claims))


def ended_by_restart(claims: Mapping[str, Any]) -> bool:
    """Whether *claims* are a browser sign-in from before this process had its key."""
    issued = claims.get("iat")
    return (
        claims.get("browser_session") is True
        and isinstance(claims.get(BROWSER_PROOF_CLAIM), str)
        and isinstance(issued, int)
        and not is_proven(claims)
        and issued <= _key_since
    )


def reset_for_tests() -> None:
    """Forget the key, as a server restart does."""
    global _key
    with _lock:
        _key = None
