"""Every way a call may spell its command, against every name an agent's shell goes by."""

from __future__ import annotations

import shlex
from collections.abc import Callable
from typing import Any

import pytest

from tests.policies.builtins.helpers import tool_call_event
from zof_neutral.inner.acp_executor import AcpAgentConfig, AcpExecutor
from zof_neutral.policies.builtins._shell_calls import SHELL_COVERAGE
from zof_neutral.policies.builtins.github import github_policy
from zof_neutral.policies.builtins.gitlab import gitlab_policy
from zof_neutral.policies.builtins.orchestration import blast_radius
from zof_neutral.policies.builtins.working_dir import block_working_dir_changes

_TOOLS = sorted({tool for coverage in SHELL_COVERAGE.values() for tool in coverage.tools})
_NAMED = [tool for tool in _TOOLS if tool != "execute"]

# One command each policy stops.
_BLOCKED: dict[str, tuple[Any, list[str]]] = {
    "blast_radius": (lambda event: blast_radius()(event, {}), ["rm", "-rf", "/"]),
    "github": (
        github_policy(write_repos=["example/app"]),
        ["git", "push", "https://github.com/example/other", "main"],
    ),
    "gitlab": (
        gitlab_policy(),
        ["glab", "issue", "create", "-R", "https://gitlab.com/example/app", "-t", "a", "-d", "b"],
    ),
    "working_dir": (block_working_dir_changes(), ["cd", "/srv"]),
}

_Shape = Callable[[list[str]], object]
_SHAPES: dict[str, _Shape] = {
    "string": lambda w: shlex.join(w),
    "list": lambda w: w,
    "command": lambda w: {"command": shlex.join(w)},
    "command list": lambda w: {"command": w},
    "command and args": lambda w: {"command": w[0], "args": w[1:]},
    "command and args string": lambda w: {"command": w[0], "args": shlex.join(w[1:])},
    "command and argv": lambda w: {"command": w[0], "argv": w[1:]},
    "command and whole argv": lambda w: {"command": w[0], "argv": w},
    "harmless command and whole argv": lambda w: {"command": "ls", "argv": w},
    "command and arguments": lambda w: {"command": w[0], "arguments": w[1:]},
    "program and argv": lambda w: {"program": w[0], "argv": w[1:]},
    "program and argv string": lambda w: {"program": w[0], "argv": shlex.join(w[1:])},
    "program and args": lambda w: {"program": w[0], "args": w[1:]},
    "executable and args": lambda w: {"executable": w[0], "args": w[1:]},
    "args split over two keys": lambda w: {"command": w[0], "args": w[1:2], "argv": w[2:]},
    "argv": lambda w: {"argv": w},
    "nested": lambda w: {"input": {"command": shlex.join(w)}},
    "nested program and argv": lambda w: {"input": {"program": w[0], "argv": w[1:]}},
    "command beside nested args": lambda w: {"command": w[0], "input": {"args": w[1:]}},
    "list of calls": lambda w: {"calls": [{"command": "ls"}, {"command": shlex.join(w)}]},
    "second command": lambda w: {"command": "ls", "cmd": shlex.join(w)},
    "several commands": lambda w: {"commands": ["ls", shlex.join(w)]},
    "raw input string": lambda w: {"rawInput": shlex.join(w)},
    "raw input list": lambda w: {"rawInput": w},
    "standard input": lambda w: {"command": "bash", "stdin": shlex.join(w)},
    "unknown key for the args": lambda w: {"command": w[0], "flags": w[1:]},
    "unknown key for the args, nested": lambda w: {"command": w[0], "options": {"x": w[1:]}},
    "unknown key beside a harmless command": lambda w: {"command": "ls", "then": shlex.join(w)},
    "a shell that is a command": lambda w: {"command": "ls", "shell": shlex.join(w)},
}
# Where only an unknown key holds it, a call that isn't declared a command is an ordinary one.
_UNKNOWN_KEY_ONLY: dict[str, _Shape] = {
    "unknown key": lambda w: {"todo": shlex.join(w)},
    "unknown key, nested": lambda w: {"input": {"todo": w}},
}
_UNREADABLE: dict[str, object] = {
    "nothing": None,
    "no arguments": {},
    "a number": 3,
    "an empty command": {"command": " "},
    "a command that is a number": {"command": 3},
    "a list of mixed types": {"command": ["ls", 3]},
    "a top-level list of mixed types": ["ls", 3],
    "args that are an object": {"command": "ls", "args": {"a": "b"}},
    "args of mixed types": {"program": "ls", "argv": ["-l", None]},
    "a second command that is an object": {"command": "ls", "cmd": {"run": "ls"}},
    "an unknown key": {"command": "ls", "todo": "x"},
    "too deep": {"a": {"a": {"a": {"a": {"a": {"a": {"a": {"a": {"command": "ls"}}}}}}}}},
}


