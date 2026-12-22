from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from tests.policies.builtins.helpers import tool_call_event
from zof_neutral.harness_plugins import harness_capabilities, valid_harnesses
from zof_neutral.inner.acp_executor import AcpAgentConfig, AcpExecutor
from zof_neutral.inner.copilot_executor import _permission_policy_input
from zof_neutral.inner.goose_executor import GooseExecutor
from zof_neutral.inner.qwen_executor import QwenExecutor
from zof_neutral.native.native_policy_hook import hook_payload_to_evaluation_request
from zof_neutral.policies.builtins._shell import SHELL_TOOLS
from zof_neutral.policies.builtins._shell_calls import (
    SHELL_COVERAGE,
    CommandCheck,
    ShellCall,
    shell_call,
)
from zof_neutral.policies.builtins._shell_nesting import nested_commands
from zof_neutral.policies.builtins.cel import cel_policy
from zof_neutral.policies.builtins.github import github_policy
from zof_neutral.policies.builtins.gitlab import gitlab_policy
from zof_neutral.policies.builtins.orchestration import blast_radius
from zof_neutral.policies.builtins.safety import ask_on_os_tools
from zof_neutral.policies.builtins.working_dir import block_working_dir_changes

_FORCE_PUSH = "git push --force origin main"


def _event(data: dict[str, Any]) -> Any:  # type: ignore[explicit-any]
    event = tool_call_event(data["name"], data["arguments"])
    return {**event, "data": data}


def _results(data: dict[str, Any]) -> dict[str, str]:  # type: ignore[explicit-any]
    """Return every shell policy's answer to one tool call."""
    event = _event(data)
    answers = {
        "blast_radius": blast_radius()(event, {}),
        "github": github_policy(write_repos=["example/app"])(event),
        "gitlab": gitlab_policy()(event),
        "working_dir": block_working_dir_changes()(event),
        "os_tools": ask_on_os_tools(event),
        "cel": cel_policy(
            expression=(
                'event.data.shell_commands.exists(c, c.startsWith("git push")) '
                '? {"result": "DENY"} : !event.data.shell_commands_complete '
                '? {"result": "ASK"} : null'
            )
        )(event),
    }
    return {name: str(answer["result"]) if answer else "ALLOW" for name, answer in answers.items()}


