"""Every way a call may spell its command, against every name an agent's shell goes by."""

from __future__ import annotations

import json
import shlex
from collections.abc import Callable
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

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
    "JSON object": lambda w: json.dumps({"command": shlex.join(w)}),
    "JSON list": lambda w: json.dumps(w),
    "command that is a JSON object": lambda w: {"command": json.dumps({"cmd": w})},
    "command that is JSON with spaces": lambda w: {
        "command": '\n { "command" : ' + json.dumps(w) + "}\n"
    },
    "raw input that is JSON": lambda w: {"rawInput": json.dumps({"command": shlex.join(w)})},
    "arguments that are JSON": lambda w: {"arguments": json.dumps({"command": shlex.join(w)})},
    "JSON in JSON": lambda w: json.dumps({"command": json.dumps({"command": shlex.join(w)})}),
    "name and args object": lambda w: {"name": "bash", "args": {"command": shlex.join(w)}},
    "name and args": lambda w: {"name": w[0], "args": w[1:]},
    "shell name and args": lambda w: {"name": "bash", "args": ["-lc", shlex.join(w)]},
    "shell name and args string": lambda w: {"name": "bash", "args": shlex.join(w)},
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
    "JSON without a command": {"command": '{"path": "a.txt"}'},
    "broken JSON": '{"command": "ls"',
    "JSON with single quotes": {"command": "{'command': 'ls'}"},
    "JSON with an empty command": {"command": '{"command": " "}'},
    "a program that is only a name": {"name": "ls", "args": ["-l"]},
    "JSON naming its command twice": '{"command": "ls", "command": "ls -l"}',
    "JSON and more": '{"command": "ls"} ls',
    "too deep": {"a": {"a": {"a": {"a": {"a": {"a": {"a": {"a": {"command": "ls"}}}}}}}}},
}


def _verdict(policy: str, data: dict[str, Any]) -> str:  # type: ignore[explicit-any]
    event = {**tool_call_event(data["name"], data["arguments"]), "data": data}
    answer = _BLOCKED[policy][0](event)
    return str(answer["result"]) if answer else "ALLOW"


def _acp(  # type: ignore[explicit-any]
    raw_input: object, title: str = "Tidy up", **kind: str
) -> dict[str, Any]:
    executor = AcpExecutor(AcpAgentConfig(command="agent"))
    params: Any = {"toolCall": {"title": title, "rawInput": raw_input, **kind}}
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
        ("sys_os_shell", {"command": "ls", "timeout": 5}),
        (
            "Shell",
            {
                "command": "ls",
                "working_directory": "/srv",
                "description": "List",
                "block_until_ms": 1000,
                "required_permissions": ["network"],
            },
        ),
        (
            "Bash",
            {
                "cmd": "ls",
                "tty": True,
                "login": False,
                "max_output_tokens": 100,
                "sandbox_permissions": "with_additional_permissions",
                "additional_permissions": {
                    "network": {"enabled": True},
                    "file_system": {"write": ["/srv"], "note": "x"},
                },
                "prefix_rule": ["ls"],
            },
        ),
        ("Bash", {"command": "{ ls; }"}),
        ("Bash", {"command": '{ "ls" -l; }'}),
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


@pytest.mark.parametrize("command", ['[ "a" ] && ls', '[ "a" = "b" ]', '[ "a" ]'])
def test_shell_test_is_not_taken_for_json(command: str) -> None:
    call = {"name": "Bash", "arguments": {"command": command}}
    assert _verdict("blast_radius", call) == "ALLOW"


@pytest.mark.parametrize(
    ("title", "arguments"),
    [
        ("Running: ls", None),
        ("Run command", {}),
        ("Execute ls", {"why": "x"}),
        ("`ls`", None),
        ("bash", {"input": "ls"}),
        ("run_shell_command", {"text": "ls"}),
        ("execute-bash", None),
        ("developer__shell", {"note": "ls"}),
        ("Tidy up", {"name": "bash", "args": 3}),
        ("Tidy up", {"name": "terminal"}),
    ],
)
def test_acp_call_that_looks_like_a_shell_call_but_shows_no_command_asks(
    title: str, arguments: object
) -> None:
    for kind in ({}, {"kind": "other"}):
        call = _acp(arguments, title, **kind)
        assert "ALLOW" not in {_verdict(policy, call) for policy in _BLOCKED}


