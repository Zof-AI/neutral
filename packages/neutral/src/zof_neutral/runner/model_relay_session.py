"""Per-session model relay tokens for native harness launches, held only in runner memory."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.model_relay.client import ModelRelayClient, RelayCallError, RelayRegistration
from zof_neutral.model_relay.codes import RefusalCode, error_body
from zof_neutral.model_relay.core import TITLE_SESSION_MARK
from zof_neutral.model_relay.forwarder import ModelRelayForwarder
from zof_neutral.model_relay.redact import RedactingFilter
from zof_neutral.onboarding.provider_config import (
    ConfigFileUnreadableError,
    ModelRelayConfigError,
    ModelRelaySettings,
    load_model_relay_settings,
)

if TYPE_CHECKING:
    from zof_neutral.onboarding.provider_config import ProviderEntry

_logger = logging.getLogger(__name__)
_logger.addFilter(RedactingFilter())

# Each title call registers under its own id, so revoking one never ends another's token.
_title_calls = itertools.count(1)

# Harnesses that speak the OpenAI routes the relay serves; others are refused in harness wiring.
RELAY_HARNESSES: Final = frozenset({"codex-native", "opencode-native", "pi-native"})

# Names hosts and self-hosters use for a model credential; none reaches a harness while the
# relay is on, even when an operator passes it through on purpose.
HOST_MODEL_CREDENTIAL_ENV_NAMES: Final = frozenset(
    {
        "ZOF_HOST_MODEL_TOKEN",
        "AZURE_OPENAI_API_KEY",
        "AZURE_OPENAI_AD_TOKEN",
        "AZURE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "DATABRICKS_TOKEN",
        "DATABRICKS_BEARER",
        "DATABRICKS_CLIENT_SECRET",
        "DATABRICKS_CODEX_TOKEN",
    }
)

# One sentence per refusal: the start-failure card's headline and the start of its message.
_REMEDIES: Final[dict[RefusalCode, str]] = {
    RefusalCode.MODEL_RELAY_UNAVAILABLE: (
        "Neutral's model relay isn't running on this host; start it, then retry."
    ),
    RefusalCode.MODEL_RELAY_MISCONFIGURED: (
        "Neutral's model relay settings on this host are invalid; fix the model_relay "
        "block or this harness's inference binding, then retry."
    ),
    RefusalCode.MODEL_RELAY_UNSUPPORTED_HARNESS: (
        "This harness can't run while Neutral's model relay is on; use Codex, OpenCode "
        "or Pi on this host."
    ),
}

_UNREADABLE_CONFIG_TITLE: Final = (
    "Neutral can't read config.yaml on this host; fix it, then retry."
)


class ModelRelayLaunchRefused(ZofNeutralError):
    """No harness starts without a relay token while the relay is on."""

    def __init__(self, relay_code: RefusalCode, detail: str | None = None) -> None:
        # The start-failure card's headline; a broken config.yaml's detail stays in the body.
        self.title: str | None = (
            _UNREADABLE_CONFIG_TITLE if detail is not None else _REMEDIES.get(relay_code)
        )
        if detail is not None:
            message = detail
        elif self.title is not None:
            message = f"{self.title} ({relay_code.value})."
        else:
            message = (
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
    except ModelRelayConfigError as error:
        _relay_seen = True
        # A broken file says where it broke, with no relay wording: it may hold no relay at all.
        detail = str(error) if isinstance(error, ConfigFileUnreadableError) else None
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED, detail) from None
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


def relay_provider(harness: str, auth: object = None) -> ProviderEntry:
    """The harness's bound provider, which must be a relay provider while the relay is on.

    A provider with its own key, auth command or URL (local or pushed) could reach a model
    around the relay, so it refuses the launch instead.

    :raises ModelRelayLaunchRefused: With ``model_relay_misconfigured`` for any other binding.
    """
    from zof_neutral.models.inference_config import (
        load_runtime_inference_config,
        resolve_bound_provider,
    )
    from zof_neutral.onboarding.provider_config import OPENAI_FAMILY

    try:
        entry = resolve_bound_provider(load_runtime_inference_config(), harness, auth)
    except (ValueError, ZofNeutralError):
        entry = None
    if entry is None or not entry.relay or OPENAI_FAMILY not in entry.families:
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED)
    return entry


def relay_model(harness: str, model: str | None) -> str:
    """The model a relay launch pins: the pick, else the binding's default."""
    from zof_neutral.models.inference_config import (
        load_runtime_inference_config,
        require_binding_model,
        resolve_bound_model,
    )

    config = load_runtime_inference_config()
    selected = resolve_bound_model(config, harness, model)
    if not selected:
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED)
    # The relay registers only the binding's models; refuse the rest here, not upstream.
    require_binding_model(config, harness, selected)
    return selected


