"""This server's own Zof Control Plane credential (``zni_…``), kept server-side only.

The Control Plane issues one credential per Neutral server. Neutral sends it as the bearer
of every ``/internal/neutral`` call. It is resolved in this order:

1. ``ZOF_CONTROL_PLANE_INSTANCE_CREDENTIAL``, when an operator sets it.
2. The stored copy: one server-level row, encrypted with the credential store's cipher.
3. The shared ``ZOF_CONTROL_PLANE_TOKEN``, kept for the hosted server until it is retired.

The plaintext lives only in this process's memory. It is never logged, put in an error,
sent to the browser, or forwarded to a host, runner, harness or sandbox
(see :func:`zof_neutral.util.env_credentials.is_server_only_credential`). At startup
:func:`take_env_credentials` moves both variables out of the environment, so no child
process the server starts can inherit them.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass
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
    SERVER_ONLY_CREDENTIAL_ENV_VARS,
    is_server_only_credential,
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


class UnreadableInstanceCredential(Exception):
    """A credential row is stored but can't be decrypted or isn't a credential."""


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

    def read(self) -> str | None:
        """The stored credential, or ``None`` when no row is stored.

        Raises :class:`UnreadableInstanceCredential` when a row is stored but can't be
        decrypted (the cipher returns ``None`` or raises ``ValueError``) or isn't a
        credential. Storage and cipher outages propagate as they are.
        """
        with self._session("load") as session:
            row = session.get(SqlConnection, _KEY)
            secret_enc = row.secret_enc if row is not None else None
        if secret_enc is None:
            return None
        try:
            # A ValueError here is about this row (another backend or key), not an outage.
            plaintext = self._cipher.decrypt(secret_enc, context=_enc_context(*_KEY))
            value = json.loads(plaintext).get("credential") if plaintext else None
        except (ValueError, AttributeError):
            value = None
        if not isinstance(value, str) or not INSTANCE_CREDENTIAL.fullmatch(value):
            _logger.warning("The stored Zof instance credential can't be read; store it again")
            raise UnreadableInstanceCredential
        return value

    def load(self) -> str | None:
        """The stored credential, or ``None`` when none is stored or it can't be read."""
        try:
            return self.read()
        except UnreadableInstanceCredential:
            return None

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


@dataclass(frozen=True)
class _Stored:
    """What the stored row says. ``problem`` is a reason code when a row may exist but no
    credential can be used from it: the bearer then fails closed, never the shared token."""

    credential: str | None
    problem: str | None = None


_ABSENT: Final = _Stored(None)
_UNREADABLE: Final = _Stored(None, "instance_credential_unreadable")
_READ_FAILED: Final = _Stored(None, "instance_credential_read_failed")

_store: InstanceCredentialStore | None = None
_state: _Stored = _ABSENT
#: The database to look for a stored row in when no cipher is set up, so there is no store.
#: ``None`` when nobody knows whether there is one.
_absent_in: str | None = None
_loaded_at: float | None = None
_generation = 0
_reading: asyncio.Task[None] | None = None
#: The Control Plane variables as the environment held them at startup; ``None`` until
#: :func:`take_env_credentials` runs, when the bearer still reads ``os.environ``.
_taken_env: dict[str, str] | None = None


def take_env_credentials(environ: MutableMapping[str, str] | None = None) -> None:
    """Move the Control Plane bearers out of the environment, into this module.

    The server calls this once at startup, before it starts any child process. The override
    and the shared token stay readable here for :func:`control_plane_bearer`; they and every
    other ``zni_`` value are removed from the environment, so git, MCP servers, tools, the
    local daemon and any other child the server starts can't inherit them. A second call keeps
    the values the first one took unless the environment holds new ones.
    """
    global _taken_env
    env = os.environ if environ is None else environ
    taken = dict(_taken_env or {})
    taken.update({name: env[name] for name in SERVER_ONLY_CREDENTIAL_ENV_VARS if name in env})
    _taken_env = taken
    for name in [name for name, value in env.items() if is_server_only_credential(name, value)]:
        del env[name]


def configure(store: InstanceCredentialStore | None) -> None:
    """Use *store* for this process and read it once now (a startup read)."""
    global _store, _reading, _absent_in
    _store, _reading, _absent_in = store, None, None
    _remember(_ABSENT)
    if store is not None:
        _remember(_read_now(store) or _READ_FAILED)


def configure_from(db_uri: str) -> None:
    """Use the store in *db_uri*. With no cipher set up, only remember where a row would be; a
    cipher that is set up wrongly stays unknown, so it never reads as "never connected"."""
    global _absent_in
    try:
        cipher = build_secret_cipher()
    except ValueError as error:
        _logger.error("The Zof instance credential store is off: %s", error)
        configure(None)
        return
    configure(InstanceCredentialStore(db_uri, cipher) if cipher is not None else None)
    if cipher is None:
        _absent_in = db_uri


def _row_absent(db_uri: str) -> bool:
    """Whether no credential row is stored; needs no cipher."""
    sessions = make_named_managed_session_maker(
        get_or_create_engine(db_uri), query_name_prefix="zof_neutral.instance_credential"
    )
    with sessions("exists") as session:
        return session.get(SqlConnection, _KEY) is None