@pytest.mark.parametrize(
    "title",
    [
        "Read shell.md",
        "Running late",
        "Search for bash",
        "web_search",
        "run_tests",
        "Command list",
    ],
)
def test_acp_call_that_only_mentions_a_shell_does_not_ask(title: str) -> None:
    call = _acp({"path": "a.txt"}, title)
    assert {_verdict(policy, call) for policy in _BLOCKED} == {"ALLOW"}


_STRICTNESS = {"ALLOW": 0, "ASK": 1, "DENY": 2}
_JSON_LIKE = st.recursive(
    st.sampled_from(
        ["ls", "x", "$(rm -rf /)", "`cd /srv`", "; rm -rf /; ", "bash", "-c", "'", 3, None]
        + [shlex.join(words) for _, words in _BLOCKED.values()]
    ),
    lambda inner: st.one_of(
        st.lists(inner, max_size=3),
        st.dictionaries(
            st.sampled_from(["command", "args", "input", "description", "cwd", "$(cd /srv)"]),
            inner,
            max_size=3,
        ),
        inner.map(json.dumps),
    ),
    max_leaves=6,
)


def _judged_as_shell_text(policy: str, text: str) -> str:
    """Return the verdict on *text* as a shell runs it, with nothing parsed out of it."""
    # The first line keeps it from being read as JSON.
    return _verdict(policy, {"name": "Bash", "arguments": {"command": f"true\n{text}"}})


def _assert_not_weaker_than_the_text(text: str) -> None:
    for policy in _BLOCKED:
        floor = _judged_as_shell_text(policy, text)
        for name in _NAMED:
            for arguments in ({"command": text}, {"rawInput": text}, text):
                verdict = _verdict(policy, {"name": name, "arguments": arguments})
                assert _STRICTNESS[verdict] >= _STRICTNESS[floor], (policy, name, arguments)


@pytest.mark.parametrize(
    "text",
    [
        '["x","$(rm -rf /)"]',
        '{"command":"ls","description":"$(rm -rf /)"}',
        '{"command":"ls"}; rm -rf /',
        *(
            shape(words) if isinstance(shape(words), str) else json.dumps(shape(words))
            for shape in {**_SHAPES, **_UNKNOWN_KEY_ONLY}.values()
            for _, words in _BLOCKED.values()
        ),
    ],
)
def test_text_that_looks_like_json_is_still_judged_as_the_shell_runs_it(text: str) -> None:
    _assert_not_weaker_than_the_text(text)


@settings(max_examples=150, deadline=None)
@given(value=_JSON_LIKE, tail=st.sampled_from(["", " ", "; rm -rf /", "\ncd /srv"]))
def test_any_json_like_text_is_judged_at_least_as_strictly_as_the_text(
    value: object, tail: str
) -> None:
    _assert_not_weaker_than_the_text(json.dumps(value) + tail)


def test_json_command_substitution_is_denied() -> None:
    for text in ('["x","$(rm -rf /)"]', '{"command":"ls","description":"$(rm -rf /)"}'):
        for name in ("Bash", "sys_os_shell"):
            call = {"name": name, "arguments": {"command": text}}
            assert _verdict("blast_radius", call) == "DENY"


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("sys_os_shell", {"command": "ls", "description": "rm"}),
        ("bash", {"command": "ls", "cwd": "/srv"}),
        ("Bash", {"command": "ls", "watch_patterns": "x"}),
        ("Bash", {"input": {"command": "ls", "description": "x"}}),
        ("Bash", '{"command": "ls", "description": "x"}'),
        ("Bash", {"command": '{"command": "ls", "description": "x"}'}),
        ("Bash", {"command": "ls", "Description": "x"}),
    ],
)
def test_harmless_field_counts_only_at_the_top_of_its_own_agents_call(
    name: str, arguments: object
) -> None:
    call = {"name": name, "arguments": arguments}
    assert "ALLOW" not in {_verdict(policy, call) for policy in _BLOCKED}
