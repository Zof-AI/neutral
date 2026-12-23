"""Says when an agent can run commands that the policies on it don't check first."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Iterator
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
from zof_neutral.util.command_check import (
    HOOK_LABEL_KEY,
    HOOK_REASON_LABEL_KEY,
    HookState,
    read_hook_label,
)

_logger = logging.getLogger(__name__)

SEVERAL_AGENTS_NOTICE = (
    "Some agents in use here aren't fully checked, so this policy can't stop every command."
)
UNREAD_AGENTS_NOTICE = (
    "This session has too many agents to look at each, so some may not be checked."
)

# What the ``codex`` agent can't do while Neutral checks its commands.
CODEX_LIMITS_NOTICE = (
    "So that Neutral can check its commands, Codex SDK can't use interactive prompts, and its "
    "background sub-agents can't run commands between turns."
)
CODEX_HOOKS_NOTICE = (
    "Any Codex hooks of yours that run before a tool are off here, because they could change a "
    "command after your policies checked it."
)

# Executor types that name a harness by an older id.
_EXECUTOR_HARNESSES = {"claude_sdk": "claude-sdk", "agents_sdk": "openai-agents"}


class RunningAgent(NamedTuple):
    """
    What a session runs.

    :param harness: Its harness, e.g. ``"codex"``. One the mapping doesn't know counts as
        unchecked.
    :param hook: What its runner said about the hook that checks its commands.
    :param reason: What its runner said to do about a hook that is off.
    """

    harness: str | None
    hook: HookState = HookState.ON
    reason: str = ""


def policy_notice(harness: str | None) -> str | None:
    """Say what one policy can't do about the commands *harness* runs."""
    return notice_for([RunningAgent(harness)])


def session_notice(harness: str | None) -> str | None:
    """Say what the policies on a session can't do about the commands *harness* runs."""
    return notice_for([RunningAgent(harness)], in_session=True)


def notice_for(agents: Collection[RunningAgent], *, in_session: bool = False) -> str | None:
    """
    Say what policies can't do about the commands *agents* run, naming each agent once.

    :param in_session: Whether this is about every policy on a session, not one being added.
    :returns: A sentence for each kind of gap, or ``None`` when every command is checked first.
    """
    found: dict[CommandCheck | HookState, set[str | None]] = {}
    reasons: set[str] = set()
    for agent in agents:
        gap, name = _gap_and_name(agent)
        if gap is None:
            continue
        found.setdefault(gap, set()).add(name)
        if gap is CommandCheck.NEVER and agent.reason:
            reasons.add(agent.reason)
    # Sorted, since a line that only changed its order would show as a new one.
    gaps = {gap: sorted(names, key=lambda name: name or "") for gap, names in found.items()}
    policies = "your policies" if in_session else "this policy"
    lines = []
    if names := gaps.get(CommandCheck.NEVER):
        do = "don't" if len(names) > 1 else "doesn't"
        lines.append(
            f"{_join(names, 'This agent')} {do} check with Neutral before running commands, "
            f"so {policies} can't stop them."
        )
        lines += sorted(reasons)
    if names := gaps.get(HookState.CAN_FAIL):
        its = "their" if len(names) > 1 else "its"
        lines.append(
            f"{_join(names, 'This agent')} may run a command when {its} check fails, "
            f"so {policies} may not stop every command."
        )
    if names := gaps.get(CommandCheck.WHEN_ASKED):
        apply = "Your command policies apply" if in_session else "This policy applies"
        ask = "ask" if len(names) > 1 else "asks"
        lines.append(f"{apply} only when {_join(names, 'the agent')} {ask} permission.")
    if names := gaps.get(CommandCheck.AFTER):
        can = "Your command policies can" if in_session else "This policy can"
        if len(agents) == 1:
            lines.append(f"{can} only warn after a command has run.")
        else:
            has = "have" if len(names) > 1 else "has"
            lines.append(f"{can} only warn after {_join(names, 'the agent')} {has} run a command.")
    return " ".join(lines) or None


def _join(names: list[str | None], unnamed: str) -> str:
    """Join *names* into a phrase; ``None`` is an agent whose name isn't known."""
    known = [name for name in names if name]
    if len(known) < len(names):
        known.append("another agent" if known else unnamed)
    return " and ".join(filter(None, (", ".join(known[:-1]), known[-1])))


def policy_notice_for_all(agents: Iterable[RunningAgent]) -> str | None:
    """Say in one line what a policy can't do across every agent in *agents*."""
    notices = {notice for agent in agents if (notice := notice_for([agent]))}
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


def declared_sub_agents(spec: AgentSpec | None) -> Iterator[AgentSpec]:
    """List the agents that *spec* may start, at every level."""
    for child in spec.sub_agents if spec is not None else ():
        yield child
        yield from declared_sub_agents(child)


