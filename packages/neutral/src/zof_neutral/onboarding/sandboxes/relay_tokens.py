"""A sandbox's relay providers reach this server's model relay through its credential proxy."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any, Final, TypeVar

from zof_neutral.inner.local_credential_proxy import Upstream
from zof_neutral.model_relay.client import ModelRelayClient
from zof_neutral.model_relay.redact import RedactingFilter

if TYPE_CHECKING:
    from zof_neutral.onboarding.provider_config import ModelRelaySettings

_logger = logging.getLogger(__name__)
_logger.addFilter(RedactingFilter())

# The relay logs this as the harness; the box may run any of its harnesses on the one token.
RELAY_HARNESS_LABEL: Final = "sandbox"
# Never resolved: requests go over the relay's data socket.
RELAY_ORIGIN: Final = "http://model-relay/v1"
_SYNC_TIMEOUT_S: Final = 10.0

_T = TypeVar("_T")


def _run_sync(call: Callable[[], Coroutine[Any, Any, _T]]) -> _T:
    """Run *call* on its own loop in its own thread, so any caller (loop or not) can wait."""
    result: list[_T] = []
    errors: list[BaseException] = []

    def run() -> None:
        try:
            result.append(asyncio.run(call()))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(_SYNC_TIMEOUT_S)
    if errors:
        raise errors[0]
    if not result:
        raise TimeoutError("the model relay did not answer in time")
    return result[0]


def relay_is_ready(settings: ModelRelaySettings) -> bool:
    """Whether this server's model relay is up and holds its credential; never raises."""
    client = ModelRelayClient(settings.control_socket, settings.data_socket)
    try:
        return _run_sync(client.health)
    except Exception:
        return False


def relay_models(host_config: Mapping[str, object], provider: str) -> tuple[str, ...]:
    """Every model the config names for *provider*; the relay narrows it to its own list."""
    models: list[str] = []
    providers = host_config.get("providers")
    raw = providers.get(provider) if isinstance(providers, Mapping) else None
    family = raw.get("openai") if isinstance(raw, Mapping) else None
    declared = family.get("models") if isinstance(family, Mapping) else None
    if isinstance(declared, Mapping):
        models.extend(str(value) for value in declared.values() if value)
    inference = host_config.get("inference")
    harnesses = inference.get("harnesses") if isinstance(inference, Mapping) else None
    for binding in (harnesses or {}).values() if isinstance(harnesses, Mapping) else ():
        if not isinstance(binding, Mapping) or binding.get("provider") != provider:
            continue
        allowlist = binding.get("model_allowlist")
        if isinstance(allowlist, list):
            models.extend(str(model) for model in allowlist if model)
        if binding.get("default_model"):
            models.append(str(binding["default_model"]))
    return tuple(dict.fromkeys(models))


class RelayTokensClosedError(Exception):
    """The sandbox's relay session was revoked; the proxy answers 503 and never re-registers."""


class RelayTokens:
    """One relay registration per sandbox, kept in this server and renewed when the relay
    forgets it (restart or idle expiry). The box never sees it."""

    def __init__(
        self,
        settings: ModelRelaySettings,
        session_id: str,
        models: tuple[str, ...],
        *,
        client: ModelRelayClient | None = None,
    ) -> None:
        self._client = client or ModelRelayClient(settings.control_socket, settings.data_socket)
        self._session_id = session_id
        self._models = models
        self._token: str | None = None
        self._closed = False
        # Created on the proxy's loop at first use; a lock binds to the loop it first waits on.
        self._lock: asyncio.Lock | None = None

    async def __call__(self) -> str:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._closed:
                raise RelayTokensClosedError
            token = self._token
            if token is not None and await self._client.token_is_live(token):
                return token
            # A new registration revokes the old token, so only one request makes it.
            registration = await self._client.register(
                self._session_id, RELAY_HARNESS_LABEL, self._models
            )
            if self._closed:
                # Revoked while registering: end the session again, so the new token dies too.
                self._revoke_in_background()
                raise RelayTokensClosedError
            self._token = registration.token
            return registration.token

    def revoke(self) -> None:
        """Ends the sandbox's relay session for good; a relay that is down is logged."""
        self._closed = True
        self._token = None
        self._revoke_in_background()

    def _revoke_in_background(self) -> None:
        def run() -> None:
            try:
                _run_sync(lambda: self._client.revoke(self._session_id))
            except Exception:
                _logger.warning(
                    "model relay revoke failed for sandbox session %s", self._session_id
                )

        threading.Thread(target=run, daemon=True).start()


def relay_upstream(name: str, settings: ModelRelaySettings, tokens: RelayTokens) -> Upstream:
    """The proxy route for a relay provider: the relay's data socket with the sandbox's token."""
    return Upstream(
        name=name,
        base_url=RELAY_ORIGIN,
        auth="bearer",
        secret=tokens,
        unix_socket=str(settings.data_socket),
    )


__all__ = [
    "RELAY_HARNESS_LABEL",
    "RelayTokens",
    "RelayTokensClosedError",
    "relay_is_ready",
    "relay_models",
    "relay_upstream",
]
