"""Each person's own Claude API key, kept encrypted on this server for their own sandboxes.

The key never enters a sandbox: the sandbox's credential proxy reads it at most once a minute,
and only for boxes the key's owner launched. This form takes API keys only; the operator's own
subscription token goes in the server config (``sandbox.claude``) instead.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from zof_neutral.inner.claude_oauth import CLAUDE_OAUTH_TOKEN_PREFIX, is_claude_oauth_token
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
    if is_claude_oauth_token(key):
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


ServerClaudeKind = Literal["api_key", "subscription_token"]
_SERVER_CLAUDE_FIELDS: Final[dict[str, ServerClaudeKind]] = {
    "api_key_ref": "api_key",
    "oauth_token_ref": "subscription_token",
}
# A reference only: a literal value would put the secret in the config file.
_REF_PREFIXES: Final = ("env:", "file:", "keychain:")
OwnerResolver = Callable[[str], Mapping[str, object] | None]


@dataclass(frozen=True)
class ServerClaudeCredential:
    """The operator's own Claude credential for every sandbox whose owner saved no key."""

    kind: ServerClaudeKind
    ref: str

    def resolve(self) -> str | None:
        """The value, read now so a rotation applies; ``None``, logged unquoted, if unusable."""
        field_name = next(
            name for name, kind in _SERVER_CLAUDE_FIELDS.items() if kind == self.kind
        )
        try:
            if self.ref.startswith("file:"):
                value = Path(self.ref.removeprefix("file:")).read_text(encoding="utf-8").strip()
            else:
                # Imported lazily: provider config pulls in most of onboarding.
                from zof_neutral.onboarding.provider_config import resolve_secret

                value = resolve_secret(self.ref)
        except Exception:  # noqa: BLE001 - the error may quote what it read
            _logger.warning("sandbox.claude.%s could not be read; Claude Code is off", field_name)
            return None
        oauth = is_claude_oauth_token(value)
        if (oauth != (self.kind == "subscription_token")) or _KEY_SHAPE.fullmatch(value) is None:
            _logger.warning(
                "sandbox.claude.%s does not hold a %s; Claude Code is off",
                field_name,
                f"subscription token ({CLAUDE_OAUTH_TOKEN_PREFIX}...)"
                if self.kind != "api_key"
                else "Claude API key",
            )
            return None
        return value


def parse_server_claude(raw: object) -> ServerClaudeCredential | None:
    """The ``sandbox.claude`` block: exactly one of ``api_key_ref`` or ``oauth_token_ref``.

    :raises ValueError: For any other shape, so a typo stops startup.
    """
    if raw is None:
        return None
    fields = " or ".join(_SERVER_CLAUDE_FIELDS)
    if not isinstance(raw, dict) or len(raw) != 1 or next(iter(raw)) not in _SERVER_CLAUDE_FIELDS:
        raise ValueError(f"server config 'sandbox.claude' must set exactly one of {fields}")
    ((field_name, ref),) = raw.items()
    if not isinstance(ref, str) or not any(
        ref.startswith(prefix) and len(ref) > len(prefix) for prefix in _REF_PREFIXES
    ):
        raise ValueError(
            f"server config 'sandbox.claude.{field_name}' must be a reference "
            "(env:VAR, file:/path or keychain:name), never the value itself"
        )
    return ServerClaudeCredential(_SERVER_CLAUDE_FIELDS[field_name], ref)


def claude_credential_resolver(
    people: OwnerResolver | None, server: ServerClaudeCredential | None
) -> OwnerResolver | None:
    """A person's own key for their boxes, else the server's credential; ``None`` with neither.

    Both come back as ``{"api_key": value}``; the proxy picks the header from the value.
    """
    if people is None and server is None:
        return None

    def resolve(user_id: str) -> Mapping[str, object] | None:
        if people is not None:
            try:
                found = people(user_id)
            except Exception:  # noqa: BLE001 - the store's message may quote what it read
                _logger.warning("could not read a saved Claude key; using the server's own")
                found = None
            if found:
                return found
        value = server.resolve() if server is not None else None
        return {"api_key": value} if value else None

    return resolve


def build_claude_key_store(db_uri: str) -> CredentialStore | None:
    """The encrypted store, or ``None`` when this server has no key to encrypt credentials with."""
    cipher = build_secret_cipher()
    return CredentialStore(db_uri, cipher) if cipher is not None else None


__all__ = [
    "CLAUDE_KEY_CREDENTIAL",
    "CLAUDE_KEY_PROVIDER",
    "ClaudeKeyRejectedError",
    "ClaudeKeys",
    "ServerClaudeCredential",
    "build_claude_key_store",
    "check_claude_key",
    "claude_credential_resolver",
    "parse_server_claude",
]
