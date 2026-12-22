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
from zof_neutral.terminal_line import EMPTY_LINE, OLDER_HOST_LINE, TERMINAL_LINE_KEY, read_send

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
        TERMINAL_LINE_KEY: EMPTY_LINE.to_wire(),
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
    assert shell_call(data) == ShellCall((command,))


_DELETE_ALL = "rm -rf /"


@pytest.mark.parametrize("name", ["Bash", "Tidy up"])
@pytest.mark.parametrize(
    "arguments",
    [
        {"script": _DELETE_ALL},
        {"input": {"command": _DELETE_ALL}},
        {"calls": [{"params": {"cmd": _DELETE_ALL}}]},
        {"command": "ls", "cmd": _DELETE_ALL},
        {"command": "rm", "args": "-rf /"},
        {"command": "rm", "args": ["-rf", "/"]},
        {"command": ["rm"], "args": ["-rf", "/"]},
        {"commands": ["ls", _DELETE_ALL]},
        {"shell_command": _DELETE_ALL},
    ],
)
def test_every_command_argument_is_judged(name: str, arguments: dict[str, object]) -> None:
    data = {"name": name, "kind": "execute", "arguments": arguments}
    assert _results(data)["blast_radius"] == "DENY"
    if name == "Bash":
        del data["kind"]
        assert _results(data)["blast_radius"] == "DENY"


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"command": ""},
        {"command": 3},
        {"command": ["rm", "-rf", 3]},
        {"command": "ls", "cmd": {"run": "rm"}},
        {"command": "ls", "args": [3]},
        {"command": "ls", "args": {"path": "/"}},
        {"note": "rm"},
        None,
    ],
)
def test_named_shell_call_that_is_not_fully_read_asks(arguments: object) -> None:
    results = _results({"name": "Bash", "arguments": arguments})
    assert set(results.values()) == {"ASK"}


def _acp_call(tool_call: dict[str, Any]) -> dict[str, Any]:  # type: ignore[explicit-any]
    executor = AcpExecutor(AcpAgentConfig(command="agent"))
    params: Any = {"toolCall": {"title": "Tidy up", **tool_call}}
    return executor._policy_tool_call(params, *executor._extract_tool_call(params))


@pytest.mark.parametrize("kind", [{}, {"kind": "other"}, {"kind": "new"}, {"kind": 3}])
def test_acp_call_of_unknown_kind_asks_only_with_a_command(kind: dict[str, object]) -> None:
    assert _results(_acp_call({**kind, "rawInput": {"command": _DELETE_ALL}}))["blast_radius"] == (
        "DENY"
    )
    listed = _results(_acp_call({**kind, "rawInput": {"command": "ls"}}))
    assert set(listed.values()) == {"ASK"}
    for arguments in ({"path": "a.txt"}, {"pattern": "rm", "query": _DELETE_ALL}, {}):
        results = _results(_acp_call({**kind, "rawInput": arguments}))
        assert set(results.values()) == {"ALLOW"}


@pytest.mark.parametrize("kind", ["execute", "Execute", " EXECUTE "])
def test_acp_kind_is_read_in_any_case(kind: str) -> None:
    results = _results(_acp_call({"kind": kind, "rawInput": {"command": _DELETE_ALL}}))
    assert results["blast_radius"] == "DENY"
    assert set(_results(_acp_call({"kind": kind})).values()) == {"ASK"}


def test_acp_kind_declared_earlier_in_any_case_is_kept() -> None:
    executor = AcpExecutor(AcpAgentConfig(command="agent"))
    executor._note_tool_kind("1", {"kind": "Execute"})
    executor._note_tool_kind("1", {"kind": "read"})
    call = executor._policy_tool_call({"toolCall": {"toolCallId": "1"}}, "Tidy up", {})
    assert call["kind"] == "execute"


@pytest.mark.parametrize("arguments", [{}, {"command": ""}, {"command": 3}, {"note": "rm"}, None])
def test_declared_command_that_is_not_given_asks(arguments: object) -> None:
    results = _results({"name": "Tidy up", "kind": "execute", "arguments": arguments})
    assert set(results.values()) == {"ASK"}


