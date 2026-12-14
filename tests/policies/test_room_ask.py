"""Tests for the read-only allowlist and fixed spend cap on ask turns."""

from __future__ import annotations

from typing import Any

import pytest

from zof_neutral.policies.builtins.room_ask import room_ask_read_only
from zof_neutral.policies.registry import load_registry, validate_factory_params

_WS = "/work/asks/ask-1"
_HANDLER = "zof_neutral.policies.builtins.room_ask.room_ask_read_only"
_PRICED: dict[str, Any] = {"input_tokens": 100, "output_tokens": 20, "total_cost_usd": 0.01}
_DEFAULT = object()


def _tool_call(
    name: str,
    arguments: object,
    *,
    usage: object = _DEFAULT,
    harness: str | None = None,
) -> dict[str, Any]:
    context: dict[str, Any] = {"usage": dict(_PRICED) if usage is _DEFAULT else usage}
    if harness is not None:
        context["harness"] = harness
    return {
        "type": "tool_call",
        "target": name,
        "data": {"name": name, "arguments": arguments},
        "context": context,
    }


def _request(usage: object) -> dict[str, Any]:
    return {"type": "request", "target": None, "data": "why?", "context": {"usage": usage}}


def _denied(result: object) -> bool:
    return isinstance(result, dict) and result.get("result") == "DENY"


def _allowed(result: object) -> bool:
    return result is None or (isinstance(result, dict) and result.get("result") == "ALLOW")


@pytest.fixture
def claude() -> Any:
    return room_ask_read_only(workspace=_WS, harness="claude-native")


@pytest.fixture
def codex() -> Any:
    return room_ask_read_only(workspace=_WS, harness="codex-native")


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("Read", {"file_path": f"{_WS}/src/app.py"}),
        ("Read", {"file_path": f"{_WS}/src/app.py", "offset": 10, "limit": 50}),
        ("Read", {"file_path": "src/app.py"}),
        ("Grep", {"pattern": "def main", "path": f"{_WS}/src"}),
        ("Grep", {"pattern": "TODO"}),
        ("Grep", {"pattern": "x", "glob": "**/*.{ts,tsx}", "-n": True}),
        ("Glob", {"pattern": "**/*.py"}),
        ("Glob", {"pattern": "*.md", "path": _WS}),
        ("Glob", {"pattern": f"{_WS}/docs/*.md"}),
        ("LS", {"path": _WS}),
        ("LS", {"path": f"{_WS}/"}),
        ("LS", {"path": f"{_WS}/./src"}),
    ],
)
def test_claude_read_allowed_inside_workspace(claude: Any, name: str, arguments: object) -> None:
    assert _allowed(claude(_tool_call(name, arguments)))


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("Read", {"file_path": "/etc/passwd"}),
        ("Read", {"file_path": f"{_WS}/../other/secret.txt"}),
        ("Read", {"file_path": "../secret.txt"}),
        ("Read", {"file_path": "src/../../secret.txt"}),
        ("Read", {"file_path": f"{_WS}-evil/file.txt"}),
        ("Read", {"file_path": "/work/asks"}),
        ("Read", {"file_path": "~/.ssh/id_rsa"}),
        ("Read", {"file_path": "//etc/passwd"}),
        ("Read", {"file_path": "src\\..\\..\\secret"}),
        ("Read", {"file_path": "src/a\x00b"}),
        ("Read", {"file_path": ""}),
        ("Read", {"file_path": "   "}),
        ("Read", {"file_path": None}),
        ("Read", {"file_path": 7}),
        ("Read", {"file_path": [f"{_WS}/a"]}),
        ("Read", {}),
        ("Read", {"file_path": f"{_WS}/a", "extra": "/etc/passwd"}),
        ("Read", "not-a-dict"),
        ("Read", None),
        ("Grep", {"pattern": "x", "path": "/etc"}),
        ("Grep", {"pattern": "x", "path": f"{_WS}/a", "glob": "../**"}),
        ("Grep", {"pattern": "x", "glob": "{/etc/*,a}"}),
        ("Grep", {"pattern": "x", "path": ""}),
        ("Glob", {"pattern": "../**/*"}),
        ("Glob", {"pattern": "/etc/*"}),
        ("Glob", {"pattern": "{a,~/x}"}),
        ("Glob", {"pattern": "*.py", "path": "/"}),
        ("Glob", {}),
        ("LS", {"path": "/work"}),
        ("LS", {}),
        ("Glob", {"pattern": f"{_WS}/.{{.,}}/.{{.,}}/etc/*"}),
        ("Glob", {"pattern": ".{.,}/.{.,}/etc/passwd"}),
        ("Glob", {"pattern": "{.,.}./etc/*"}),
        ("Grep", {"pattern": "x", "path": _WS, "glob": "{.,}./*"}),
        ("Glob", {"pattern": "{{.,}.,x}/etc/*"}),
        ("Glob", {"pattern": "[.][.]/etc/*"}),
        ("Glob", {"pattern": "{a,b"}),
        ("Glob", {"pattern": "a,b}"}),
        ("Glob", {"pattern": "{a,b}" * 12}),
        ("Read", {"file_path": "-rf"}),
        ("Grep", {"pattern": "x", "path": "--help"}),
        ("Grep", {"pattern": "x", "glob": "-x"}),
        ("Glob", {"pattern": "-*"}),
    ],
)
def test_read_outside_workspace_denied(claude: Any, name: str, arguments: object) -> None:
    assert _denied(claude(_tool_call(name, arguments)))


