"""Says when an agent can run commands that the policies on it don't check first."""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import NamedTuple

from zof_neutral.errors import ZofNeutralError
from zof_neutral.harness_aliases import canonicalize_harness
from zof_neutral.policies.builtins._shell import SHELL_TOOLS
from zof_neutral.policies.builtins._shell_calls import SHELL_COVERAGE, CommandCheck
from zof_neutral.policies.registry import get_entry
from zof_neutral.runtime.agent_cache import AgentCache
from zof_neutral.runtime.policies.builder import (
    policy_specs_in_force,
    resolve_sub_agent_spec,
    session_harness,
)
from zof_neutral.spec.types import AgentSpec, FunctionPolicySpec, PolicySpec
from zof_neutral.stores import AgentStore
from zof_neutral.stores.entities import Conversation
from zof_neutral.stores.policy_store import PolicyStore
from zof_neutral.util.command_check import HOOK_OFF_LABEL_KEY

_logger = logging.getLogger(__name__)

SEVERAL_AGENTS_NOTICE = (
    "Some agents in use here aren't fully checked, so this policy can't stop every command."
)

# Executor types that name a harness by an older id.
_EXECUTOR_HARNESSES = {"claude_sdk": "claude-sdk", "agents_sdk": "openai-agents"}


class RunningAgent(NamedTuple):
    """The harness a session runs, and whether its runner said its policy hook is off."""

    harness: str | None
    hook_off: bool = False


def policy_notice(harness: str | None, *, hook_off: bool = False) -> str | None:
    """
    Say what one policy can't do about the commands *harness* runs.

    :param harness: The harness, e.g. ``"codex"``. One the mapping doesn't know counts as
        unchecked.
    :param hook_off: Whether the hook that checks them isn't running.
    :returns: One line, or ``None`` when every command is checked before it runs.
    """
    check, name = _check_and_name(harness, hook_off)
    if check is CommandCheck.NEVER:
        return f"{_unchecked(name)}, so this policy can't stop them."
    if check is CommandCheck.WHEN_ASKED:
        return f"This policy applies only when {name or 'the agent'} asks permission."
    if check is CommandCheck.AFTER:
        return "This policy can only warn after a command has run."
    return None


def session_notice(harness: str | None, *, hook_off: bool = False) -> str | None:
    """Say what the policies on a session can't do; :func:`policy_notice` for them all."""
    check, name = _check_and_name(harness, hook_off)
    if check is CommandCheck.NEVER:
        return f"{_unchecked(name)}, so your policies can't stop them."
    if check is CommandCheck.WHEN_ASKED:
        return f"Your command policies apply only when {name or 'the agent'} asks permission."
    if check is CommandCheck.AFTER:
        return "Your command policies can only warn after a command has run."
    return None


def policy_notice_for_all(agents: Iterable[RunningAgent]) -> str | None:
    """Say in one line what a policy can't do across every agent in *agents*."""
    notices = {
        notice
        for agent in agents
        if (notice := policy_notice(agent.harness, hook_off=agent.hook_off))
    }
    return notices.pop() if len(notices) == 1 else SEVERAL_AGENTS_NOTICE if notices else None


def judges_commands(policy: PolicySpec) -> bool:
    """
    Whether *policy* decides about shell commands.

    A policy that doesn't say, such as a custom one, may, so it counts.
    """
    if not isinstance(policy, FunctionPolicySpec) or policy.function is None:
        return True
    entry = get_entry(policy.function.path)
    if entry is None or entry.judges_commands is not False:
        return True
    return _names_a_shell_tool(policy.function.arguments)


def session_command_check(
    *,
    spec: AgentSpec | None,
    conversation: Conversation,
    default_policies: list[PolicySpec] | None,
    policy_store: PolicyStore | None,
) -> dict[str, str | None] | None:
    """
    Describe how far command policies reach in one session.

    :param spec: The session's agent spec, or ``None`` when it can't be loaded.
    :returns: ``None`` when the agent is fully checked, else ``policy_notice`` for a policy being
        added and ``session_notice``, which is ``None`` unless a policy that judges commands is
        in force.
    """
    harness, hook_off = running_agent(conversation, spec)
    notice = policy_notice(harness, hook_off=hook_off)
    # A session with neither runs no agent.
    if notice is None or (harness is None and conversation.agent_id is None):
        return None
    try:
        in_force = policy_specs_in_force(
            spec=spec,
            conversation=conversation,
            default_policies=default_policies,
            policy_store=policy_store,
        )
        judged = any(judges_commands(policy) for policy in in_force)
    except ZofNeutralError:
        # A stored policy that can't be loaded may be one that judges commands.
        judged = True
    in_session = session_notice(harness, hook_off=hook_off) if judged else None
    return {"policy_notice": notice, "session_notice": in_session}


def running_agent(conversation: Conversation, spec: AgentSpec | None) -> RunningAgent:
    """Find what a session runs, from its own spec when it is a sub-agent."""
    child = resolve_sub_agent_spec(spec, conversation) if spec is not None else None
    harness = session_harness(conversation, child or spec)
    reported = conversation.labels.get(HOOK_OFF_LABEL_KEY)
    return RunningAgent(harness, bool(reported) and reported == _canonical(harness))


def load_agent_spec(
    agent_id: str | None, agent_store: AgentStore, agent_cache: AgentCache | None
) -> AgentSpec | None:
    """Load an agent's spec, or ``None`` when it can't be, which counts as unchecked."""
    agent = agent_store.get(agent_id) if agent_id is not None else None
    if agent is None or agent_cache is None:
        return None
    try:
        return agent_cache.load(
            agent.id, agent.bundle_location, expand_env=agent.operator_authored
        ).spec
    except Exception:
        _logger.debug("Could not load agent %r for its command check", agent_id, exc_info=True)
        return None


def _canonical(harness: str | None) -> str:
    return _EXECUTOR_HARNESSES.get(harness or "") or canonicalize_harness(harness) or ""


def _check_and_name(harness: str | None, hook_off: bool) -> tuple[CommandCheck, str | None]:
    from zof_neutral.harness_plugins import harness_labels

    known = _canonical(harness)
    coverage = SHELL_COVERAGE.get(known)
    if coverage is None:
        return CommandCheck.NEVER, harness_labels().get(known)
    check = CommandCheck.NEVER if hook_off else coverage.check
    return check, coverage.name or harness_labels().get(known)


def _unchecked(name: str | None) -> str:
    return f"{name or 'This agent'} doesn't check with Neutral before running commands"


def _names_a_shell_tool(value: object) -> bool:
    if isinstance(value, str):
        return value in SHELL_TOOLS
    if isinstance(value, dict):
        return any(map(_names_a_shell_tool, (*value.keys(), *value.values())))
    return isinstance(value, list | tuple) and any(map(_names_a_shell_tool, value))
