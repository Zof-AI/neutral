"""Where the relay gets the real model credential: IMDS, its own env, or a watched file."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Final, Protocol

import httpx

from zof_neutral.inner.credential_lifecycle import (
    CredentialLifecycle,
    CredentialUnavailableError,
    _authoritative_expiry,
)
from zof_neutral.model_relay.config import (
    CredentialConfig,
    EnvCredentialConfig,
    FileCredentialConfig,
    ImdsCredentialConfig,
)

logger = logging.getLogger(__name__)

IMDS_TOKEN_URL: Final = "http://169.254.169.254/metadata/identity/oauth2/token"
IMDS_API_VERSION: Final = "2018-02-01"
MAX_CACHE_AGE_S: Final = 3600.0
REFRESH_SKEW_S: Final = 300.0
MIN_REFRESH_INTERVAL_S: Final = 2.0
BACKOFF_BASE_S: Final = 2.0
BACKOFF_MAX_S: Final = 30.0
# Near-expiry means 503: a call must not start with a credential that may lapse mid-stream.
MIN_REMAINING_S: Final = 60.0

_IMDS_TIMEOUT_S: Final = 10.0
_MAX_FILE_BYTES: Final = 64 * 1024
_TOKEN_RE: Final = re.compile(r"[\x21-\x7e]+\Z")

type FileSignature = tuple[int, int, int, int, int] | None


def _unavailable() -> CredentialUnavailableError:
    return CredentialUnavailableError("the relay's model credential is unavailable")


def _checked(value: str) -> str:
    # A header value must be one printable token; anything else would be refused upstream anyway.
    stripped = value.strip()
    if _TOKEN_RE.fullmatch(stripped) is None:
        raise _unavailable()
    return stripped


class CredentialSource(Protocol):
    name: str

    async def fetch(self) -> str: ...

    def changed(self) -> bool: ...

    async def close(self) -> None: ...


class ImdsSource:
    """Managed-identity token from the VM's instance metadata service."""

    name = "imds"

    def __init__(self, resource: str) -> None:
        self._resource = resource
        self._client: httpx.AsyncClient | None = None

    async def fetch(self) -> str:
        if self._client is None:
            # trust_env=False: a proxy env var must never see a metadata request.
            self._client = httpx.AsyncClient(timeout=_IMDS_TIMEOUT_S, trust_env=False)
        try:
            response = await self._client.get(
                IMDS_TOKEN_URL,
                params={"api-version": IMDS_API_VERSION, "resource": self._resource},
                headers={"Metadata": "true"},
            )
            payload = response.json() if response.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            raise _unavailable() from None
        token = payload.get("access_token") if isinstance(payload, dict) else None
        if not isinstance(token, str):
            raise _unavailable()
        return _checked(token)

    def changed(self) -> bool:
        return False

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None


class EnvSource:
    """A key in the relay's own environment (for example from systemd ``LoadCredential=``)."""

    name = "env"

    def __init__(self, key: str, *, environ: Mapping[str, str] | None = None) -> None:
        self._key = key
        self._environ = os.environ if environ is None else environ

    async def fetch(self) -> str:
        value = self._environ.get(self._key)
        if value is None:
            raise _unavailable()
        return _checked(value)

    def changed(self) -> bool:
        return False

    async def close(self) -> None:
        return None


class FileSource:
    """A key file re-read when its directory or the file changes, so atomic renames are seen."""

    name = "file"

    def __init__(self, path: Path) -> None:
        self._path = path
        self._loaded: FileSignature = None

    def _signature(self) -> FileSignature:
        try:
            directory = os.stat(self._path.parent)
            file = os.stat(self._path)
        except OSError:
            return None
        return (
            directory.st_ino,
            directory.st_mtime_ns,
            file.st_ino,
            file.st_mtime_ns,
            file.st_size,
        )

    async def fetch(self) -> str:
        # Take the signature first so a change during the read is caught on the next check.
        signature = self._signature()
        try:
            with self._path.open("rb") as handle:
                data = handle.read(_MAX_FILE_BYTES + 1)
        except OSError:
            raise _unavailable() from None
        if len(data) > _MAX_FILE_BYTES:
            raise _unavailable()
        try:
            value = _checked(data.decode("utf-8"))
        except UnicodeDecodeError:
            raise _unavailable() from None
        self._loaded = signature
        return value

    def changed(self) -> bool:
        return self._signature() != self._loaded

    async def close(self) -> None:
        return None


def build_source(config: CredentialConfig) -> CredentialSource:
    match config:
        case ImdsCredentialConfig(resource=resource):
            return ImdsSource(resource)
        case EnvCredentialConfig(name=name):
            return EnvSource(name)
        case FileCredentialConfig(path=path):
            return FileSource(path)


class RelayCredential:
    """The relay's view of its credential: never raises at start, refuses near-expiry tokens."""

    def __init__(
        self,
        source: CredentialSource,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._source = source
        self._clock = clock
        self._sleep = sleep
        self._lifecycle = CredentialLifecycle(
            helper=source.fetch,
            auth_required=_unavailable,
            max_cache_age_s=MAX_CACHE_AGE_S,
            refresh_skew_s=REFRESH_SKEW_S,
            min_refresh_interval_s=MIN_REFRESH_INTERVAL_S,
            backoff_base_s=BACKOFF_BASE_S,
            backoff_max_s=BACKOFF_MAX_S,
            clock=clock,
            sleep=sleep,
        )
        self._started = False
        self._closed = False
        self._start_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Try once now; if the source is down, keep retrying in the background with backoff."""
        if await self._try_start():
            return
        self._start_task = asyncio.create_task(self._retry_start())

    async def _try_start(self) -> bool:
        try:
            await self._lifecycle.start()
        except CredentialUnavailableError:
            logger.warning("relay credential source %s is unavailable", self._source.name)
            return False
        self._started = True
        return True

    async def _retry_start(self) -> None:
        delay = BACKOFF_BASE_S
        while not self._closed:
            await self._sleep(delay)
            if self._closed or await self._try_start():
                return
            delay = min(delay * 2, BACKOFF_MAX_S)

    async def current(self) -> str:
        """Return a credential with at least ``MIN_REMAINING_S`` left, or raise."""
        if not self._started or self._closed:
            raise _unavailable()
        if self._source.changed():
            self._lifecycle.invalidate_after_unauthorized()
        token = await self._lifecycle.token_for_request()
        now = self._clock()
        try:
            expires_at = _authoritative_expiry(token, now=now, max_cache_age_s=MAX_CACHE_AGE_S)
        except ValueError:
            raise _unavailable() from None
        if expires_at - now < MIN_REMAINING_S:
            raise _unavailable()
        return token

    async def is_ready(self) -> bool:
        try:
            await self.current()
        except CredentialUnavailableError:
            return False
        return True

    def invalidate_after_unauthorized(self) -> None:
        if self._started:
            self._lifecycle.invalidate_after_unauthorized()

    async def close(self) -> None:
        self._closed = True
        task, self._start_task = self._start_task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self._lifecycle.close()
        await self._source.close()
