"""Runner-side client for the relay's control socket: health, register, revoke."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from urllib.parse import quote

import httpx

from zof_neutral.model_relay.codes import RefusalCode
from zof_neutral.model_relay.tokens import is_well_formed

DEFAULT_TIMEOUT_S: Final = 5.0
_BASE_URL: Final = "http://model-relay"
_MAX_ANSWER_BYTES: Final = 64 * 1024


class RelayCallError(Exception):
    """A relay call failed; ``code`` is the reason, never the token or a response body."""

    def __init__(self, code: RefusalCode) -> None:
        super().__init__(code.value)
        self.code = code


@dataclass(frozen=True)
class RelayRegistration:
    # repr=False keeps the token out of logs, tracebacks and debugger output.
    token: str = field(repr=False)
    models: tuple[str, ...]
    expires_at: int


def _refusal_code(response: httpx.Response) -> RefusalCode:
    """The relay's own refusal code when it sent one; anything else means a bad setup."""
    try:
        payload = json.loads(response.content[:_MAX_ANSWER_BYTES])
        code = payload["error"]["code"]
        return RefusalCode(code)
    except (ValueError, KeyError, TypeError):
        return RefusalCode.MODEL_RELAY_MISCONFIGURED


def _json_object(response: httpx.Response) -> dict[str, object]:
    try:
        payload = json.loads(response.content[:_MAX_ANSWER_BYTES])
    except ValueError:
        raise RelayCallError(RefusalCode.MODEL_RELAY_MISCONFIGURED) from None
    if not isinstance(payload, dict):
        raise RelayCallError(RefusalCode.MODEL_RELAY_MISCONFIGURED)
    return payload


class ModelRelayClient:
    """Opens a fresh connection per call, so a relay restart needs no reconnect logic."""

    def __init__(
        self, control_socket: Path, data_socket: Path, *, timeout_s: float = DEFAULT_TIMEOUT_S
    ) -> None:
        self._control_socket = control_socket
        self._data_socket = data_socket
        self._timeout_s = timeout_s

    async def _call(
        self,
        socket_path: Path,
        method: str,
        path: str,
        *,
        json_body: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        transport = httpx.AsyncHTTPTransport(uds=str(socket_path))
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url=_BASE_URL, timeout=self._timeout_s, trust_env=False
            ) as client:
                return await client.request(method, path, json=json_body, headers=headers)
        except httpx.HTTPError:
            raise RelayCallError(RefusalCode.MODEL_RELAY_UNAVAILABLE) from None

    async def health(self) -> bool:
        """Whether the relay is up and holds a usable credential."""
        response = await self._call(self._control_socket, "GET", "/health")
        if response.status_code != 200:
            raise RelayCallError(RefusalCode.MODEL_RELAY_UNAVAILABLE)
        return _json_object(response).get("ok") is True

    async def register(
        self, session_id: str, harness: str, models: tuple[str, ...]
    ) -> RelayRegistration:
        response = await self._call(
            self._control_socket,
            "POST",
            "/sessions",
            json_body={"session_id": session_id, "harness": harness, "models": list(models)},
        )
        if response.status_code != 200:
            code = _refusal_code(response)
            # A body the relay rejected means our request was wrong, which is a setup error.
            if code is RefusalCode.BODY_INVALID:
                code = RefusalCode.MODEL_RELAY_MISCONFIGURED
            raise RelayCallError(code)
        payload = _json_object(response)
        token, granted, expires_at = (
            payload.get("token"),
            payload.get("models"),
            payload.get("expires_at"),
        )
        if (
            not isinstance(token, str)
            or not is_well_formed(token)
            or not isinstance(granted, list)
            or not granted
            or not all(isinstance(model, str) for model in granted)
            or isinstance(expires_at, bool)
            or not isinstance(expires_at, int)
        ):
            raise RelayCallError(RefusalCode.MODEL_RELAY_MISCONFIGURED)
        return RelayRegistration(token=token, models=tuple(granted), expires_at=expires_at)

    async def revoke(self, session_id: str) -> None:
        """Revokes every token of the session; revoking an unknown session succeeds."""
        response = await self._call(
            self._control_socket, "DELETE", f"/sessions/{quote(session_id, safe='')}"
        )
        if response.status_code != 200:
            raise RelayCallError(_refusal_code(response))

    async def token_is_live(self, token: str) -> bool:
        """Asks the data socket whether the relay still knows the token (it forgets on restart)."""
        response = await self._call(
            self._data_socket, "GET", "/v1/models", headers={"Authorization": f"Bearer {token}"}
        )
        if response.status_code == 200:
            return True
        if response.status_code == 401:
            return False
        raise RelayCallError(_refusal_code(response))
