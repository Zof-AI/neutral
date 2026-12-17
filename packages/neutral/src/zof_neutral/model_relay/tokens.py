"""Per-session ``zrt_`` relay tokens; the table keeps only their SHA-256."""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Final

from zof_neutral.model_relay.codes import RefusalCode

TOKEN_PREFIX: Final = "zrt_"
TOKEN_BYTES: Final = 32
TOKEN_IDLE_S: Final = 7200
TOKEN_HARD_MAX_S: Final = 86_400
# Revoked or expired hashes kept so a late caller hears "revoked"/"expired", not "unknown".
DEFAULT_MAX_RETAINED: Final = 1024

_TOKEN_SHAPE: Final = re.compile(r"zrt_[A-Za-z0-9_\-]{43}")

type RandomBytes = Callable[[int], bytes]


def issue_token(random_bytes: RandomBytes) -> str:
    raw = random_bytes(TOKEN_BYTES)
    if len(raw) != TOKEN_BYTES:
        raise ValueError("random source returned the wrong number of bytes")
    return TOKEN_PREFIX + base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def is_well_formed(token: str) -> bool:
    return _TOKEN_SHAPE.fullmatch(token) is not None


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_id_for(token_hash: str) -> str:
    return token_hash[:8]


@dataclass(frozen=True)
class SessionEntry:
    session_id: str
    harness: str
    models: frozenset[str]
    token_hash: str
    issued_at: float
    last_used_at: float
    revoked: bool = False

    @property
    def token_id(self) -> str:
        return token_id_for(self.token_hash)

    def expires_at(self, idle_s: float, hard_max_s: float) -> float:
        return min(self.last_used_at + idle_s, self.issued_at + hard_max_s)


@dataclass(frozen=True)
class IssuedToken:
    """The only place the clear token exists; it is shown once and kept out of ``repr``."""

    token: str = field(repr=False)
    entry: SessionEntry

    @property
    def token_id(self) -> str:
        return self.entry.token_id


class TokenTable:
    """In-memory session table; a relay restart forgets every token by design."""

    def __init__(
        self,
        idle_s: float = TOKEN_IDLE_S,
        hard_max_s: float = TOKEN_HARD_MAX_S,
        max_retained: int = DEFAULT_MAX_RETAINED,
    ) -> None:
        self._idle_s = idle_s
        self._hard_max_s = hard_max_s
        self._max_retained = max_retained
        self._entries: dict[str, SessionEntry] = {}

    def _is_live(self, entry: SessionEntry, now: float) -> bool:
        return not entry.revoked and now <= entry.expires_at(self._idle_s, self._hard_max_s)

    def entries(self) -> tuple[SessionEntry, ...]:
        return tuple(self._entries.values())

    def token_hashes(self) -> frozenset[str]:
        return frozenset(self._entries)

    def live_entries(self, now: float) -> tuple[SessionEntry, ...]:
        return tuple(entry for entry in self._entries.values() if self._is_live(entry, now))

    def live_count(self, now: float) -> int:
        return len(self.live_entries(now))

    def is_live_session(self, session_id: str, now: float) -> bool:
        return any(entry.session_id == session_id for entry in self.live_entries(now))

    def seconds_until_next_expiry(self, now: float) -> float | None:
        live = self.live_entries(now)
        if not live:
            return None
        return min(entry.expires_at(self._idle_s, self._hard_max_s) for entry in live) - now

    def add(
        self,
        session_id: str,
        harness: str,
        models: frozenset[str],
        now: float,
        random_bytes: RandomBytes,
    ) -> IssuedToken:
        token = issue_token(random_bytes)
        token_hash = hash_token(token)
        if token_hash in self._entries:
            raise ValueError("relay token collision; the random source is not random")
        self.revoke_session(session_id)
        entry = SessionEntry(
            session_id=session_id,
            harness=harness,
            models=models,
            token_hash=token_hash,
            issued_at=now,
            last_used_at=now,
        )
        self._entries[token_hash] = entry
        self._prune(now)
        return IssuedToken(token=token, entry=entry)

    def lookup(self, token: str, now: float) -> SessionEntry | RefusalCode:
        if not is_well_formed(token):
            return RefusalCode.RELAY_TOKEN_MALFORMED
        entry = self._entries.get(hash_token(token))
        if entry is None:
            return RefusalCode.RELAY_TOKEN_UNKNOWN
        if entry.revoked:
            return RefusalCode.RELAY_TOKEN_REVOKED
        if not self._is_live(entry, now):
            return RefusalCode.RELAY_TOKEN_EXPIRED
        return entry

    def touch(self, token_hash: str, now: float) -> None:
        entry = self._entries.get(token_hash)
        if entry is not None and now > entry.last_used_at:
            self._entries[token_hash] = replace(entry, last_used_at=now)

    def revoke_token(self, token: str) -> None:
        token_hash = hash_token(token)
        entry = self._entries.get(token_hash)
        if entry is not None and not entry.revoked:
            self._entries[token_hash] = replace(entry, revoked=True)

    def revoke_session(self, session_id: str) -> bool:
        revoked_any = False
        for token_hash, entry in list(self._entries.items()):
            if entry.session_id == session_id and not entry.revoked:
                self._entries[token_hash] = replace(entry, revoked=True)
                revoked_any = True
        return revoked_any

    def _prune(self, now: float) -> None:
        dead = [entry for entry in self._entries.values() if not self._is_live(entry, now)]
        excess = len(dead) - self._max_retained
        if excess <= 0:
            return
        dead.sort(key=lambda entry: entry.issued_at)
        for entry in dead[:excess]:
            del self._entries[entry.token_hash]