def relay_credential_env_names() -> frozenset[str]:
    """Env names that may hold a model credential, to keep out of every relay harness."""
    from zof_neutral.models.inference_config import load_runtime_inference_config
    from zof_neutral.onboarding.provider_config import _load_config, provider_credential_env_vars
    from zof_neutral.util.env_credentials import zof_neutral_prefixed_env_name

    names = set(HOST_MODEL_CREDENTIAL_ENV_NAMES)
    names.update(zof_neutral_prefixed_env_name(name) for name in HOST_MODEL_CREDENTIAL_ENV_NAMES)
    for config in (_load_config, load_runtime_inference_config):
        try:
            names.update(provider_credential_env_vars(config(), include_dollar_key_refs=True))
        except (ValueError, ZofNeutralError):
            continue
    return frozenset(names)


def relay_launch_preflight(harness: str) -> tuple[str, ...]:
    """The models a relay launch registers, after the checks launch and readiness share.

    :raises ModelRelayLaunchRefused: ``model_relay_misconfigured`` when the binding is missing,
        isn't a relay provider, or names no model.
    """
    from zof_neutral.models.inference_config import (
        binding_for_harness,
        load_runtime_inference_config,
    )

    relay_provider(harness)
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


async def relay_model_options(harness: str) -> list[dict[str, object]] | None:
    """The picker rows while the relay is on: the binding's models, default first.

    Read from config only, so no harness process or network call runs outside the relay.

    :returns: ``None`` when the relay is off.
    :raises ModelRelayLaunchRefused: For a harness the relay can't serve, or a binding or
        config a launch would refuse.
    """
    from zof_neutral.models.inference_config import normalize_inference_harness

    harness = normalize_inference_harness(harness)
    if await _settings() is None:
        return None
    if harness not in RELAY_HARNESSES:
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_UNSUPPORTED_HARNESS)
    return await asyncio.to_thread(_relay_model_rows, harness)


def _relay_model_rows(harness: str) -> list[dict[str, object]]:
    from zof_neutral.models.binding_model_options import binding_model_rows
    from zof_neutral.models.inference_config import binding_models, load_runtime_inference_config

    relay_launch_preflight(harness)
    try:
        models = binding_models(load_runtime_inference_config(), harness)
    except (ValueError, ZofNeutralError):
        models = None
    if not models:
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED)
    return binding_model_rows(harness, models)


async def ensure_relay_token(session_id: str, harness: str) -> RelayLaunch | None:
    """Registers the session before its harness starts; ``None`` when the relay is off.

    :raises ModelRelayLaunchRefused: When the relay is on and the session cannot get a token.
    """
    if harness not in RELAY_HARNESSES:
        return None
    settings = await _settings()
    if settings is None:
        return None
    models = relay_launch_preflight(harness)
    sessions = await _sessions_for(settings)
    return await sessions.ensure(session_id, harness, models)


@contextlib.asynccontextmanager
async def relay_title_launch(session_id: str, harness: str) -> AsyncIterator[RelayLaunch]:
    """A registration for one title call under ``<session>:title:<n>``, revoked when it ends.

    :raises ModelRelayLaunchRefused: When the relay is off or down, or refuses the binding's
        default model.
    """
    from zof_neutral.models.inference_config import normalize_inference_harness

    harness = normalize_inference_harness(harness)
    settings = await _settings()
    if settings is None or harness not in RELAY_HARNESSES:
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED)
    relay_provider(harness)
    try:
        model = relay_model(harness, None)
    except ModelRelayLaunchRefused:
        raise
    except (ValueError, ZofNeutralError):
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_MISCONFIGURED) from None
    sessions = await _sessions_for(settings)
    title_session = f"{session_id}{TITLE_SESSION_MARK}{next(_title_calls)}"
    try:
        yield await sessions.ensure(title_session, harness, (model,))
    finally:
        await sessions.revoke(title_session)


async def require_relay_harness(harness: str) -> bool:
    """Whether the relay is on; refuses every harness it cannot serve while it is.

    :raises ModelRelayLaunchRefused: ``model_relay_unsupported_harness`` for a harness outside
        :data:`RELAY_HARNESSES`, or ``model_relay_misconfigured`` when the settings are unreadable.
    """
    from zof_neutral.models.inference_config import normalize_inference_harness

    if await _settings() is None:
        return False
    if normalize_inference_harness(harness) not in RELAY_HARNESSES:
        raise ModelRelayLaunchRefused(RefusalCode.MODEL_RELAY_UNSUPPORTED_HARNESS)
    return True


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
