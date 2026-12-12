"""This server's own Zof Control Plane credential (``zni_…``), kept server-side only.

The Control Plane issues one credential per Neutral server. Neutral sends it as the bearer
of every ``/internal/neutral`` call. It is resolved in this order:

1. ``ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL``, when an operator sets it.
2. The stored copy: one server-level row, encrypted with the credential store's cipher.
3. The shared ``ZOF_CONTROL_PLANE_TOKEN``, kept for the hosted server until it is retired.

The plaintext lives only in this process's memory. It is never logged, put in an error,
sent to the browser, or forwarded to a host, runner, harness or sandbox
(see :func:`zof_neutral.util.env_credentials.is_server_only_credential`).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
from collections.abc import Mapping
from typing import Final

from sqlalchemy import delete
from sqlalchemy.orm import Session

from zof_neutral.db.db_models import DEFAULT_WORKSPACE_ID, SqlConnection
from zof_neutral.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from zof_neutral.stores.credential_store import build_secret_cipher
from zof_neutral.stores.credential_store.azure_cipher import check_azure_replacement
from zof_neutral.stores.credential_store.secret_cipher import SecretCipher
from zof_neutral.stores.credential_store.sqlalchemy_store import _enc_context
from zof_neutral.util.env_credentials import (
    CONTROL_PLANE_TOKEN_ENV,
    INSTANCE_CREDENTIAL,
    INSTANCE_CREDENTIAL_ENV,
)

_logger = logging.getLogger(__name__)

# One server-level row in the connections table. The owner can't be an account:
# usernames start with a letter or digit.
SERVER_OWNER: Final = "__server__"
PROVIDER: Final = "zof-neutral-instance"
_KEY: Final = (DEFAULT_WORKSPACE_ID, SERVER_OWNER, PROVIDER, "")
_REFRESH_SECONDS: Final = 60.0


class InvalidInstanceCredential(ValueError):
    """The value isn't a Control Plane instance credential. Never carries the value."""

    def __init__(self) -> None:
        super().__init__("Not a Zof instance credential (expected zni_ and 43 characters)")


class InstanceCredentialStore:
    """The encrypted server-level copy of the instance credential."""

    def __init__(self, storage_location: str, secret_cipher: SecretCipher) -> None:
        engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            engine, query_name_prefix="zof_neutral.instance_credential"
        )
        self._session_immediate = make_named_managed_session_maker(
            engine, query_name_prefix="zof_neutral.instance_credential", immediate=True
        )
        self._cipher = secret_cipher

    def __repr__(self) -> str:
        return "InstanceCredentialStore()"

    def save(self, credential: str) -> None:
        """Store *credential*, replacing any earlier one (rotation)."""
        if not INSTANCE_CREDENTIAL.fullmatch(credential):
            raise InvalidInstanceCredential
        secret_enc = self._cipher.encrypt(
            json.dumps({"credential": credential}), context=_enc_context(*_KEY)
        )
        now = now_epoch()

        def write(session: Session) -> None:
            row = session.get(SqlConnection, _KEY)
            if row is None:
                session.add(
                    SqlConnection(
                        workspace_id=DEFAULT_WORKSPACE_ID,
                        user_id=SERVER_OWNER,
                        provider=PROVIDER,
                        account_id="",
                        secret_enc=secret_enc,
                        metadata_json="{}",
                        created_at=now,
                        updated_at=now,
                    )
                )
                return
            check_azure_replacement(row.secret_enc, secret_enc)
            row.secret_enc = secret_enc
            row.updated_at = now

        run_write_transaction(self._session_immediate, "save", write)

    def load(self) -> str | None:
        """The stored credential, or ``None`` when none is stored or it can't be read."""
        with self._session("load") as session:
            row = session.get(SqlConnection, _KEY)
            secret_enc = row.secret_enc if row is not None else None
        if secret_enc is None:
            return None
        plaintext = self._cipher.decrypt(secret_enc, context=_enc_context(*_KEY))
        try:
            value = json.loads(plaintext).get("credential") if plaintext else None
        except (ValueError, AttributeError):
            value = None
        if not isinstance(value, str) or not INSTANCE_CREDENTIAL.fullmatch(value):
            _logger.warning("The stored Zof instance credential can't be read; store it again")
            return None
        return value

    def delete(self) -> bool:
        """Remove the stored credential. ``True`` when one was removed."""

        def write(session: Session) -> bool:
            result = session.execute(
                delete(SqlConnection).where(
                    SqlConnection.workspace_id == DEFAULT_WORKSPACE_ID,
                    SqlConnection.user_id == SERVER_OWNER,
                    SqlConnection.provider == PROVIDER,
                )
            )
            return bool(getattr(result, "rowcount", 0))

        return run_write_transaction(self._session_immediate, "delete", write)