def _qwen(command: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    name, arguments = QwenExecutor._extract_tool_call(
        {
            "toolCall": {
                "kind": "execute",
                "rawInput": {"command": command},
                "_meta": {"toolName": "run_shell_command"},
            }
        }
    )
    return {"name": name, "arguments": arguments}


def _goose(command: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    name, arguments = GooseExecutor._extract_tool_call(
        {"toolCall": {"title": "shell", "kind": "other", "rawInput": {"command": command}}}
    )
    return {"name": name, "arguments": arguments}


def _copilot(command: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    wire = {"kind": "shell", "fullCommandText": command}
    request = SimpleNamespace(kind="shell", tool_name=None, to_dict=lambda: wire)
    name, arguments = _permission_policy_input(request)
    return {"name": name, "arguments": arguments}


def _hook(tool: str, key: str, command: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    request: Any = hook_payload_to_evaluation_request(
        "PreToolUse", {"tool_name": tool, "tool_input": {key: command}}
    )
    return request["event"]["data"]


def _devin(command: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    return _hook("exec", "command", command)


def _antigravity(command: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    return _hook("run_command", "CommandLine", command)


def _acp(command: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    executor = AcpExecutor(AcpAgentConfig(command="agent"))
    params: Any = {
        "toolCall": {"title": "Tidy up", "kind": "execute", "rawInput": {"command": command}}
    }
    return executor._policy_tool_call(params, *executor._extract_tool_call(params))


def _terminal(command: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    return {
        "name": "sys_terminal_send",
        "arguments": {"terminal": "bash", "session": "s1", "text": command},
    }


_HARNESS_CALLS = [_qwen, _goose, _copilot, _devin, _antigravity, _acp, _terminal]


@pytest.mark.parametrize("call", _HARNESS_CALLS)
def test_each_policy_sees_the_command(call: Any) -> None:  # type: ignore[explicit-any]
    push = _results(call(f"(cd /srv && {_FORCE_PUSH})"))
    assert push["blast_radius"] == "DENY"
    assert push["github"] in {"DENY", "ASK"}
    assert push["working_dir"] == "DENY"
    assert push["os_tools"] == "ASK"
    assert push["cel"] == "DENY"
    issue = call("glab issue create -R https://gitlab.com/example/app -t Fix -d Details")
    assert _results(issue)["gitlab"] == "DENY"


@pytest.mark.parametrize("call", _HARNESS_CALLS)
def test_harmless_command_stays_allowed(call: Any) -> None:  # type: ignore[explicit-any]
    results = _results(call("ls -la"))
    assert results.pop("os_tools") == "ASK"
    assert set(results.values()) == {"ALLOW"}


@pytest.mark.parametrize(
    ("arguments", "command"),
    [
        ({"command": ["bash", "-lc", "ls | wc"]}, "bash -lc 'ls | wc'"),
        ({"command": "git", "args": ["push", "a b"]}, "git push 'a b'"),
        ({"cmd": "ls"}, "ls"),
    ],
)
def test_declared_command_shapes(arguments: dict[str, object], command: str) -> None:
    data = {"name": "Tidy up", "kind": "execute", "arguments": arguments}
    assert shell_call(data) == ShellCall(command)


@pytest.mark.parametrize("arguments", [{}, {"command": ""}, {"command": 3}, {"note": "rm"}, None])
def test_declared_command_that_is_not_given_asks(arguments: object) -> None:
    results = _results({"name": "Tidy up", "kind": "execute", "arguments": arguments})
    assert set(results.values()) == {"ASK"}


@pytest.mark.parametrize("kind", ["read", "edit", "", None, 3, ["execute"]])
def test_other_kinds_are_not_shell_calls(kind: object) -> None:
    assert shell_call({"name": "Tidy up", "kind": kind, "arguments": {"command": "ls"}}) is None


def test_named_shell_call_without_a_command_is_not_judged() -> None:
    assert shell_call({"name": "Bash", "arguments": {}}) is None
    assert shell_call({"name": ["Bash"], "arguments": {"command": "ls"}}) is None


@pytest.mark.parametrize(
    "arguments",
    [
        {"text": "ls"},
        {"text": "ls", "keys": "Enter"},
        {"text": "ls\n", "keys": ""},
        {"text": "ls\r", "keys": ""},
        {"text": "ls\npwd", "keys": "C-m"},
        {},
        {"keys": "C-c"},
        {"keys": "C-c Enter"},
        {"text": "", "keys": ""},
        # The tool refuses these.
        {"text": 3},
        {"text": "rm", "keys": ["Enter"]},
    ],
)
def test_typed_line_is_judged_whole(arguments: dict[str, object]) -> None:
    call = {"name": "sys_terminal_send", "arguments": arguments}
    results = _results(call)
    del results["os_tools"]
    assert set(results.values()) == {"ALLOW"}


@pytest.mark.parametrize(
    "arguments",
    [
        {"text": "ls", "keys": ""},
        {"text": "ls\npw", "keys": ""},
        {"text": "ls", "keys": "Tab"},
        {"text": "ls", "keys": "Tab Enter"},
        {"keys": "Up Enter"},
        {"keys": "C-r"},
        {"keys": "l s Enter"},
        {"keys": "ls Enter"},
        {"keys": "Escape"},
        {"text": "ls\t"},
        {"text": "ls\x1b[A"},
        {"text": "ls \\"},
        {"text": "echo 'one"},
        {"text": "cat <<END"},
        {"text": "!!"},
        {"text": "^a^b"},
    ],
)
def test_text_that_may_become_another_command_asks(arguments: dict[str, object]) -> None:
    results = _results({"name": "sys_terminal_send", "arguments": arguments})
    assert "ALLOW" not in results.values()


@pytest.mark.parametrize("text", ["echo hi!", "test a != b", "! grep x file"])
def test_exclamation_mark_that_recalls_nothing_is_readable(text: str) -> None:
    call = {"name": "sys_terminal_send", "arguments": {"text": text}}
    assert shell_call(call) == ShellCall(text)


def test_unsubmitted_text_is_still_judged() -> None:
    arguments = {"text": _FORCE_PUSH, "keys": ""}
    results = _results({"name": "sys_terminal_send", "arguments": arguments})
    assert results["blast_radius"] == "DENY"


def test_custom_shell_tools_do_not_widen() -> None:
    policy = github_policy(write_repos=["example/app"], shell_tools=["custom"])
    push = "git push https://github.com/example/other main"
    assert policy(_event({"name": "exec", "arguments": {"command": push}})) is None
    assert policy(_event(_acp(push))) is None
    answer = policy(_event({"name": "custom", "arguments": {"command": push}}))
    assert answer is not None and answer["result"] == "DENY"


def test_every_shipped_harness_says_when_its_commands_are_checked() -> None:
    """Add a new harness to ``SHELL_COVERAGE``, with a reason if it isn't checked first."""
    assert set(SHELL_COVERAGE) == set(valid_harnesses())


@pytest.mark.parametrize("harness", sorted(SHELL_COVERAGE))
def test_coverage_is_mapped_or_explained(harness: str) -> None:
    coverage = SHELL_COVERAGE[harness]
    unseen = coverage.check in {CommandCheck.NEVER, CommandCheck.NO_SHELL}
    assert bool(coverage.tools) is not unseen
    assert coverage.tools <= SHELL_TOOLS
    assert bool(coverage.reason) is (coverage.check is not CommandCheck.BEFORE)
    declared = harness_capabilities()[harness].shell_tool_name
    assert declared is None or declared in SHELL_TOOLS


_READABLE = 'event.data.shell_commands_complete ? {"result": "ALLOW"} : {"result": "ASK"}'


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("Bash", {"command": "ls"}, "ALLOW"),
        ("Bash", {}, "ASK"),
        ("Bash", {"command": 3}, "ASK"),
        ("new_shell", {"command": "ls"}, "ASK"),
        ("new_shell", {"cmd": None}, "ASK"),
        ("Read", {"file_path": "a.txt"}, "ALLOW"),
    ],
)
def test_cel_rules_are_told_when_a_command_was_not_read(
    name: str, arguments: dict[str, object], expected: str
) -> None:
    answer = cel_policy(expression=_READABLE)(_event({"name": name, "arguments": arguments}))
    assert answer is not None and answer["result"] == expected


@pytest.mark.parametrize(
    "command",
    [
        "env A+=1 rm -rf /",
        "env -i A+=1 b-c=2 D=3 rm -rf /",
        "/usr/bin/env 'A+=1' sudo rm -rf /",
    ],
)
def test_env_variables_of_any_name_are_skipped(command: str) -> None:
    found = nested_commands(command)
    assert found.commands[-1].argv == ["rm", "-rf", "/"]
    assert found.complete


@pytest.mark.parametrize(
    "command",
    [
        "cat f | xargs sh -c",
        "cat f | xargs -n1 bash -ec",
        "cat f | xargs env",
        "cat f | xargs sudo -u root",
        "cat f | xargs -I{} sh -c '{}'",
        "cat f | xargs -I % %",
        "find . -exec {} ';'",
    ],
)
def test_command_taken_from_input_asks(command: str) -> None:
    answer = blast_radius()(_event({"name": "Bash", "arguments": {"command": command}}), {})
    assert answer["result"] == "ASK"


@pytest.mark.parametrize(
    "command", ["ls | xargs", "ls | xargs grep x", "ls | xargs sh -c 'wc -l $0'", "env A=1", "env"]
)
def test_known_command_on_input_stays_allowed(command: str) -> None:
    answer = blast_radius()(_event({"name": "Bash", "arguments": {"command": command}}), {})
    assert answer["result"] == "ALLOW"