def session_command_check(
    *,
    spec: AgentSpec | None,
    conversation: Conversation,
    children: Iterable[tuple[Conversation, AgentSpec | None]] = (),
    more_children: bool = False,
    default_policies: list[PolicySpec] | None,
    policy_store: PolicyStore | None,
) -> dict[str, str | None] | None:
    """
    Describe how far command policies reach in one session.

    :param spec: The session's agent spec, or ``None`` when it can't be loaded.
    :param children: The sessions started under this one, each with its agent's spec. The
        policies on a root session apply to them too.
    :param more_children: Whether there are others that *children* leaves out.
    :returns: ``None`` when there is nothing to say, else ``policy_notice`` for a policy being
        added, ``None`` when every agent is fully checked, and ``session_notice``: the gaps in
        the policies in force, and what an agent can't do because it is checked.
    """

    def in_force(row: Conversation, row_spec: AgentSpec | None) -> list[PolicySpec] | None:
        try:
            return policy_specs_in_force(
                spec=row_spec,
                conversation=row,
                default_policies=default_policies,
                policy_store=policy_store,
            )
        except ZofNeutralError:
            # A stored policy that can't be loaded may be one that judges commands.
            return None

    # Each agent, and whether a policy it doesn't fully follow applies to it.
    agents: list[tuple[RunningAgent, bool]] = []
    limits: dict[str, None] = {}
    here = in_force(conversation, spec)
    for row, row_spec in ((conversation, spec), *children):
        agent = running_agent(row, row_spec)
        # A session with neither runs no agent.
        if agent.harness is not None or row.agent_id is not None:
            policies = here if row is conversation else in_force(row, row_spec)
            agents.append((agent, _falls_short(agent, policies)))
            if _canonical(agent.harness) == "codex" and agent.hook is HookState.ON:
                limits[CODEX_LIMITS_NOTICE] = None
                if policies is None or policies:
                    limits[CODEX_HOOKS_NOTICE] = None
    if conversation.root_conversation_id == conversation.id:
        for child in declared_sub_agents(spec):
            own = (child.guardrails.policies or []) if child.guardrails else []
            agent = RunningAgent(child.executor.harness_kind)
            agents.append((agent, _falls_short(agent, None if here is None else [*here, *own])))
    notice = notice_for([agent for agent, _ in agents])
    in_session = notice_for([agent for agent, short in agents if short], in_session=True)
    if more_children:
        notice = " ".join(filter(None, (notice, UNREAD_AGENTS_NOTICE)))
        if here is None or any(map(judges_commands, here)):
            in_session = " ".join(filter(None, (in_session, UNREAD_AGENTS_NOTICE)))
    in_session = " ".join(filter(None, (in_session, *limits))) or None
    if notice is None and in_session is None:
        return None
    return {"policy_notice": notice, "session_notice": in_session}


def _falls_short(agent: RunningAgent, policies: list[PolicySpec] | None) -> bool:
    """Whether *policies* include one *agent* may not follow; ``None`` is an unreadable list."""
    if policies is None or any(map(judges_commands, policies)):
        return True
    # Without its hook, an agent skips the policies on its other tools too.
    return agent.hook is HookState.OFF and bool(policies)


def running_agent(conversation: Conversation, spec: AgentSpec | None) -> RunningAgent:
    """Find what a session runs, from its own spec when it is a sub-agent."""
    child = resolve_sub_agent_spec(spec, conversation) if spec is not None else None
    harness = session_harness(conversation, child or spec)
    hook = read_hook_label(conversation.labels.get(HOOK_LABEL_KEY), _canonical(harness))
    reason = conversation.labels.get(HOOK_REASON_LABEL_KEY, "") if hook is HookState.OFF else ""
    return RunningAgent(harness, hook, reason)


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


def _gap_and_name(agent: RunningAgent) -> tuple[CommandCheck | HookState | None, str | None]:
    """Return why *agent*'s commands aren't all checked first, if so, and what it is called."""
    from zof_neutral.harness_plugins import harness_labels

    known = _canonical(agent.harness)
    coverage = SHELL_COVERAGE.get(known)
    name = (coverage.name if coverage else "") or harness_labels().get(known)
    if coverage is None or agent.hook is HookState.OFF:
        return CommandCheck.NEVER, name
    if coverage.check in (CommandCheck.BEFORE, CommandCheck.NO_SHELL):
        return (agent.hook if agent.hook is HookState.CAN_FAIL else None), name
    return coverage.check, name


def _names_a_shell_tool(value: object) -> bool:
    if isinstance(value, str):
        return value in SHELL_TOOLS
    if isinstance(value, dict):
        return any(map(_names_a_shell_tool, (*value.keys(), *value.values())))
    return isinstance(value, list | tuple) and any(map(_names_a_shell_tool, value))
