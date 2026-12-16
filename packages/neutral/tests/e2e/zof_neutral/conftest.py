"""Fixtures for Zof Neutral e2e tests (mock LLM).

All tests use the in-process mock LLM server via :func:`mock_credentials_env`
and :func:`mock_llm_server_url`. Real-credential fixtures have been removed
since the migration to mock LLM completed.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from tests._helpers.mock_llm import mock_llm_answers, mock_llm_url
from tests._helpers.repo_paths import REPO_ROOT

# Root of the Zof Neutral checkout that ships the ``zof-neutral``
# package, the example YAMLs, and (in the main checkout) the
# ``.venv`` with zof-neutral + pexpect + openai-agents installed.
#
# Derived from the conftest's own location so git worktrees work
# naturally: this file lives at
# ``<root>/tests/e2e/zof_neutral/conftest.py`` (post-unification), so
# the checkout root is three levels up. Hardcoding an absolute path
# broke worktrees because a subprocess spawned there would still
# exec the main-checkout ``zof-neutral`` (via the editable install),
# missing any per-worktree edits.
_ZOF_NEUTRAL_REPO = REPO_ROOT


def _resolve_venv_python() -> Path:
    """
    Return the Python interpreter path for the worktree's venv.

    Git worktrees don't have their own ``.venv`` — they share the
    main checkout's venv. Walk up the directory tree from the
    current repo root, looking for ``.venv/bin/python`` in this
    directory then in each parent, stopping when we find one.
    Stops at the filesystem root if none is found (which surfaces
    the misconfiguration loudly from the fixture).

    :returns: Absolute path to the Python interpreter.
    :raises RuntimeError: If no venv python is found up to the
        filesystem root.
    """
    current = _ZOF_NEUTRAL_REPO
    while True:
        candidate = current / ".venv" / "bin" / "python"
        if candidate.is_file():
            return candidate
        if current.parent == current:
            # Reached filesystem root without finding a venv.
            raise RuntimeError(
                f"no .venv/bin/python found walking up from "
                f"{_ZOF_NEUTRAL_REPO} — worktrees share the main "
                f"checkout's venv, so one parent of this path "
                f"should contain ``.venv``."
            )
        current = current.parent


_ZOF_NEUTRAL_VENV_PYTHON = _resolve_venv_python()


@pytest.fixture(scope="session")
def zof_neutral_python() -> Path:
    """
    Path to the Python interpreter that has the ``zof-neutral``
    package + its harness dependencies installed.

    The Zof Neutral repo ships its own ``.venv`` with
    ``zof-neutral``, ``pexpect``, ``openai-agents``,
    ``claude-agent-sdk``, etc. pre-installed. Agent-plane's e2e
    tests use that interpreter directly rather than adding
    zof-neutral as a zof-neutral dep (zof_neutral is not
    distributed as a package yet).

    :returns: Absolute path to the Zof Neutral ``.venv`` Python
        interpreter, e.g.
        ``"/path/to/zof_neutral/.venv/bin/python"``.
    :raises RuntimeError: If the interpreter is not present at
        the expected path — indicates the Zof Neutral checkout is
        missing or its .venv hasn't been created.
    """
    if not _ZOF_NEUTRAL_VENV_PYTHON.is_file():
        raise RuntimeError(
            f"Zof Neutral venv python not found at {_ZOF_NEUTRAL_VENV_PYTHON}. "
            f"These e2e tests require the sibling checkout at "
            f"{_ZOF_NEUTRAL_REPO} with .venv set up."
        )
    return _ZOF_NEUTRAL_VENV_PYTHON


@pytest.fixture(scope="session")
def zof_neutral_repo_root() -> Path:
    """
    Root of the Zof Neutral checkout used as the subprocess cwd.

    Zof Neutral YAMLs reference example tool modules via dotted
    paths like ``tests.resources.examples._shared.tool_functions.get_current_time``, so
    the subprocess must run with the repo root on sys.path
    (i.e. as its cwd).

    :returns: Absolute path to the Zof Neutral repo root, e.g.
        ``"/path/to/zof-neutral"``.
    """
    return _ZOF_NEUTRAL_REPO


@pytest.fixture(scope="session")
def mock_credentials_env(
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> dict[str, str]:
    """
    Environment dict for subprocess invocations against the mock LLM.

    Wires ``OPENAI_BASE_URL`` to the session-scoped mock LLM server
    so all LLM calls go to deterministic canned responses instead of
    a real Databricks gateway.

    :param mock_llm_server_url: Base URL of the mock LLM server,
        e.g. ``"http://127.0.0.1:12345"``.
    :param tmp_path_factory: Pytest factory for a session-scoped
        config home.
    :returns: A dict suitable for ``subprocess.Popen(env=...)``.
    """
    env = dict(os.environ)
    env["OPENAI_BASE_URL"] = f"{mock_llm_server_url}/v1"
    env["OPENAI_API_KEY"] = "mock-key"
    # Strip vars that could interfere with the mock path.
    for stale in (
        "ANTHROPIC_API_KEY",
        "DATABRICKS_HOST",
        "DATABRICKS_TOKEN",
        "CLAUDE_CODE",
        "CLAUDECODE",
        "CLAUDE_CODE_ENTRYPOINT",
        "CLAUDE_CODE_EXECPATH",
        "CODEX",
        "DATABRICKS_CONFIG_PROFILE",
    ):
        env.pop(stale, None)
    env["ZOF_NEUTRAL_SKIP_ONBOARD"] = "1"
    env["ZOF_NEUTRAL_NO_UPDATE_CHECK"] = "1"
    config_home = tmp_path_factory.mktemp("zof-neutral-mock-e2e-config")
    (config_home / "config.yaml").write_text(
        "auth:\n  type: api_key\n",
        encoding="utf-8",
    )
    env["ZOF_NEUTRAL_CONFIG_HOME"] = str(config_home)
    repo = str(_ZOF_NEUTRAL_REPO)
    zof_neutral_path = str(_ZOF_NEUTRAL_REPO / "packages" / "neutral" / "src" / "zof_neutral")
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(p for p in (repo, zof_neutral_path, existing_pp) if p)
    return env


# ── Mock LLM server fixtures ────────────────────────────────


@pytest.fixture(scope="session")
def mock_llm_server_url(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[str]:
    """
    Start a mock LLM server for the test session.

    Spawns ``packages/neutral/tests/server/integration/mock_llm_server.py`` as a
    subprocess and waits for its ``/stats`` endpoint to respond.
    The fixture yields the base URL (e.g.
    ``http://127.0.0.1:<port>``) and kills the process on teardown.

    :param tmp_path_factory: Pytest temp path factory for logs.
    :yields: The mock server base URL.
    """
    mock_log = tmp_path_factory.mktemp("mock_llm_logs") / "mock_llm.log"
    log_handle = open(mock_log, "w")  # noqa: SIM115

    proc = subprocess.Popen(
        [
            sys.executable,
            str(
                _ZOF_NEUTRAL_REPO
                / "packages"
                / "neutral"
                / "tests"
                / "server"
                / "integration"
                / "mock_llm_server.py"
            ),
            "0",
        ],
        env={**os.environ, "PYTHONPATH": str(_ZOF_NEUTRAL_REPO)},
        stdout=log_handle,
        stderr=subprocess.STDOUT,
    )

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if (base_url := mock_llm_url(mock_log)) and mock_llm_answers(base_url):
            break
        time.sleep(0.1)
    else:
        proc.kill()
        log_handle.close()
        log_contents = mock_log.read_text() if mock_log.exists() else ""
        raise RuntimeError(
            f"Mock LLM server didn't start within 10s.\nLog at {mock_log}:\n{log_contents[-2000:]}"
        )

    try:
        yield base_url
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        log_handle.close()


def configure_mock_llm(
    mock_llm_server_url: str,
    responses: list[dict],
    *,
    key: str = "default",
) -> None:
    """
    Configure a keyed response queue on the mock LLM server.

    :param mock_llm_server_url: Mock server URL.
    :param responses: List of response config dicts.
    :param key: Queue key (typically model name).
    """
    resp = httpx.post(
        f"{mock_llm_server_url}/mock/configure",
        json={"key": key, "responses": responses},
        timeout=5.0,
    )
    resp.raise_for_status()


def set_fallback_mock_llm(
    mock_llm_server_url: str,
    key: str,
    text: str,
) -> None:
    """Set a non-resettable fallback response for a queue key.

    Returned once the regular queue for *key* is exhausted, so a test
    stays deterministic when the harness makes more model calls than it
    queued responses for — e.g. a background session-title call racing
    the user turn for the same keyed queue.

    :param mock_llm_server_url: Mock server base URL.
    :param key: Queue key (typically the model name).
    :param text: Fallback response text.
    """
    resp = httpx.post(
        f"{mock_llm_server_url}/mock/set_fallback",
        json={"key": key, "text": text},
        timeout=5.0,
    )
    resp.raise_for_status()


def reset_mock_llm(mock_llm_server_url: str) -> None:
    """Clear all keyed queues, captured requests, and gates."""
    resp = httpx.post(f"{mock_llm_server_url}/mock/reset", timeout=5.0)
    resp.raise_for_status()
