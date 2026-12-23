"""What the container's own output shows of a Zof connect: never its one-time values."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests._helpers.repo_paths import REPO_ROOT

_CODE = "one-time-code-value"
_NONCE = "nonce-value-0123456789"

# Boots the real `main()` up to the bind, then logs as the running server would.
_BOOT = f"""
import logging
import os
from types import SimpleNamespace

import httpx

from deploy.docker import entrypoint
from zof_neutral.server import graceful_shutdown

# A new database: its migrations replace the process's log handlers.
entrypoint._resolve_config = lambda: SimpleNamespace(database_url="sqlite:///" + os.environ["DB"])
entrypoint.build_app = lambda resolved: SimpleNamespace(app=None, host="127.0.0.1", port=0)


def serve(config):
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d',
        "127.0.0.1:0",
        "GET",
        "/v1/zof/connect/callback?code={_CODE}&state_hint={_NONCE}",
        "1.1",
        303,
    )
    for flow in ("enrollments", "connect-intents"):
        url = f"https://control.example.com/internal/neutral/{{flow}}/{_NONCE}/complete"
        answer = httpx.MockTransport(lambda request: httpx.Response(201))
        with httpx.Client(transport=answer) as client:
            client.post(url)
        logging.getLogger("example").info("asked %s", url)


graceful_shutdown.serve = serve
entrypoint.main()
"""


def test_the_container_log_never_shows_a_connect_code_or_nonce(tmp_path: Path) -> None:
    ran = subprocess.run(
        [sys.executable, "-c", _BOOT],
        cwd=REPO_ROOT,
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "DB": str(tmp_path / "entrypoint.db"),
            "PYTHONPATH": os.pathsep.join(
                [str(REPO_ROOT), str(REPO_ROOT / "packages/neutral/src")]
            ),
        },
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    log = ran.stdout + ran.stderr
    assert "/v1/zof/connect/callback" in log, log
    assert log.count("asked https://control.example.com") == 2, log
    assert "HTTP Request" not in log  # httpx's own line for each call
    assert _CODE not in log
    assert _NONCE not in log


@pytest.mark.parametrize("path", ["deploy/docker/entrypoint.py", "deploy/databricks/src/app.py"])
def test_each_entrypoint_uses_the_redacting_logs(path: str) -> None:
    tree = ast.parse((REPO_ROOT / path).read_text(encoding="utf-8"))
    calls = {
        ast.unparse(node.func): {keyword.arg: keyword.value for keyword in node.keywords}
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }
    assert "configure_container_logging" in calls
    assert "logging.basicConfig" not in calls
    log_config = calls["uvicorn.Config"].get("log_config")
    assert log_config is not None and ast.unparse(log_config) == "_server_uvicorn_log_config()"
