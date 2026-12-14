"""Per-session model relay tokens for native harness launches, held only in runner memory."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Final

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.model_relay.client import ModelRelayClient, RelayCallError, RelayRegistration
from zof_neutral.model_relay.codes import RefusalCode, error_body
from zof_neutral.model_relay.forwarder import ModelRelayForwarder
from zof_neutral.model_relay.redact import RedactingFilter
from zof_neutral.onboarding.provider_config import (
    ModelRelayConfigError,
    ModelRelaySettings,
    load_model_relay_settings,
)

_logger = logging.getLogger(__name__)
_logger.addFilter(RedactingFilter())

# Harnesses that speak the OpenAI routes the relay serves; others are refused in harness wiring.
RELAY_HARNESSES: Final = frozenset({"codex-native", "opencode-native", "pi-native"})

_REMEDIES: Final[dict[RefusalCode, str]] = {
    RefusalCode.MODEL_RELAY_UNAVAILABLE: (
        "The model relay is not reachable (model_relay_unavailable). "
        "Start the model relay on this host, then retry."
    ),
    RefusalCode.MODEL_RELAY_MISCONFIGURED: (
        "The model relay settings are invalid (model_relay_misconfigured). Fix the runner's "
        "model_relay block or this harness's inference binding, then retry."
    ),
}


class ModelRelayLaunchRefused(ZofNeutralError):
    """No harness starts without a relay token while the relay is on."""

    def __init__(self, relay_code: RefusalCode) -> None:
        message = _REMEDIES.get(relay_code) or (
            f"The model relay refused this session ({relay_code.value}). "
            + error_body(relay_code)["error"]["message"]
        )
        # HARNESS_NOT_CONFIGURED shows the message as is, so the user sees what to do.
        super().__init__(message, code=ErrorCode.HARNESS_NOT_CONFIGURED)
        self.relay_code = relay_code


@dataclass(frozen=True)
class RelayLaunch:
    """What one launch needs to reach the relay; the token goes only into that harness's env."""

    token: str = field(repr=False)
    base_url: str
    models: tuple[str, ...]

    def harness_env(self, key_env_name: str) -> dict[str, str]:
        return {key_env_name: self.token}


@dataclass
class _SessionLock:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    users: int = 0


@dataclass(frozen=True)
class _Registered:
    harness: str
    requested: tuple[str, ...]
    registration: RelayRegistration


class ModelRelaySessions:
    """One per runner: the forwarder plus each session's registration, cached until revoked."""

    def __init__(
        self, settings: ModelRelaySettings, *, client: ModelRelayClient | None = None
    ) -> None:
        self.settings = settings
        self._client = client or ModelRelayClient(settings.control_socket, settings.data_socket)
        self._forwarder = ModelRelayForwarder(settings.data_socket)
        self._registered: dict[str, _Registered] = {}
        self._locks: dict[str, _SessionLock] = {}

    @property
    def base_url(self) -> str:
        return self._forwarder.base_url

    async def start(self) -> None:
        await self._forwarder.start()

    async def close(self) -> None:
        await asyncio.gather(*(self.revoke(session_id) for session_id in list(self._registered)))
        await self._forwarder.close()

    @contextlib.asynccontextmanager
    async def _session_lock(self, session_id: str) -> AsyncIterator[None]:
        # Counted, so the entry is dropped only once no holder or waiter is left.
        entry = self._locks.setdefault(session_id, _SessionLock())
        entry.users += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.users -= 1
            if entry.users == 0:
                self._locks.pop(session_id, None)

    async def ensure(self, session_id: str, harness: str, models: tuple[str, ...]) -> RelayLaunch:
        """Preflight, then reuse the session's live token or register a new one."""
        async with self._session_lock(session_id):
            try:
                if not await self._client.health():
                    raise RelayCallError(RefusalCode.MODEL_RELAY_UNAVAILABLE)
                cached = self._registered.get(session_id)
                # A relay restart forgets tokens, so reuse only one the relay still knows.
                if (
                    cached is not None
                    and cached.harness == harness
                    and cached.requested == models
                    and await self._client.token_is_live(cached.registration.token)
                ):
                    registration = cached.registration
                else:
                    registration = await self._client.register(session_id, harness, models)
            except RelayCallError as error:
                raise ModelRelayLaunchRefused(error.code) from None
            self._registered[session_id] = _Registered(harness, models, registration)
            return RelayLaunch(
                token=registration.token, base_url=self.base_url, models=registration.models
            )

    async def revoke(self, session_id: str) -> None:
        """Forgets and revokes the session; a relay that is down is logged, never raised."""
        async with self._session_lock(session_id):
            self._registered.pop(session_id, None)
            await _revoke_logged(self._client, session_id)


