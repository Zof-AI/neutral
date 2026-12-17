"""Loopback TCP to the relay's data socket, so harnesses get a plain ``http://`` base URL."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
from typing import Final

from zof_neutral.model_relay.codes import RefusalCode, error_body, status_for
from zof_neutral.model_relay.redact import RedactingFilter

logger = logging.getLogger(__name__)
logger.addFilter(RedactingFilter())

LOOPBACK_HOST: Final = "127.0.0.1"
_CHUNK_BYTES: Final = 64 * 1024
_HEAD_TIMEOUT_S: Final = 5.0
# After the 503, read what the client still sends for a moment so closing doesn't reset it.
_DRAIN_TIMEOUT_S: Final = 1.0
_DRAIN_LIMIT: Final = 8 * 1024 * 1024


def unavailable_response() -> bytes:
    code = RefusalCode.MODEL_RELAY_UNAVAILABLE
    body = json.dumps(error_body(code)).encode()
    head = (
        f"HTTP/1.1 {status_for(code)} Service Unavailable\r\n"
        "content-type: application/json\r\n"
        f"content-length: {len(body)}\r\n"
        "connection: close\r\n\r\n"
    )
    return head.encode("ascii") + body


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while chunk := await reader.read(_CHUNK_BYTES):
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
    except (ConnectionError, OSError):
        pass


async def _discard(reader: asyncio.StreamReader) -> None:
    drained = 0
    while drained < _DRAIN_LIMIT and (chunk := await reader.read(_CHUNK_BYTES)):
        drained += len(chunk)


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    with contextlib.suppress(ConnectionError, OSError):
        await writer.wait_closed()


class ModelRelayForwarder:
    """Pipes bytes both ways and holds no secret: the harness sends its own relay token."""

    def __init__(self, data_socket: Path, *, host: str = LOOPBACK_HOST, port: int = 0) -> None:
        self._data_socket = data_socket
        self._host = host
        self._port = port
        self._server: asyncio.Server | None = None
        self._connections: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("forwarder is not started")
        return int(self._server.sockets[0].getsockname()[1])

    @property
    def base_url(self) -> str:
        return f"http://{self._host}:{self.port}/v1"

    @property
    def data_socket(self) -> Path:
        return self._data_socket

    async def start(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(self._accept, self._host, self._port)

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in list(self._connections):
            task.cancel()
        for task in list(self._connections):
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if server is not None:
            await server.wait_closed()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._connections.add(task)
        try:
            await self._handle(reader, writer)
        finally:
            if task is not None:
                self._connections.discard(task)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        # One relay connection per client connection, opened now, so a relay restart only
        # needs the client to reconnect.
        try:
            relay_reader, relay_writer = await asyncio.open_unix_connection(self._data_socket)
        except OSError:
            logger.warning("model relay data socket unreachable; answered 503")
            await self._refuse(reader, writer)
            return
        try:
            await asyncio.gather(_pipe(reader, relay_writer), _pipe(relay_reader, writer))
        finally:
            await _close(relay_writer)
            await _close(writer)

    async def _refuse(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            with contextlib.suppress(TimeoutError, asyncio.LimitOverrunError, ValueError):
                await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _HEAD_TIMEOUT_S)
            writer.write(unavailable_response())
            await writer.drain()
            if writer.can_write_eof():
                writer.write_eof()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(_discard(reader), _DRAIN_TIMEOUT_S)
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
            pass
        finally:
            await _close(writer)
