"""The in-process Codex harness hands a static provider key to Codex by env only.

Neutral's own ``printf %s <key>`` auth command (``HARNESS_CODEX_GATEWAY_AUTH_COMMAND``
for a key provider or an inline ``ApiKeyAuth``) must not reach Codex's config file
or the argv of any process, and Codex's tool shells must not inherit the key.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

import zof_neutral.inner.codex_executor as codex_executor
from zof_neutral.inner.codex_executor import (
    CODEX_PROVIDER_KEY_ENV,
    CodexExecutor,
    _CodexAppServerSession,
)

FAKE_KEY = "fake-provider-key-not-a-secret-5c2e80"


def _executor(base_url: str, cwd: Path, codex_path: str = "/usr/bin/codex") -> CodexExecutor:
    """The executor ``codex_harness`` builds for a static-key provider route."""
    return CodexExecutor(
        gateway=True,
        gateway_host="https://gateway.invalid",
        base_url_override=base_url,
        gateway_auth_command=f"printf %s {FAKE_KEY}",
        model="fake-model",
        cwd=str(cwd),
        codex_path=codex_path,
    )


def test_static_key_routes_through_env_key(tmp_path: Path) -> None:
    executor = _executor("http://127.0.0.1:9/v1", tmp_path)

    assert not any(FAKE_KEY in override for override in executor._codex_config_overrides)
    assert any(
        f'env_key="{CODEX_PROVIDER_KEY_ENV}"' in override
        for override in executor._codex_config_overrides
    )
    assert executor._env[CODEX_PROVIDER_KEY_ENV] == FAKE_KEY


def test_dynamic_auth_command_is_unchanged(tmp_path: Path) -> None:
    executor = CodexExecutor(
        gateway=True,
        gateway_host="https://gateway.invalid",
        base_url_override="http://127.0.0.1:9/v1",
        gateway_auth_command="credential-helper --print-token",
        model="fake-model",
        cwd=str(tmp_path),
        codex_path="/usr/bin/codex",
    )

    assert CODEX_PROVIDER_KEY_ENV not in executor._env
    assert any("credential-helper" in override for override in executor._codex_config_overrides)


class _StubResponses(BaseHTTPRequestHandler):
    seen: list[str | None] = []

    def do_POST(self) -> None:
        type(self).seen.append(self.headers.get("Authorization"))
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(400)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"error":{"message":"stub","type":"invalid_request_error"}}')

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture()
def stub_provider() -> Iterator[str]:
    _StubResponses.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StubResponses)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(
    shutil.which("codex") is None or not Path("/usr/bin/env").exists(),
    reason="requires the Codex CLI and /usr/bin/env",
)
async def test_real_codex_turn_keeps_the_key_out_of_files_argv_and_shells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stub_provider: str
) -> None:
    codex = shutil.which("codex")
    assert codex is not None
    # Every ``sh`` Codex starts by PATH, e.g. an auth helper, logs its argv.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    sh_log = tmp_path / "sh-argv.log"
    recorder = bin_dir / "sh"
    recorder.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> {sh_log}\nexec /bin/sh "$@"\n')
    recorder.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    executor = _executor(stub_provider, workspace, codex_path=codex)
    session = _CodexAppServerSession(
        codex_path=executor._codex_path,
        cwd=str(workspace),
        env=executor._env,
        tool_executor=None,
        codex_config_overrides=list(executor._codex_config_overrides),
    )
    spawned: list[list[str]] = []
    create = codex_executor._create_subprocess_exec

    async def _recording_create(*args: str, **kwargs: Any) -> Any:
        spawned.append(list(args))
        return await create(*args, **kwargs)

    with patch.object(codex_executor, "_create_subprocess_exec", _recording_create):
        await session.start()
        try:
            assert session._codex_home_dir is not None
            codex_home = Path(session._codex_home_dir)
            thread: Any = await session._request("thread/start", {"cwd": str(workspace)})
            await session._request(
                "turn/start",
                {
                    "threadId": thread["result"]["thread"]["id"],
                    "input": [{"type": "text", "text": "hi"}],
                },
            )
            for _ in range(80):
                if _StubResponses.seen:
                    break
                await asyncio.sleep(0.25)
            shell = await session._request(
                "command/exec", {"command": ["/usr/bin/env"], "cwd": str(workspace)}
            )
            files_with_key = [
                path
                for root in (codex_home, tmp_path)
                for path in root.rglob("*")
                if path.is_file() and path != sh_log and FAKE_KEY.encode() in path.read_bytes()
            ]
        finally:
            await session.close()

    # Codex reached the provider with the key, read from its env.
    assert f"Bearer {FAKE_KEY}" in _StubResponses.seen
    assert files_with_key == []
    assert spawned
    assert not any(FAKE_KEY in arg for argv in spawned for arg in argv)
    assert not sh_log.exists() or FAKE_KEY not in sh_log.read_text()
    output = json.dumps(shell)
    assert "PATH=" in output
    assert FAKE_KEY not in output
