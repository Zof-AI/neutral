"""Signer-private credential lifetime; the implementation lives in ``credential_lifecycle``."""

from __future__ import annotations

from .credential_lifecycle import (
    CredentialLifecycle,
    CredentialUnavailableError,
    _authoritative_expiry,
    _Credential,
)

__all__ = [
    "CredentialLifecycle",
    "CredentialUnavailableError",
    "_Credential",
    "_authoritative_expiry",
]