@pytest.mark.parametrize(
    "name",
    [
        "Bash",
        "shell",
        "apply_patch",
        "Edit",
        "Write",
        "MultiEdit",
        "NotebookEdit",
        "WebFetch",
        "WebSearch",
        "Task",
        "Agent",
        "Skill",
    ],
)
def test_write_tools_denied(claude: Any, codex: Any, name: str) -> None:
    args = {"file_path": f"{_WS}/a.py", "command": "ls", "content": "x"}
    assert _denied(claude(_tool_call(name, args)))
    assert _denied(codex(_tool_call(name, args)))


@pytest.mark.parametrize("name", ["read", "ReadFile", "TodoWrite", "", None, 3])
def test_unknown_tool_denied(claude: Any, name: object) -> None:
    event = _tool_call("x", {"file_path": f"{_WS}/a"})
    event["target"] = name
    event["data"]["name"] = name
    assert _denied(claude(event))


def test_tool_name_mismatch_denied(claude: Any) -> None:
    event = _tool_call("Read", {"file_path": f"{_WS}/a"})
    event["target"] = "Bash"
    assert _denied(claude(event))


def test_malformed_tool_call_denied(claude: Any) -> None:
    assert _denied(claude({"type": "tool_call", "data": None, "context": {"usage": _PRICED}}))


def test_codex_shell_denied(codex: Any) -> None:
    assert _denied(codex(_tool_call("shell", {"command": ["cat", "README.md"]})))


def test_codex_apply_patch_denied(codex: Any) -> None:
    assert _denied(codex(_tool_call("apply_patch", {"input": "*** Begin Patch"})))


def test_codex_has_no_read_tools(codex: Any) -> None:
    assert _denied(codex(_tool_call("Read", {"file_path": f"{_WS}/a.py"})))


def test_other_harness_stamped_on_event_denied(claude: Any) -> None:
    event = _tool_call("Read", {"file_path": f"{_WS}/a.py"}, harness="codex-native")
    assert _denied(claude(event))


@pytest.mark.parametrize("name", ["mcp__files__read", "mcp__zof__sys_os_read", "mcp__x"])
def test_mcp_denied(claude: Any, codex: Any, name: str) -> None:
    assert _denied(claude(_tool_call(name, {"path": f"{_WS}/a"})))
    assert _denied(codex(_tool_call(name, {"path": f"{_WS}/a"})))


