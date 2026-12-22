"""A shell command OpenCode asks about is judged by its parts and by its exact text."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from zof_neutral.harnesses.opencode_native.permissions import (
    normalize_for_policy,
    parse_permission_request,
)
from zof_neutral.policies.builtins.cel import cel_policy
from zof_neutral.policies.builtins.github import github_policy
from zof_neutral.policies.builtins.orchestration import blast_radius
from zof_neutral.policies.builtins.working_dir import block_working_dir_changes
from zof_neutral.policies.function import FunctionPolicy
from zof_neutral.policies.types import EvaluationContext, PolicyResult
from zof_neutral.runtime.policies.engine import PolicyEngine
from zof_neutral.spec.types import FunctionPolicySpec, FunctionRef, Phase, PolicyAction
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_CEL = (
    'event.type == "tool_call" && event.data.arguments.command.matches("(?m)^(rm|curl) ")'
    ' ? {"result": "DENY"} : null'
)


def _engine(store: SqlAlchemyConversationStore, evaluate: Callable[..., Any]) -> PolicyEngine:
    spec = FunctionPolicySpec(name="p", on=None, function=FunctionRef(path="test.not.used"))
    return PolicyEngine(
        policies=[FunctionPolicy(spec, evaluate)],
        label_defs={},
        ask_timeout=60,
        conversation_id=store.create_conversation().id,
        conversation_store=store,
        initial_labels={},
    )


async def _judge(
    engine: PolicyEngine, exact: str | None, parts: list[str], harness: str = "opencode-native"
) -> PolicyResult:
    request = parse_permission_request({"id": "per_1", "action": "shell", "resources": parts})
    assert request is not None
    asked = normalize_for_policy(
        request, zof_neutral_session_id="c", workspace=None, shell_command=exact
    )
    content = {"name": "shell", "arguments": asked["arguments"]}
    return await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL, content=content, tool_name="shell", harness=harness
        )
    )


_PUSH = "git push https://github.com/z/z main"


@pytest.mark.parametrize(
    ("policy", "exact", "parts"),
    [
        (blast_radius(), "(rm -rf /)", ["rm -rf /"]),
        (blast_radius(), "echo $(rm -rf /)", ["echo $(rm -rf /)", "rm -rf /"]),
        (blast_radius(), "sleep 1 & rm -rf /", ["sleep 1", "rm -rf /"]),
        (github_policy(write_repos=["a/b"]), f"if true; then {_PUSH}; fi", ["true", _PUSH]),
        (block_working_dir_changes(), "if true; then cd /etc; fi", ["true", "cd /etc"]),
        (cel_policy(expression=_CEL), "ls; rm -rf /", ["ls", "rm -rf /"]),
    ],
)
async def test_nested_parts_are_still_refused(
    conversation_store: SqlAlchemyConversationStore,
    policy: Callable[..., Any],
    exact: str,
    parts: list[str],
) -> None:
    result = await _judge(_engine(conversation_store, policy), exact, parts)
    assert result.action == PolicyAction.DENY


async def test_what_only_the_exact_command_shows_is_refused_too(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    piped = cel_policy(
        expression='event.data.arguments.command.contains("| tee") ? {"result": "DENY"} : null'
    )
    engine = _engine(conversation_store, piped)
    parts = ["curl u", "tee f"]
    assert (await _judge(engine, "curl u | tee f", parts)).action == PolicyAction.DENY
    assert (await _judge(engine, None, parts)).action == PolicyAction.ALLOW


async def test_one_call_counts_once_and_names_the_exact_command(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    def count(event: Any) -> dict[str, Any]:
        assert "exact_command" not in event["data"]["arguments"]
        updates = [{"key": "calls", "action": "increment", "value": 1}]
        return {"result": "ALLOW", "state_updates": updates}

    counted = await _judge(_engine(conversation_store, count), "a && b", ["a", "b"])
    assert len(counted.state_updates or []) == 1
    asked = await _judge(
        _engine(conversation_store, blast_radius()), "ls && git push", ["ls", "git push"]
    )
    assert asked.action == PolicyAction.ASK
    assert "ls && git push" in str(asked.reason)


async def test_another_harness_cannot_send_a_second_command(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    seen: list[Any] = []

    def record(event: Any) -> None:
        seen.append(event["data"]["arguments"])

    await _judge(_engine(conversation_store, record), "ls", ["rm x"], harness="codex-native")
    assert seen == [{"command": "rm x", "exact_command": "ls"}]