async def _revoke_logged(client: ModelRelayClient, session_id: str) -> None:
    try:
        await client.revoke(session_id)
    except RelayCallError as error:
        _logger.warning(
            "model relay revoke failed for session %s: %s",
            session_id,
            error.code.value,
            extra={"session_id": session_id},
        )


_sessions: ModelRelaySessions | None = None
_sessions_lock: asyncio.Lock | None = None
# Set once a block (valid or not) is seen, so session ends on relay-less runners read nothing.
_relay_seen = False


async def _settings() -> ModelRelaySettings | None:
    global _relay_seen
    try:
        settings = await asyncio.to_thread(load_model_relay_settings)
    except ModelRelayConfigError:
        _relay_seen = True
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED) from None
    if settings is not None:
        _relay_seen = True
    return settings


async def model_relay_may_be_on() -> bool:
    """True when the relay is on or its settings can't be read, so callers fail closed."""
    try:
        return await _settings() is not None
    except ModelRelayLaunchRefused:
        return True


async def _sessions_for(settings: ModelRelaySettings) -> ModelRelaySessions:
    """The runner's relay state for *settings*, started on first use or after a config change."""
    global _sessions, _sessions_lock
    if _sessions_lock is None:
        _sessions_lock = asyncio.Lock()
    async with _sessions_lock:
        if _sessions is not None and _sessions.settings == settings:
            return _sessions
        previous, _sessions = _sessions, None
        if previous is not None:
            await previous.close()
        started = ModelRelaySessions(settings)
        try:
            await started.start()
        except OSError:
            raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_UNAVAILABLE) from None
        _sessions = started
        return started


def _requested_models(harness: str) -> tuple[str, ...]:
    """The binding's model list (or its default model); the relay narrows it to its own list."""
    from zof_neutral.inference_config import binding_for_harness, load_runtime_inference_config

    try:
        binding = binding_for_harness(load_runtime_inference_config(), harness)
    except (ValueError, ZofNeutralError):
        binding = None
    if binding is None:
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED)
    if binding.model_allowlist is not None:
        models = binding.model_allowlist
    else:
        models = (binding.default_model,) if binding.default_model else ()
    if not models:
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED)
    return models


async def ensure_relay_token(session_id: str, harness: str) -> RelayLaunch | None:
    """Registers the session before its harness starts; ``None`` when the relay is off.

    :raises ModelRelayLaunchRefused: When the relay is on and the session cannot get a token.
    """
    if harness not in RELAY_HARNESSES:
        return None
    settings = await _settings()
    if settings is None:
        return None
    models = _requested_models(harness)
    sessions = await _sessions_for(settings)
    return await sessions.ensure(session_id, harness, models)


async def require_relay_launch(relay: RelayLaunch | None, harness: str) -> None:
    """Refuses reusing a launch that has no relay token once the relay is on."""
    if relay is None and harness in RELAY_HARNESSES and await _settings() is not None:
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED)


async def revoke_relay_session(session_id: str) -> None:
    """Revokes the session's token on delete, cleanup and idle reap; never raises."""
    if _sessions is not None:
        await _sessions.revoke(session_id)
        return
    if not _relay_seen:
        return
    # No launch registered here since the runner started, but an earlier runner may have.
    with contextlib.suppress(ModelRelayLaunchRefused):
        settings = await _settings()
        if settings is not None:
            await _revoke_logged(
                ModelRelayClient(settings.control_socket, settings.data_socket), session_id
            )


async def start_model_relay() -> None:
    """Runner lifespan: starts the forwarder when the ``model_relay`` block exists."""
    try:
        settings = await _settings()
        if settings is not None:
            await _sessions_for(settings)
    except ModelRelayLaunchRefused as refused:
        # Launches retry and refuse on their own; the runner itself keeps serving.
        _logger.warning("model relay not started: %s", refused.relay_code.value)


async def stop_model_relay() -> None:
    """Runner lifespan: revokes the sessions this runner registered and stops the forwarder."""
    global _sessions, _sessions_lock, _relay_seen
    sessions, _sessions, _sessions_lock, _relay_seen = _sessions, None, None, False
    if sessions is not None:
        await sessions.close()
