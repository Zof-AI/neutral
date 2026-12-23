"""AES-GCM cipher with a key file beside the server's data, for a server on one machine.

A managed key (KMS, Vault, Azure) protects a shared deploy; on a local install the key and the
database sit on the same disk either way, so a 0600 key file is the honest equivalent.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import logging
import os
import secrets
import stat
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from zof_neutral.stores.credential_store.secret_cipher import (
    CREDENTIAL_CIPHER_ENV_VAR,
    LOCAL_ENVELOPE_PREFIX,
    SecretContext,
    build_secret_cipher,
)

_logger = logging.getLogger(__name__)

#: Path of the local key file. ``zof-neutral server`` sets it for a loopback bind.
CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR = "ZOF_NEUTRAL_CREDENTIAL_LOCAL_KEY_FILE"

#: Signs connector OAuth state; the connector sign-in routes refuse to start without it.
OAUTH_STATE_SECRET_ENV_VAR = "ZOF_NEUTRAL_MCP_OAUTH_STATE_SECRET"

_KEY_FILENAME = "credential-key"
_STATE_SECRET_FILENAME = "mcp-oauth-state-secret"
_NONCE_BYTES = 12


def _aad(context: SecretContext) -> bytes:
    # Sorted JSON, so no field value can make two identities serialize the same.
    return json.dumps(dict(context), sort_keys=True, separators=(",", ":")).encode()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _create_private_file(path: Path, content: bytes) -> None:
    """Publish a complete 0600 file at *path*, or leave the one a concurrent start made first."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkstemp creates the file 0600 on POSIX.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.write(fd, content)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        # A hard link never replaces an existing file, so a reader sees no file or a whole one.
        os.link(tmp, path)
    except FileExistsError:
        pass
    except OSError:
        # No hard links on this filesystem: exclusive create still never overwrites.
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                os.write(fd, content)
            finally:
                os.close(fd)
    finally:
        os.unlink(tmp)


def _read_private_file(path: Path) -> str:
    # Windows reports 0o666 whatever its ACLs say, so the mode says nothing there.
    if os.name != "nt" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        _logger.warning("%s is readable by other users; run chmod 600 on it", path)
    return path.read_text().strip()


def _load_or_create_key(path: Path) -> bytes:
    try:
        if not path.exists():
            key = AESGCM.generate_key(bit_length=256)
            _create_private_file(path, base64.b64encode(key) + b"\n")
        text = _read_private_file(path)
    except OSError as exc:
        raise ValueError(
            f"The credential key file {path} cannot be read or created: {exc}"
        ) from None
    try:
        key = base64.b64decode(text, validate=True)
    except (ValueError, binascii.Error):
        key = b""
    if len(key) != 32:
        raise ValueError(f"The credential key file {path} is not a 256-bit key.")
    return key


class LocalSecretCipher:
    """Each ciphertext carries the key's fingerprint, so a replaced key file is a loud error."""

    def __init__(self, key: bytes) -> None:
        self._aes = AESGCM(key)
        self._fingerprint = hashlib.sha256(key).hexdigest()[:16]

    @classmethod
    def from_key_file(cls, path: Path) -> LocalSecretCipher:
        return cls(_load_or_create_key(path))

    def encrypt(self, plaintext: str, *, context: SecretContext) -> str:
        nonce = os.urandom(_NONCE_BYTES)
        sealed = self._aes.encrypt(nonce, plaintext.encode("utf-8"), _aad(context))
        return f"{LOCAL_ENVELOPE_PREFIX}{self._fingerprint}:{_b64(nonce + sealed)}"

    def decrypt(self, ciphertext: str, *, context: SecretContext) -> str | None:
        if not ciphertext.startswith(LOCAL_ENVELOPE_PREFIX):
            raise ValueError("Stored credentials require a different encryption backend")
        fingerprint, _, body = ciphertext[len(LOCAL_ENVELOPE_PREFIX) :].partition(":")
        if fingerprint != self._fingerprint:
            raise ValueError("Stored credentials were encrypted with a different local key file")
        try:
            raw = _unb64(body)
            plain = self._aes.decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], _aad(context))
            return plain.decode()
        except (ValueError, binascii.Error, InvalidTag, UnicodeDecodeError):
            return None


def build_local_secret_cipher() -> LocalSecretCipher | None:
    path = os.environ.get(CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR, "").strip()
    return LocalSecretCipher.from_key_file(Path(path).expanduser()) if path else None


def apply_local_cipher_default(host: str, data_dir: str | os.PathLike[str]) -> bool:
    """Turn on the local key for a loopback server with no backend, or an explicit ``local``.

    Returns whether the local backend is selected. A shared server is never switched on
    silently, and a broken backend setting is left for startup to report.
    """
    from zof_neutral.server.auth import bind_host_is_loopback

    selected = os.environ.get(CREDENTIAL_CIPHER_ENV_VAR, "").strip().lower()
    if not selected:
        if not bind_host_is_loopback(host):
            return False
        try:
            configured = build_secret_cipher() is not None
        except ValueError:
            return False
        if configured:
            return False
        os.environ[CREDENTIAL_CIPHER_ENV_VAR] = "local"
    elif selected != "local":
        return False
    # Compose passes an unset value as "", which means unset here too.
    if not os.environ.get(CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR, "").strip():
        os.environ[CREDENTIAL_LOCAL_KEY_FILE_ENV_VAR] = str(Path(data_dir) / _KEY_FILENAME)
    return True


def apply_local_oauth_state_default(host: str, data_dir: str | os.PathLike[str]) -> None:
    """Give a loopback server a persistent connector sign-in secret; an operator's value wins."""
    from zof_neutral.server.auth import bind_host_is_loopback

    if os.environ.get(OAUTH_STATE_SECRET_ENV_VAR, "").strip() or not bind_host_is_loopback(host):
        return
    path = Path(data_dir) / _STATE_SECRET_FILENAME
    try:
        if not path.exists():
            _create_private_file(path, secrets.token_urlsafe(48).encode("ascii") + b"\n")
        value = _read_private_file(path)
    except OSError as exc:
        # Sign-ins then answer "not set up" with what to set; the rest of the server still runs.
        _logger.warning("Connector sign-in secret at %s is unusable: %s", path, exc)
        return
    if len(value) >= 32:
        os.environ[OAUTH_STATE_SECRET_ENV_VAR] = value
