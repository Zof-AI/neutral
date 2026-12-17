"""Built-in policy functions shipped with Zof Neutral.

Each submodule exports a ``POLICY_REGISTRY`` list — a catalog of
policy callables with their handler paths, descriptions, and
parameter schemas. The server discovers these at startup and
exposes them via ``GET /v1/policy-registry`` so users can browse
available policies and attach them to sessions.

The ``POLICY_REGISTRY`` convention::

    POLICY_REGISTRY = [
        {
            "handler": "zof_neutral.policies.builtins.safety.max_tool_calls_per_session",
            "kind": "factory",  # called with factory_params to produce evaluator
            "description": "Limits tool calls per session",
            "params_schema": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Max calls allowed per turn",
                        "default": 10,
                    }
                },
                "required": ["limit"],
            },
        },
    ]

Modules to scan are listed in :data:`BUILTIN_POLICY_MODULES`.
"""

from __future__ import annotations

# Modules scanned at startup for POLICY_REGISTRY entries.
# Add new builtin modules here.
BUILTIN_POLICY_MODULES = [
    "zof_neutral.policies.builtins.safety",
    "zof_neutral.policies.builtins.cost",
    "zof_neutral.policies.builtins.google",
    "zof_neutral.policies.builtins.github",
    "zof_neutral.policies.builtins.gitlab",
    "zof_neutral.policies.builtins.working_dir",
    "zof_neutral.policies.builtins.risk_score",
    "zof_neutral.policies.builtins.routing",
    "zof_neutral.policies.builtins.cel",
    "zof_neutral.policies.builtins.prompt",
    "zof_neutral.policies.builtins.context",
    "zof_neutral.policies.builtins.orchestration",
    "zof_neutral.policies.builtins.room_ask",
    # Legacy alias module — registers old zof_neutral.inner.nessie.policies.*
    # handler paths so deployed bundles that pre-date the rename still work.
    "zof_neutral.inner.nessie.policies",
]
