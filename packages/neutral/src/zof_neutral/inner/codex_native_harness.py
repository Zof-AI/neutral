"""``harness: codex-native`` wrap for the native Codex TUI."""

from __future__ import annotations

from fastapi import FastAPI

from zof_neutral.inner.codex_native_executor import CodexNativeExecutor
from zof_neutral.inner.executor import Executor
from zof_neutral.runtime.harnesses._executor_adapter import ExecutorAdapter


def _build_codex_native_executor() -> Executor:
    """
    Construct the native Codex bridge executor.

    :returns: A :class:`CodexNativeExecutor` configured from the
        harness spawn environment.
    """
    return CodexNativeExecutor()


def create_app() -> FastAPI:
    """
    Build the ``codex-native`` harness FastAPI app.

    :returns: The FastAPI app from :class:`ExecutorAdapter`.
    """
    adapter = ExecutorAdapter(executor_factory=_build_codex_native_executor)
    return adapter.build()
