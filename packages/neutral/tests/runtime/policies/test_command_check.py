"""Tests for the lines saying which commands policies can't check."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

import zof_neutral
from zof_neutral.policies.builtins._shell_calls import SHELL_COVERAGE, CommandCheck
from zof_neutral.policies.registry import get_registry, load_registry
from zof_neutral.runtime.policies.command_check import (
    SEVERAL_AGENTS_NOTICE,
    RunningAgent,
    declared_sub_agents,
    judges_commands,
    notice_for,
    policy_notice,
    policy_notice_for_all,
    session_notice,
)
from zof_neutral.spec.types import AgentSpec, ExecutorSpec, FunctionPolicySpec, FunctionRef
from zof_neutral.util.command_check import HookState

_BUILTINS = "zof_neutral.policies.builtins."


@pytest.fixture(autouse=True)
def _registry() -> None:
    load_registry()


def _policy(path: str, arguments: dict[str, object] | None = None) -> FunctionPolicySpec:
    return FunctionPolicySpec(
        name="p", on=None, function=FunctionRef(path=path, arguments=arguments)
    )


@pytest.mark.parametrize("harness", sorted(SHELL_COVERAGE))
def test_a_notice_is_shown_exactly_when_the_mapping_says_so(harness: str) -> None:
    checked = SHELL_COVERAGE[harness].check in (CommandCheck.BEFORE, CommandCheck.NO_SHELL)

    assert (policy_notice(harness) is None) == checked
    assert (session_notice(harness) is None) == checked


@pytest.mark.parametrize(
    "harness",
    sorted(h for h, c in SHELL_COVERAGE.items() if c.check is CommandCheck.NEVER),
)
def test_every_unchecked_agent_is_named(harness: str) -> None:
    assert not (policy_notice(harness) or "").startswith("This agent")


@pytest.mark.parametrize(
    ("harness", "expected"),
    [
        (
            "kimi",
            "Kimi SDK doesn't check with Neutral before running commands, "
            "so this policy can't stop them.",
        ),
        ("goose", "This policy applies only when Goose asks permission."),
        ("acp:custom", "This policy applies only when the agent asks permission."),
        (
            "antigravity-native",
            "Antigravity doesn't check with Neutral before running commands, "
            "so this policy can't stop them.",
        ),
        (
            "someone-elses-harness",
            "This agent doesn't check with Neutral before running commands, "
            "so this policy can't stop them.",
        ),
        (
            None,
            "This agent doesn't check with Neutral before running commands, "
            "so this policy can't stop them.",
        ),
        ("claude_sdk", None),
        ("agents_sdk", None),
        ("opencode", None),
    ],
)
def test_the_line_for_one_agent(harness: str | None, expected: str | None) -> None:
    assert policy_notice(harness) == expected


def test_several_agents_get_one_line_without_names() -> None:
    def notice(*harnesses: str) -> str | None:
        return policy_notice_for_all(map(RunningAgent, harnesses))

    assert notice("claude-native", "pi") is None
    assert notice("claude-native", "kimi") == policy_notice("kimi")
    assert notice("kimi", "goose", "acp") == SEVERAL_AGENTS_NOTICE


@pytest.mark.parametrize(
    ("harness", "name"),
    [
        ("codex", "Codex SDK"),
        ("codex-native", "Codex"),
        ("cursor", "Cursor"),
        ("hermes", "Hermes"),
    ],
)
def test_a_checked_agent_whose_hook_is_off_gets_the_notice(harness: str, name: str) -> None:
    line = f"{name} doesn't check with Neutral before running commands"
    agent = RunningAgent(harness, HookState.OFF, "Upgrade it.")

    assert notice_for([agent]) == f"{line}, so this policy can't stop them. Upgrade it."
    assert notice_for([agent], in_session=True) == (
        f"{line}, so your policies can't stop them. Upgrade it."
    )
    assert policy_notice_for_all([agent]) == notice_for([agent])


def test_a_hook_that_may_fail_is_not_called_off() -> None:
    agent = RunningAgent("cursor", HookState.CAN_FAIL)

    assert notice_for([agent]) == (
        "Cursor may run a command when its check fails, so this policy may not stop every command."
    )


@pytest.mark.parametrize(
    ("harnesses", "expected"),
    [
        (
            ["claude-sdk", "kimi", "kimi"],
            "Kimi SDK doesn't check with Neutral before running commands, "
            "so this policy can't stop them.",
        ),
        (
            ["qwen-native", "goose-native", "claude-sdk", "kimi"],
            "Goose CLI, Kimi SDK and Qwen Code CLI don't check with Neutral before running "
            "commands, so this policy can't stop them.",
        ),
        (
            ["kimi", "goose"],
            "Kimi SDK doesn't check with Neutral before running commands, "
            "so this policy can't stop them. "
            "This policy applies only when Goose asks permission.",
        ),
        (
            ["claude-sdk", "antigravity-native"],
            "Antigravity doesn't check with Neutral before running commands, "
            "so this policy can't stop them.",
        ),
        (["claude-sdk", "pi"], None),
    ],
)
def test_each_unchecked_agent_is_named_once(harnesses: list[str], expected: str | None) -> None:
    assert notice_for([RunningAgent(harness) for harness in harnesses]) == expected


def test_the_same_agents_in_another_order_give_the_same_line() -> None:
    agents = [
        RunningAgent("kimi"),
        RunningAgent("codex-native", HookState.OFF, "Upgrade Codex."),
        RunningAgent(None),
        RunningAgent("hermes", HookState.OFF, "Set a server URL."),
        RunningAgent("goose"),
        RunningAgent("qwen"),
    ]
    lines = {notice_for(order) for order in itertools.permutations(agents)}

    assert lines == {
        "Codex, Hermes, Kimi SDK and another agent don't check with Neutral before running "
        "commands, so this policy can't stop them. Set a server URL. Upgrade Codex. "
        "This policy applies only when Goose and Qwen Code ask permission."
    }


def test_declared_sub_agents_are_found_at_every_level() -> None:
    def agent(harness: str, *children: AgentSpec) -> AgentSpec:
        executor = ExecutorSpec(config={"harness": harness})
        return AgentSpec(spec_version=1, executor=executor, sub_agents=list(children))

    root = agent("claude-sdk", agent("pi", agent("codex")), agent("goose"))

    assert [spec.executor.harness_kind for spec in declared_sub_agents(root)] == [
        "pi",
        "codex",
        "goose",
    ]
    assert list(declared_sub_agents(None)) == []


def test_every_built_in_policy_says_whether_it_judges_commands() -> None:
    assert [e.handler for e in get_registry() if e.judges_commands is None] == []


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        (_policy(_BUILTINS + "orchestration.blast_radius", {}), True),
        (_policy("zof_neutral.inner.nessie.policies.blast_radius", {}), True),
        (_policy("custom_module.guard"), True),
        (_policy(_BUILTINS + "safety.block_skills", {"blocked": ["deploy"]}), False),
        (
            _policy(_BUILTINS + "risk_score.risk_score_policy", {"tool_points": {"fetch": 5}}),
            False,
        ),
        (_policy(_BUILTINS + "risk_score.risk_score_policy", {"tool_points": {"Bash": 5}}), True),
    ],
    ids=["shell", "old-path", "custom", "skills", "risk-other-tools", "risk-on-shell"],
)
def test_which_policies_judge_commands(policy: FunctionPolicySpec, expected: bool) -> None:
    assert judges_commands(policy) is expected


def test_every_cli_of_a_partly_checked_agent_shows_the_line() -> None:
    harnesses = Path(zof_neutral.__file__).parent / "harnesses"
    unchecked = [
        source
        for harness in SHELL_COVERAGE
        if policy_notice(harness)
        and (source := harnesses / harness.replace("-", "_") / "main.py").exists()
    ]

    assert unchecked
    assert [str(p) for p in unchecked if "echo_command_check_notice(" not in p.read_text()] == []