def build_instance_credential_store(db_uri: str) -> InstanceCredentialStore | None:
    """The store, or ``None`` when no credential-store cipher is configured."""
    try:
        cipher = build_secret_cipher()
    except ValueError as error:
        _logger.error("The Zof instance credential store is off: %s", error)
        return None
    return InstanceCredentialStore(db_uri, cipher) if cipher is not None else None


_store: InstanceCredentialStore | None = None
_stored: str | None = None
_loaded_at: float | None = None
_generation = 0
_refresh: asyncio.Task[None] | None = None


def configure(store: InstanceCredentialStore | None) -> None:
    """Use *store* for this process and read it once now (a startup read)."""
    global _store, _refresh
    _store, _refresh = store, None
    _remember(None)
    if store is not None:
        _remember(_safe_load(store))


def _remember(value: str | None) -> None:
    global _stored, _loaded_at, _generation
    _stored, _loaded_at, _generation = value, time.monotonic(), _generation + 1


def _safe_load(store: InstanceCredentialStore) -> str | None:
    try:
        return store.load()
    except Exception as error:  # noqa: BLE001 — storage and cipher errors never carry the value
        _logger.warning(
            "Couldn't read the stored Zof instance credential (%s)", type(error).__name__
        )
        return None


async def _reload(store: InstanceCredentialStore) -> None:
    started = _generation
    value = await asyncio.to_thread(_safe_load, store)
    # A save or removal in this process while the read ran is newer: keep it.
    if store is _store and started == _generation:
        _remember(value)


def stored_instance_credential() -> str | None:
    """The stored credential as last read. Rereads it in the background once a minute,
    so a rotation by another server process applies without a restart."""
    global _refresh
    store = _store
    if store is None:
        return None
    stale = _loaded_at is None or time.monotonic() - _loaded_at >= _REFRESH_SECONDS
    if stale and (_refresh is None or _refresh.done()):
        with contextlib.suppress(RuntimeError):
            _refresh = asyncio.get_running_loop().create_task(_reload(store))
    return _stored


async def save_instance_credential(credential: str) -> None:
    """Store *credential* encrypted, replacing the earlier one, and use it from now on."""
    store = _store
    if store is None:
        raise RuntimeError("credential_store_not_configured")
    await asyncio.to_thread(store.save, credential)
    _remember(credential)


async def forget_instance_credential() -> bool:
    """Remove the stored credential. ``True`` when one was removed."""
    store = _store
    if store is None:
        return False
    removed = await asyncio.to_thread(store.delete)
    _remember(None)
    return removed


def control_plane_bearer(environ: Mapping[str, str] | None = None) -> str | None:
    """The bearer for Control Plane calls, or ``None`` when none is configured.

    An override that is set but isn't a credential is a mistake: it never falls back.
    """
    env = os.environ if environ is None else environ
    override = env.get(INSTANCE_CREDENTIAL_ENV, "").strip()
    if override:
        if INSTANCE_CREDENTIAL.fullmatch(override):
            return override
        _logger.warning("%s is set but isn't a Zof instance credential", INSTANCE_CREDENTIAL_ENV)
        return None
    return stored_instance_credential() or env.get(CONTROL_PLANE_TOKEN_ENV, "").strip() or None
