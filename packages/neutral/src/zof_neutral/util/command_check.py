"""The label on which a session's runner says that its policy hook is off."""

from __future__ import annotations

from collections.abc import Mapping

from zof_neutral.util.cost_plan import reserved_cost_control_keys

# Holds the harness whose hook is off, so it stops counting when the session changes agent.
# Empty once the hook works again.
HOOK_OFF_LABEL_KEY = "zof_neutral.policy_hook_off"


def runner_written_keys(labels: Mapping[str, str]) -> tuple[str, ...]:
    """Return the keys in *labels* that only the session's runner may write."""
    hook_off = (HOOK_OFF_LABEL_KEY,) if HOOK_OFF_LABEL_KEY in labels else ()
    return (*reserved_cost_control_keys(labels), *hook_off)