def _verdict(policy: str, data: dict[str, Any]) -> str:  # type: ignore[explicit-any]
    event = {**tool_call_event(data["name"], data["arguments"]), "data": data}
    answer = _BLOCKED[policy][0](event)
    return str(answer["result"]) if answer else "ALLOW"


def _acp(raw_input: object, **kind: str) -> dict[str, Any]:  # type: ignore[explicit-any]
    executor = AcpExecutor(AcpAgentConfig(command="agent"))
    params: Any = {"toolCall": {"title": "Tidy up", "rawInput": raw_input, **kind}}
    return executor._policy_tool_call(params, *executor._extract_tool_call(params))


@pytest.mark.parametrize("policy", _BLOCKED)
@pytest.mark.parametrize("shape", {**_SHAPES, **_UNKNOWN_KEY_ONLY})
def test_blocked_command_is_never_allowed(shape: str, policy: str) -> None:
    arguments = {**_SHAPES, **_UNKNOWN_KEY_ONLY}[shape](_BLOCKED[policy][1])
    calls = {name: {"name": name, "arguments": arguments} for name in _NAMED}
    calls["declared"] = {"name": "Tidy up", "kind": "execute", "arguments": arguments}
    calls["acp"] = _acp(arguments, kind="execute")
    if shape in _SHAPES:
        calls |= {
            "acp without a kind": _acp(arguments),
            "acp other": _acp(arguments, kind="other"),
        }
    assert [name for name, call in calls.items() if _verdict(policy, call) == "ALLOW"] == []


@pytest.mark.parametrize("policy", _BLOCKED)
@pytest.mark.parametrize("shape", _UNREADABLE)
def test_unreadable_command_is_never_allowed(shape: str, policy: str) -> None:
    arguments = _UNREADABLE[shape]
    calls = {name: {"name": name, "arguments": arguments} for name in _NAMED}
    calls["declared"] = {"name": "Tidy up", "kind": "execute", "arguments": arguments}
    calls["acp"] = _acp(arguments, kind="execute")
    assert [name for name, call in calls.items() if _verdict(policy, call) == "ALLOW"] == []


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        (
            "Bash",
            {
                "command": "ls",
                "description": "List what's here",
                "timeout": 5,
                "run_in_background": True,
            },
        ),
        ("Bash", {"cmd": "ls", "workdir": "/srv", "yield_time_ms": 1000, "shell": "/bin/zsh"}),
        ("Bash", {"command": ["bash", "-lc", "ls"], "justification": "It's needed"}),
        ("sys_os_shell", {"command": "ls", "timeout": 5, "cwd": "/srv"}),
        ("Shell", {"command": "ls", "working_directory": "/srv", "description": "List"}),
        ("terminal", {"command": "ls", "background": False, "workdir": "/srv"}),
        ("run_shell_command", {"command": "ls", "is_background": False, "directory": "/srv"}),
        ("run_command", {"CommandLine": "ls", "Cwd": "/srv", "SafeToAutoRun": True}),
        (
            "shell",
            {
                "kind": "shell",
                "toolCallId": "1",
                "fullCommandText": "ls",
                "intention": "List what's here",
                "commands": [{"identifier": "ls", "readOnly": True}],
                "possiblePaths": ["/srv"],
                "possibleUrls": [],
                "canOfferSessionApproval": True,
            },
        ),
    ],
)
def test_agents_own_arguments_do_not_make_a_command_unreadable(
    name: str, arguments: dict[str, object]
) -> None:
    call = {"name": name, "arguments": arguments}
    assert {_verdict(policy, call) for policy in _BLOCKED} == {"ALLOW"}


def test_ordinary_acp_calls_without_a_kind_do_not_ask() -> None:
    for arguments in ({"path": "a.txt"}, {"query": "rm -rf /"}, {}, None, ""):
        assert {_verdict(policy, _acp(arguments)) for policy in _BLOCKED} == {"ALLOW"}
