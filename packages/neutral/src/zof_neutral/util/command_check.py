"""The labels on which a session's runner says how its agent's policy hook is doing."""

from __future__ import annotations

from collections.abc import Mapping
from enum import Enum

from zof_neutral.util.cost_plan import reserved_cost_control_keys

# Names the harness, so it stops counting when the session changes agent. Empty when the hook
# works, except for the harnesses in ``_ON_ONLY_WHEN_SAID``.
HOOK_LABEL_KEY = "zof_neutral.policy_hook_off"
# What to do about it, for people to read.
HOOK_REASON_LABEL_KEY = "zof_neutral.policy_hook_off_reason"

# Asks only whether any policy applies to a session. An older server refuses it, and an answer
# without ``policy_applies`` counts as yes.
POLICY_LOOKUP_PHASE = "PHASE_POLICY_LOOKUP"

_CAN_FAIL_SUFFIX = ":can-fail"
_ON_SUFFIX = ":on"
# Older runners don't check these agents' commands, nor say so. Only a runner's word counts.
_ON_ONLY_WHEN_SAID = frozenset({"codex"})


class HookState(Enum):
    """Whether the hook that checks an agent's commands first is working."""

    ON = "on"
    # It is there, but the agent may run a command when the hook itself fails.
    CAN_FAIL = "can fail"
    OFF = "off"


def hook_label(harness: str, state: HookState) -> str:
    """Return the label that says *harness*'s hook is in *state*."""
    if state is HookState.ON:
        return harness + _ON_SUFFIX if harness in _ON_ONLY_WHEN_SAID else ""
    return harness if state is HookState.OFF else harness + _CAN_FAIL_SUFFIX


def read_hook_label(label: str | None, harness: str) -> HookState:
    """Read back :func:`hook_label`; one about another harness says nothing."""
    for state in (HookState.OFF, HookState.CAN_FAIL):
        if harness and label == hook_label(harness, state):
            return state
    if harness in _ON_ONLY_WHEN_SAID and label != hook_label(harness, HookState.ON):
        return HookState.OFF
    return HookState.ON


def runner_written_keys(labels: Mapping[str, str]) -> tuple[str, ...]:
    """Return the keys in *labels* that only the session's runner may write."""
    hook = tuple(key for key in (HOOK_LABEL_KEY, HOOK_REASON_LABEL_KEY) if key in labels)
    return (*reserved_cost_control_keys(labels), *hook)