def test_cap_reached_denies_request(claude: Any) -> None:
    under = {"input_tokens": 10, "total_cost_usd": 0.24}
    assert _allowed(claude(_request(under)))
    at_cap = {"input_tokens": 10, "total_cost_usd": 0.25}
    assert _denied(claude(_request(at_cap)))
    assert _denied(claude(_tool_call("Read", {"file_path": f"{_WS}/a"}, usage=at_cap)))


def test_custom_cap() -> None:
    policy = room_ask_read_only(workspace=_WS, harness="claude-native", ask_cap_usd=0.05)
    assert _denied(policy(_request({"input_tokens": 1, "total_cost_usd": 0.06})))


def test_first_request_with_no_spend_allowed(claude: Any) -> None:
    assert _allowed(claude(_request({})))
    assert _allowed(claude(_request({"input_tokens": 0, "total_cost_usd": 0.0})))


@pytest.mark.parametrize("usage", [{}, {"input_tokens": 0}])
def test_tool_call_without_recorded_cost_denied(claude: Any, usage: object) -> None:
    # A tool call means a model call already ran, so a missing cost is unpriced.
    assert _denied(claude(_tool_call("Read", {"file_path": f"{_WS}/a"}, usage=usage)))


def test_tool_call_with_zero_cost_and_no_tokens_allowed(claude: Any) -> None:
    # Native usage often lands at turn end; the watchdog is the cap's second layer.
    usage = {"total_cost_usd": 0.0}
    assert _allowed(claude(_tool_call("Read", {"file_path": f"{_WS}/a"}, usage=usage)))


@pytest.mark.parametrize("key", ["cache_creation_input_tokens", "cache_read_input_tokens"])
def test_cache_tokens_count_as_spend(claude: Any, key: str) -> None:
    assert _denied(claude(_request({key: 50})))
    assert _denied(claude(_request({key: 50, "total_cost_usd": 0.0})))


@pytest.mark.parametrize(
    "usage",
    [
        {"input_tokens": 100, "output_tokens": 20},
        {"total_tokens": 5},
        {"input_tokens": 100, "total_cost_usd": 0.0},
        {"total_cost_usd": "0.01"},
        {"total_cost_usd": True},
        {"total_cost_usd": float("nan")},
        {"total_cost_usd": -1.0},
        None,
        "0.01",
    ],
)
def test_unpriced_usage_denies(claude: Any, usage: object) -> None:
    assert _denied(claude(_request(usage)))
    assert _denied(claude(_tool_call("Read", {"file_path": f"{_WS}/a"}, usage=usage)))


def test_missing_usage_denies(claude: Any) -> None:
    assert _denied(claude({"type": "request", "data": "why?", "context": {}}))
    assert _denied(claude({"type": "request", "data": "why?"}))