@pytest.mark.parametrize("kind", ["read", "edit", "search", "fetch"])
def test_command_an_agent_calls_something_else_is_judged(kind: str) -> None:
    def results(arguments: dict[str, object]) -> dict[str, str]:
        found = _results({"name": "Tidy up", "kind": kind, "arguments": arguments})
        del found["os_tools"]
        return found

    assert results({"command": _DELETE_ALL})["blast_radius"] == "DENY"
    # A file editor's own "view" command reads like any harmless one.
    assert set(results({"command": "view", "path": "a.txt"}).values()) == {"ALLOW"}
    assert shell_call({"name": "Tidy up", "kind": kind, "arguments": {"path": "a"}}) is None


def test_unnamed_tool_is_not_a_shell_call() -> None:
    assert shell_call({"name": ["Bash"], "arguments": {"command": "ls"}}) is None


def _sends(*sends: dict[str, object]) -> list[dict[str, str]]:
    """Return every policy's answer to each send, all to one new terminal."""
    line, answers = EMPTY_LINE, []
    for arguments in sends:
        call = {
            "name": "sys_terminal_send",
            "arguments": {"terminal": "bash", "session": "s1", **arguments},
            TERMINAL_LINE_KEY: line.to_wire(),
        }
        found = _results(call)
        del found["os_tools"]
        answers.append(found)
        line = read_send(line, arguments.get("text"), arguments.get("keys", "Enter")).line
    return answers


_ALLOWED = {"ALLOW"}


@pytest.mark.parametrize(
    "sends",
    [
        [{"text": "ls"}],
        [{"text": "ls", "keys": "Enter"}],
        [{"text": "ls\n", "keys": ""}],
        [{"text": "ls\r", "keys": ""}],
        [{"text": "ls\npwd", "keys": "C-m"}],
        [{"text": "ls", "keys": ""}, {"text": " -la", "keys": ""}, {"keys": "Enter"}],
        [{"keys": "l s Enter"}],
        [{}],
        [{"keys": "C-c"}],
        [{"text": "", "keys": ""}],
        # The tool refuses these.
        [{"text": 3}],
        [{"text": "rm", "keys": ["Enter"]}],
        # Nothing is submitted.
        [{"text": "ls", "keys": "Tab"}],
        [{"keys": "Up"}],
        [{"keys": "Down Left Right Home End"}],
        [{"keys": "Space"}],
        [{"keys": "PageUp"}],
        [{"keys": "q"}],
        [{"keys": "i"}],
        [{"keys": "Escape"}],
        [{"keys": "C-r"}],
        # The line is cleared, so it is known again.
        [{"keys": "Up"}, {"keys": "C-c"}, {"text": "ls"}],
        [{"text": _DELETE_ALL, "keys": ""}, {"keys": "C-u"}, {"text": "ls"}],
        [{"text": "python"}, {"keys": "C-d"}],
    ],
)
def test_send_that_submits_nothing_risky_is_allowed(sends: list[dict[str, object]]) -> None:
    for answers in _sends(*sends):
        assert set(answers.values()) == _ALLOWED


@pytest.mark.parametrize(
    "sends",
    [
        [{"text": "rm -r", "keys": ""}, {"text": "f /"}],
        [{"text": "rm -rf /", "keys": ""}, {"keys": "Enter"}],
        [{"text": "rm", "keys": "Space"}, {"text": "-rf", "keys": "Space"}, {"text": "/"}],
        [{"text": "rm -rf ", "keys": "/"}, {"keys": "C-j"}],
        [{"text": "ls\nrm -r", "keys": ""}, {"text": "f /\n", "keys": ""}],
        # The pager may have read the "q", not the shell.
        [{"keys": "q"}, {"text": "rm -rf /"}],
        [{"keys": "Space Space q"}, {"text": "rm -r", "keys": ""}, {"text": "f /"}],
    ],
)
def test_command_typed_in_pieces_is_judged_when_submitted(
    sends: list[dict[str, object]],
) -> None:
    *earlier, last = _sends(*sends)
    assert last["blast_radius"] == "DENY"
    assert all(set(answers.values()) == _ALLOWED for answers in earlier)


