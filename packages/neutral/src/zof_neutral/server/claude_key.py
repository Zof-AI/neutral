"""Each person's own Claude API key, kept encrypted on this server for their own sandboxes.

The key never enters a sandbox: the sandbox's credential proxy reads it at most once a minute,
and only for boxes the key's owner launched. A Claude subscription token is refused, because
Anthropic doesn't allow apps to store or forward those.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from typing import Final, Literal

from zof_neutral.stores.credential_store import build_secret_cipher
from zof_neutral.stores.credential_store.sqlalchemy_store import CredentialStore
from zof_neutral.stores.entities import ProviderConnection

_logger = logging.getLogger(__name__)

# The key under ManagedSandboxDeployment.owner_credentials the sandbox launch reads.
CLAUDE_KEY_CREDENTIAL: Final = "anthropic"
# The provider name of the encrypted row in the per-user credential store.
CLAUDE_KEY_PROVIDER: Final = "claude-api-key"
# A printable header value; real keys are about 100 characters.
_KEY_SHAPE: Final = re.compile(r"[\x21-\x7e]{20,512}\Z")
_SUBSCRIPTION_TOKEN_PREFIX: Final = "sk-ant-oat"

ClaudeKeyProblem = Literal["subscription_token", "malformed"]


class ClaudeKeyRejectedError(ValueError):
    """A pasted value that is not an API key; the message never quotes it."""

    def __init__(self, problem: ClaudeKeyProblem) -> None:
        self.problem = problem
        super().__init__(problem)


def check_claude_key(value: str) -> str:
    """The trimmed key, or a refusal that says what was pasted instead.

    :raises ClaudeKeyRejectedError: For a subscription token or a value that can't be a key.
    """
    key = value.strip()
    if key.startswith(_SUBSCRIPTION_TOKEN_PREFIX):
        raise ClaudeKeyRejectedError("subscription_token")
    if _KEY_SHAPE.fullmatch(key) is None:
        raise ClaudeKeyRejectedError("malformed")
    return key


class ClaudeKeys:
    """Save, read and remove one person's key; *enabled* is the admin switch, read per use."""

    def __init__(self, store: CredentialStore, enabled: Callable[[str], bool]) -> None:
        self._store = store
        self._enabled = enabled

    def enabled(self, user_id: str) -> bool:
        return self._enabled(user_id)

    def status(self, user_id: str) -> ProviderConnection | None:
        """The row without its secret, for the settings page."""
        return self._store.get(user_id, CLAUDE_KEY_PROVIDER)

    def save(self, user_id: str, key: str) -> None:
        self._store.upsert(
            user_id, CLAUDE_KEY_PROVIDER, secret={"api_key": check_claude_key(key)}, metadata={}
        )

    def remove(self, user_id: str) -> bool:
        return self._store.delete(user_id, CLAUDE_KEY_PROVIDER)

    def resolve(self, user_id: str) -> Mapping[str, object] | None:
        """``{"api_key": ...}`` for *user_id*'s own boxes, or ``None`` when off or unset."""
        if not self._enabled(user_id):
            return None
        connection = self._store.get(user_id, CLAUDE_KEY_PROVIDER, with_secret=True)
        if connection is None:
            return None
        key = (connection.secret or {}).get("api_key")
        if not isinstance(key, str) or not key:
            _logger.warning("a saved Claude key could not be read; it needs saving again")
            return None
        return {"api_key": key}


def build_claude_key_store(db_uri: str) -> CredentialStore | None:
    """The encrypted store, or ``None`` when this server has no key to encrypt credentials with."""
    cipher = build_secret_cipher()
    return CredentialStore(db_uri, cipher) if cipher is not None else None


__all__ = [
    "CLAUDE_KEY_CREDENTIAL",
    "CLAUDE_KEY_PROVIDER",
    "ClaudeKeyRejectedError",
    "ClaudeKeys",
    "build_claude_key_store",
    "check_claude_key",
]