def _remember(state: _Stored) -> None:
    global _state, _loaded_at, _generation
    _state, _loaded_at, _generation = state, time.monotonic(), _generation + 1


def _read_now(store: InstanceCredentialStore) -> _Stored | None:
    """The row as read now, or ``None`` when the read itself failed (it may be transient)."""
    try:
        credential = store.read()
    except UnreadableInstanceCredential:
        return _UNREADABLE
    except Exception as error:  # noqa: BLE001 — storage and cipher errors never carry the value
        _logger.warning(
            "Couldn't read the stored Zof instance credential (%s); keeping the last read",
            type(error).__name__,
        )
        return None
    return _ABSENT if credential is None else _Stored(credential)


async def _reread(store: InstanceCredentialStore) -> None:
    global _loaded_at
    started = _generation
    state = await asyncio.to_thread(_read_now, store)
    # A save or removal in this process while the read ran is newer: keep it.
    if store is not _store or started != _generation:
        return
    if state is None and _state is _ABSENT:
        # "Absent" falls back to the shared token: a failed read can't confirm it.
        _remember(_READ_FAILED)
    elif state is None:
        _loaded_at = time.monotonic()  # keep the last good read; try again after the TTL
    else:
        _remember(state)


async def _current() -> _Stored:
    """The stored row, reread first when the last read is older than a minute, so a
    rotation or removal by another server process applies on the next call. Concurrent
    callers share one read."""
    global _reading
    store = _store
    if store is None:
        return _ABSENT
    if _loaded_at is None or time.monotonic() - _loaded_at >= _REFRESH_SECONDS:
        loop = asyncio.get_running_loop()
        if _reading is None or _reading.done() or _reading.get_loop() is not loop:
            _reading = loop.create_task(_reread(store))
        await asyncio.shield(_reading)
    return _state


async def save_instance_credential(credential: str) -> None:
    """Store *credential* encrypted, replacing the earlier one, and use it from now on."""
    store = _store
    if store is None:
        raise RuntimeError("credential_store_not_configured")
    await asyncio.to_thread(store.save, credential)
    _remember(_Stored(credential))


async def forget_instance_credential() -> bool:
    """Remove the stored credential. ``True`` when one was removed."""
    store = _store
    if store is None:
        return False
    removed = await asyncio.to_thread(store.delete)
    _remember(_ABSENT)
    return removed


def _env(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    if environ is not None:
        return environ
    return _taken_env if _taken_env is not None else os.environ


def enrollment_blocker(environ: Mapping[str, str] | None = None) -> str | None:
    """Why this server can't enroll for its own credential, or ``None`` when it can.

    Only a server with nothing configured enrolls: a broken override or stored row is fixed,
    never replaced by a second instance.
    """
    if _env(environ).get(INSTANCE_CREDENTIAL_ENV, "").strip():
        return "instance_credential_override_invalid"
    if _store is None:
        return "credential_store_not_configured"
    return _state.problem


def has_instance_credential(environ: Mapping[str, str] | None = None) -> bool:
    """Whether this server holds a usable ``zni_`` credential now, from the override or the last
    stored read. The shared token doesn't count: the Control Plane mints it no workspace tokens."""
    override = _env(environ).get(INSTANCE_CREDENTIAL_ENV, "").strip()
    if override:
        return INSTANCE_CREDENTIAL.fullmatch(override) is not None
    return _state.credential is not None


async def never_connected(environ: Mapping[str, str] | None = None) -> bool:
    """Whether nothing was ever set or saved here, rather than set and unusable."""
    env = _env(environ)
    if any(env.get(name, "").strip() for name in SERVER_ONLY_CREDENTIAL_ENV_VARS):
        return False
    if _store is not None:
        return await _current() == _ABSENT
    if _absent_in is None:
        return False
    try:
        return await asyncio.to_thread(_row_absent, _absent_in)
    except Exception as error:  # noqa: BLE001 - not known to be absent, so not "never connected"
        _logger.warning(
            "Couldn't look for a stored Zof instance credential (%s)", type(error).__name__
        )
        return False


async def control_plane_bearer(environ: Mapping[str, str] | None = None) -> str | None:
    """The bearer for Control Plane calls, or ``None`` when none is configured.

    An override that is set but isn't a credential, or a stored row that can't be read, is
    a mistake: it never falls back. Only a confirmed absent row falls back to the shared token.
    """
    env = _env(environ)
    override = env.get(INSTANCE_CREDENTIAL_ENV, "").strip()
    if override:
        if INSTANCE_CREDENTIAL.fullmatch(override):
            return override
        _logger.warning(
            "%s is set but isn't a Zof instance credential (instance_credential_override_invalid)",
            INSTANCE_CREDENTIAL_ENV,
        )
        return None
    stored = await _current()
    if stored.credential is not None:
        return stored.credential
    if stored.problem is not None:
        _logger.warning("The Zof Control Plane bearer isn't configured (%s)", stored.problem)
        return None
    return env.get(CONTROL_PLANE_TOKEN_ENV, "").strip() or None