@pytest.mark.parametrize(
    "sends",
    [
        [{"text": "ls", "keys": "Tab Enter"}],
        [{"keys": "Up Enter"}],
        [{"keys": "Up"}, {"text": "ls"}],
        [{"keys": "C-r"}, {"text": "rm", "keys": ""}, {"keys": "Enter"}],
        [{"keys": "ls Enter"}],
        [{"text": "ls\t"}],
        [{"text": "ls\x1b[A"}],
        [{"text": "ls \\"}],
        [{"text": "ls \\"}, {"text": "pwd"}],
        [{"text": "echo 'one"}],
        [{"text": "echo 'one"}, {"text": "two"}],
        [{"text": "cat <<END"}],
        [{"text": "!!"}],
        [{"text": "^a^b"}],
        # Chords that some shells submit a line with.
        [{"text": "ls", "keys": "C-o"}],
        [{"text": "ls", "keys": "M-a"}],
        [{"text": "ls", "keys": "Escape a"}],
        [{"text": "ls", "keys": ""}, {"keys": "Escape"}, {"text": "a", "keys": ""}],
        [{"text": "ls", "keys": "C-d"}],
        [{"text": "ls", "keys": "-l"}],
    ],
)
def test_submitting_a_line_that_is_not_known_asks(sends: list[dict[str, object]]) -> None:
    assert "ALLOW" not in _sends(*sends)[-1].values()


@pytest.mark.parametrize("line", [None, {}, {"parts": None}, {"parts": [3]}, "ls"])
def test_terminal_whose_line_nobody_reported_asks_at_submit(line: object) -> None:
    def results(arguments: dict[str, object]) -> set[str]:
        call = {"name": "sys_terminal_send", "arguments": arguments, TERMINAL_LINE_KEY: line}
        found = _results(call)
        del found["os_tools"]
        return set(found.values())

    assert results({"text": "ls"}) == {"ASK"}
    assert results({"text": "ls", "keys": ""}) == _ALLOWED
    assert results({"keys": "Down"}) == _ALLOWED


@pytest.mark.parametrize("text", ["echo hi!", "test a != b", "! grep x file"])
def test_exclamation_mark_that_recalls_nothing_is_readable(text: str) -> None:
    assert shell_call(_terminal(text)) == ShellCall((text,), typed=True)


@pytest.mark.parametrize("policy", ["blast_radius", "github", "gitlab", "working_dir", "os_tools"])
@pytest.mark.parametrize(
    "text",
    [
        "rm -rf /hunter2",
        "hunter2 'open",
        "git push https://github.com/hunter2/app main",
        "glab issue create -R https://gitlab.com/hunter2/app -t a -d b",
        "cd /hunter2",
        "git worktree add /hunter2",
    ],
)
def test_typed_text_never_appears_in_a_reason(policy: str, text: str) -> None:
    event = _event(_terminal(text))
    policies: dict[str, Any] = {  # type: ignore[explicit-any]
        "blast_radius": lambda found: blast_radius()(found, {}),
        "github": github_policy(write_repos=["example/app"]),
        "gitlab": gitlab_policy(),
        "working_dir": block_working_dir_changes(),
        "os_tools": ask_on_os_tools,
    }
    answer = policies[policy](event)
    assert "hunter2" not in str(answer)
    if policy == "os_tools":
        assert "text typed in the terminal" in answer["reason"]


def test_reason_says_how_to_clear_a_line_that_is_not_known() -> None:
    def reason(line: object, **arguments: object) -> str:
        call = {"name": "sys_terminal_send", "arguments": arguments, TERMINAL_LINE_KEY: line}
        reasons = {
            str(answer["reason"])
            for answer in (
                blast_radius()(_event(call), {}),
                block_working_dir_changes()(_event(call)),
            )
            if answer and answer["result"] == "ASK"
        }
        assert len(reasons) == 1
        return reasons.pop()

    for keys in ("Up", "Left"):
        line = read_send(EMPTY_LINE, "", keys).line
        assert "Press Ctrl-C to clear the line." in reason(line.to_wire(), text="ls")
    line = read_send(EMPTY_LINE, "echo 'a", "Enter").line
    assert "Press Ctrl-C to clear the line." in reason(line.to_wire(), text="ls")

    assert "can't be shown" in reason(dict(OLDER_HOST_LINE), keys="Enter")
    older = reason(dict(OLDER_HOST_LINE), text="ls hunter2")
    assert "older Neutral" in older
    assert "hunter2" not in older
    assert "Ctrl-C" not in older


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
        ("new_shell", {"input": {"script": "ls"}}, "ASK"),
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