def test_other_phases_abstain(claude: Any) -> None:
    assert claude({"type": "tool_result", "data": {"result": "x"}, "context": {}}) is None
    assert claude({"type": "response", "data": "answer", "context": {}}) is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"workspace": "relative/ws", "harness": "claude-native"},
        {"workspace": "/", "harness": "claude-native"},
        {"workspace": "", "harness": "claude-native"},
        {"workspace": "/a/../b", "harness": "claude-native"},
        {"workspace": "~/ws", "harness": "claude-native"},
        {"workspace": _WS, "harness": "pi-native"},
        {"workspace": _WS, "harness": "claude-native", "ask_cap_usd": 0},
        {"workspace": _WS, "harness": "claude-native", "ask_cap_usd": float("inf")},
    ],
)
def test_factory_rejects_bad_params(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        room_ask_read_only(**kwargs)


def test_registry_validates_params() -> None:
    load_registry()
    ok = {"workspace": _WS, "harness": "codex-native"}
    assert validate_factory_params(_HANDLER, ok) is None
    assert validate_factory_params(_HANDLER, {**ok, "ask_cap_usd": 0.1}) is None
    assert validate_factory_params(_HANDLER, None) is not None
    assert validate_factory_params(_HANDLER, {"harness": "claude-native"}) is not None
    assert validate_factory_params(_HANDLER, {**ok, "workspace": "rel"}) is not None
    assert validate_factory_params(_HANDLER, {**ok, "harness": "goose"}) is not None
    assert validate_factory_params(_HANDLER, {**ok, "ask_cap_usd": -1}) is not None
    assert validate_factory_params(_HANDLER, {**ok, "ask_cap_usd": True}) is not None
    assert validate_factory_params(_HANDLER, {**ok, "extra": 1}) is not None


@pytest.mark.parametrize("value", ["--pre=sh", "--pre-glob=*", "-e", "--", "-", " --pre=sh"])
@pytest.mark.parametrize("key", ["pattern", "glob", "type", "output_mode"])
def test_grep_flag_like_values_denied(claude: Any, key: str, value: str) -> None:
    # ripgrep treats a leading "-" as an option, e.g. --pre runs a program.
    arguments = {"pattern": "x", key: value}
    assert _denied(claude(_tool_call("Grep", arguments)))


@pytest.mark.parametrize("value", ["--pre=sh", "-e", "--", "-"])
@pytest.mark.parametrize("key", ["pattern", "path"])
def test_glob_flag_like_values_denied(claude: Any, key: str, value: str) -> None:
    arguments = {"pattern": "*.py", key: value}
    assert _denied(claude(_tool_call("Glob", arguments)))


def test_flag_like_value_in_a_list_denied(claude: Any) -> None:
    assert _denied(claude(_tool_call("LS", {"path": _WS, "ignore": ["--pre=sh"]})))


def test_negative_looking_string_denied_but_numbers_allowed(claude: Any) -> None:
    assert _denied(claude(_tool_call("Grep", {"pattern": "x", "-A": "-1"})))
    assert _allowed(claude(_tool_call("Grep", {"pattern": "x", "-A": 3, "head_limit": 10})))
    assert _allowed(claude(_tool_call("Grep", {"pattern": "a-b", "-i": True})))


def test_brace_nesting_past_depth_cap_denied(claude: Any) -> None:
    eight = "{" * 8 + "a" + "}" * 8
    assert _allowed(claude(_tool_call("Glob", {"pattern": f"src/{eight}.py"})))
    nine = "{" * 9 + "a" + "}" * 9
    assert _denied(claude(_tool_call("Glob", {"pattern": f"src/{nine}.py"})))
    deep = "{a," * 200 + "b" + "}" * 200
    assert _denied(claude(_tool_call("Glob", {"pattern": deep})))


@pytest.mark.parametrize("prefix", ["﻿", "​", "‍", "⁠", " ​\t"])
def test_format_characters_before_flag_denied(claude: Any, prefix: str) -> None:
    assert _denied(claude(_tool_call("Grep", {"pattern": f"{prefix}--pre=sh"})))
    assert _denied(claude(_tool_call("Grep", {"pattern": "x", "glob": f"{prefix}--pre=sh"})))


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("Grep", {"pattern": "x", "type": {"a": "--pre"}}),
        ("LS", {"path": _WS, "ignore": {"x": "--pre=sh"}}),
        ("LS", {"path": _WS, "ignore": [{"x": "y"}]}),
        ("Grep", {"pattern": "x", "-A": None}),
        ("Grep", {"pattern": "x", "-A": (1, 2)}),
    ],
)
def test_non_scalar_argument_values_denied(claude: Any, name: str, arguments: object) -> None:
    assert _denied(claude(_tool_call(name, arguments)))


def test_grep_dash_pattern_reason_gives_the_rewrite(claude: Any) -> None:
    result = claude(_tool_call("Grep", {"pattern": "-foo"}))
    assert _denied(result)
    assert "Start the pattern with [-] instead of -." in result["reason"]
    other = claude(_tool_call("Grep", {"pattern": "x", "glob": "-foo"}))
    assert "[-]" not in other["reason"]
