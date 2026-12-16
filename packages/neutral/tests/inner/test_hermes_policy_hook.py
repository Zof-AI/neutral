"""Tests for the Hermes pre_tool_call policy hook's relay-tool skip.

Zof Neutral relay tools (surfaced into Hermes as ``mcp_zof_neutral_*``) are gated when
the relay dispatches them back through the server's tool path. The hook must NOT
gate them a second time (that parks a duplicate approval card whose long-poll
hangs, wedging the turn). Hermes' own tools are still gated here.
"""

from __future__ import annotations

import io
import json

import pytest

from zof_neutral.inner import hermes_policy_hook


@pytest.fixture
def wired_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("_ZOF_NEUTRAL_SERVER_URL", "http://localhost:6767")
    monkeypatch.setenv("_ZOF_NEUTRAL_SESSION_ID", "conv_test")


def _run(monkeypatch: pytest.MonkeyPatch, tool_name: str) -> tuple[dict, bool]:
    """Run the hook with *tool_name*; return (stdout_json, server_was_called)."""
    called = {"hit": False}

    def _spy(*_args, **_kwargs):
        called["hit"] = True

        class _R:
            def json(self) -> dict:
                return {"result": "POLICY_ACTION_ALLOW"}

        return _R()

    monkeypatch.setattr(
        "zof_neutral.native.native_policy_hook.post_evaluate_with_retry", _spy, raising=True
    )
    monkeypatch.setattr(
        "sys.stdin",
        io.StringIO(json.dumps({"tool_name": tool_name, "tool_input": {}})),
    )
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    hermes_policy_hook.main()
    return json.loads(out.getvalue() or "{}"), called["hit"]


@pytest.mark.parametrize(
    "tool_name",
    [
        "mcp_zof_neutral_sys_session_get_info",  # hermes single-underscore form
        "mcp_zof_neutral_sys_os_write",
        "mcp__zof-neutral__list_comments",  # native double-underscore form
    ],
)
def test_relay_tools_are_skipped(
    monkeypatch: pytest.MonkeyPatch, wired_env: None, tool_name: str
) -> None:
    result, server_called = _run(monkeypatch, tool_name)
    # Allow (empty object) WITHOUT hitting /policies/evaluate — the dispatch
    # gate is the single authoritative gate for these tools.
    assert result == {}
    assert server_called is False


@pytest.mark.parametrize(
    "tool_name", ["terminal", "str_replace_editor", "mcp_github_create_issue"]
)
def test_native_and_other_mcp_tools_are_still_gated(
    monkeypatch: pytest.MonkeyPatch, wired_env: None, tool_name: str
) -> None:
    _result, server_called = _run(monkeypatch, tool_name)
    # Hermes' own tools (and non-Zof-Neutral MCP servers) do NOT round-trip the
    # relay, so the hook stays their policy gate.
    assert server_called is True


def _hook_output(
    monkeypatch: pytest.MonkeyPatch, stdin_text: str, evaluate: object
) -> dict[str, str]:
    monkeypatch.setattr(
        "zof_neutral.native.native_policy_hook.post_evaluate_with_retry", evaluate, raising=True
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_text))
    out = io.StringIO()
    monkeypatch.setattr("sys.stdout", out)
    hermes_policy_hook.main()
    return json.loads(out.getvalue())


def _answering(payload: object) -> object:
    class _Response:
        def json(self) -> object:
            return payload

    return lambda *_args, **_kwargs: (_Response(), None)


def _raising(*_args: object, **_kwargs: object) -> object:
    raise RuntimeError("boom")


_TERMINAL_CALL = json.dumps({"tool_name": "terminal", "tool_input": {}})


@pytest.mark.parametrize(
    ("stdin_text", "evaluate", "detail"),
    [
        ("not json", _answering({"result": "POLICY_ACTION_ALLOW"}), "unreadable"),
        (_TERMINAL_CALL, _raising, "unavailable"),
        (_TERMINAL_CALL, _answering({}), "Malformed"),
        (_TERMINAL_CALL, _answering(["x"]), "Malformed"),
        (_TERMINAL_CALL, _answering({"result": "POLICY_ACTION_NEW"}), "unknown"),
    ],
)
def test_hook_blocks_without_a_usable_verdict(
    monkeypatch: pytest.MonkeyPatch,
    wired_env: None,
    stdin_text: str,
    evaluate: object,
    detail: str,
) -> None:
    result = _hook_output(monkeypatch, stdin_text, evaluate)
    assert result["decision"] == "block"
    assert detail in result["reason"]


def test_unwired_hook_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("_ZOF_NEUTRAL_SERVER_URL", raising=False)
    monkeypatch.delenv("_ZOF_NEUTRAL_SESSION_ID", raising=False)
    result = _hook_output(
        monkeypatch, _TERMINAL_CALL, _answering({"result": "POLICY_ACTION_ALLOW"})
    )
    assert result["decision"] == "block"
    assert "not wired" in result["reason"]


def test_no_matching_policy_allows(monkeypatch: pytest.MonkeyPatch, wired_env: None) -> None:
    result = _hook_output(
        monkeypatch, _TERMINAL_CALL, _answering({"result": "POLICY_ACTION_UNSPECIFIED"})
    )
    assert result == {}
