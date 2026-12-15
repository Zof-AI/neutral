"""Adding a policy a bearer token may add never weakens a stricter one, at any level."""

from __future__ import annotations

import ast
import importlib
import inspect
import textwrap
from collections.abc import Iterator
from typing import Any

import pytest

from zof_neutral.policies.registry import RESTRICT_ONLY_HANDLERS, is_registered_handler
from zof_neutral.policies.registry import load_registry as load_policy_registry
from zof_neutral.policies.types import EvaluationContext
from zof_neutral.runtime.policies.builder import (
    build_policy_engine,
    invalidate_default_policy_specs_cache,
    invalidate_session_policy_specs_cache,
)
from zof_neutral.runtime.policies.engine import PolicyEngine
from zof_neutral.spec.types import (
    AgentSpec,
    FunctionPolicySpec,
    FunctionRef,
    GuardrailsSpec,
    Phase,
    PolicyAction,
    StateUpdate,
    StateUpdateAction,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore

_LIMIT = "zof_neutral.policies.builtins.safety.max_tool_calls_per_session"
_PARAMS: dict[str, dict[str, Any]] = {
    "cost_budget": {"max_cost_usd": 5},
    "subagent_cost_budget": {"max_cost_usd": 5},
    "max_tool_calls_per_session": {"limit": 100},
    "block_skills": {"blocked": ["deploy"]},
    "room_ask_read_only": {"workspace": "/repo", "harness": "claude-native"},
}
_STRICTNESS = {PolicyAction.ALLOW: 0, PolicyAction.ASK: 1, PolicyAction.DENY: 2}
_SEEN: list[Any] = []


def strict_rule(event: dict[str, Any]) -> dict[str, Any]:
    """Deny one tool and ask for another, recording what reaches this policy."""
    _SEEN.append(event.get("data"))
    data = event.get("data")
    name = data.get("name") if isinstance(data, dict) else None
    result = {"Write": "DENY", "WebFetch": "ASK"}.get(str(name), "ALLOW")
    return {"result": result, "reason": "strict"}


POLICY_REGISTRY = [{"handler": f"{__name__}.strict_rule"}]


@pytest.fixture(autouse=True)
def _registered() -> Iterator[None]:
    load_policy_registry(extra_modules=[__name__])
    yield
    load_policy_registry()


def _results_written_by(handler: str) -> Iterator[tuple[ast.Dict, set[str]]]:
    """Every result a policy's code builds, with its keys; fails on one changed afterwards."""
    module_name, name = handler.rsplit(".", 1)
    module = importlib.import_module(module_name)
    # Modules that also hold other policies are read one function at a time.
    shared = module_name.rsplit(".", 1)[-1] in {"cost", "orchestration", "safety"}
    source = inspect.getsource(getattr(module, name) if shared else module)
    for node in ast.walk(ast.parse(textwrap.dedent(source))):
        if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            key = node.slice.value if isinstance(node.slice, ast.Constant) else None
            assert key not in {"data", "set_labels", "state_updates"}, handler
        if isinstance(node, ast.Dict):
            keys = {str(k.value) for k in node.keys if isinstance(k, ast.Constant)}
            if "result" in keys:
                yield node, keys


@pytest.mark.parametrize("handler", sorted(RESTRICT_ONLY_HANDLERS))
def test_it_changes_nothing_another_policy_reads(handler: str) -> None:
    assert is_registered_handler(handler)
    for node, keys in _results_written_by(handler):
        assert not keys & {"data", "set_labels"}
        if "state_updates" in keys and handler != _LIMIT:
            # Held back until a person approves the ASK.
            fields = dict(zip(node.keys, node.values, strict=True))
            result = next(
                v for k, v in fields.items() if isinstance(k, ast.Constant) and k.value == "result"
            )
            assert isinstance(result, ast.Constant) and result.value == "ASK"


_CALLS = [
    EvaluationContext(
        phase=Phase.TOOL_CALL, content={"name": name, "arguments": args}, tool_name=name
    )
    for name, args in (
        ("Write", {"file_path": "/repo/a.py", "content": "x"}),
        ("WebFetch", {"url": "https://example.com"}),
        ("Bash", {"command": "ls"}),
        ("Read", {"file_path": "/repo/a.py"}),
    )
]


@pytest.mark.asyncio
@pytest.mark.parametrize("level", ["session", "root", "agent", "server"])
@pytest.mark.parametrize("handler", sorted(RESTRICT_ONLY_HANDLERS))
async def test_a_stricter_policy_still_decides(handler: str, level: str, db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    policies = SqlAlchemyPolicyStore(db_uri)
    root = conversations.create_conversation()
    session = (
        conversations.create_conversation(parent_conversation_id=root.id, title="child")
        if level == "root"
        else root
    )
    strict = f"{__name__}.strict_rule"
    guardrails = None
    if level == "agent":
        guardrails = GuardrailsSpec(
            policies=[
                FunctionPolicySpec(name="strict", on=None, function=FunctionRef(path=strict))
            ]
        )
    elif level == "server":
        policies.create_default("a" * 32, "strict", "python", strict)
    else:
        policies.create("a" * 32, root.id, "strict", "python", strict)

    async def decide() -> list[tuple[PolicyAction, Any]]:
        invalidate_default_policy_specs_cache()
        for changed in (root.id, session.id):
            invalidate_session_policy_specs_cache(changed)
        decisions = []
        for call in _CALLS:
            engine = build_policy_engine(
                spec=AgentSpec(spec_version=1, name="agent", guardrails=guardrails),
                conversation_id=session.id,
                conversation_store=conversations,
                policy_store=policies,
            )
            _SEEN.clear()
            result = await engine.evaluate(call)
            decisions.append((result.action, list(_SEEN)))
            assert result.data is None
        return decisions

    before = await decide()
    assert [action for action, _ in before[:2]] == [PolicyAction.DENY, PolicyAction.ASK]
    # The same name as the stricter one, so a name can't shadow it either.
    name = "added" if level == "session" else "strict"
    params = _PARAMS.get(handler.rsplit(".", 1)[-1])
    policies.create("b" * 32, session.id, name, "python", handler, factory_params=params)
    for (was, saw), (now, sees) in zip(before, await decide(), strict=True):
        assert _STRICTNESS[now] >= _STRICTNESS[was]
        # A DENY before it ends the evaluation; otherwise it judges the same call.
        assert sees == saw or (now is PolicyAction.DENY and sees == [])


@pytest.mark.parametrize("handler", sorted(RESTRICT_ONLY_HANDLERS))
def test_it_never_judges_what_already_happened(handler: str) -> None:
    """A verdict on a result would keep the policies after it from recording that result."""
    from zof_neutral.policies.function import resolve_function_policy

    params = _PARAMS.get(handler.rsplit(".", 1)[-1])
    spec = FunctionPolicySpec(
        name="added", on=None, function=FunctionRef(path=handler, arguments=params)
    )
    policy = resolve_function_policy(spec)
    config = ({},) if policy._arity >= 2 else ()
    for phase in ("tool_result", "response", "llm_response"):
        for name in ("Bash", "Write", "sys_session_send", "mcp__github__push"):
            event = {
                "type": phase,
                "data": {"result": "ssn 123-45-6789; rm -rf /; git push --force"},
                "target": name,
                "request_data": {"name": name, "arguments": {"command": "rm -rf /"}},
                "session_state": {"_policy_tool_call_count": 10_000},
                "context": {"usage": {"total_cost_usd": 999}, "subtree_usage": {}},
            }
            verdict = policy._callable(event, *config)
            assert verdict is None or verdict == {"result": "ALLOW"}


def test_an_answer_keeps_what_other_calls_stored_while_it_waited(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    session = conversations.create_conversation()
    waiting = build_policy_engine(
        spec=AgentSpec(spec_version=1, name="agent"),
        conversation_id=session.id,
        conversation_store=conversations,
    )
    conversations.set_session_state(session.id, {"_policy_tool_call_count": 8, "risk": 80})
    waiting.apply_state_updates(
        [StateUpdate(key="_policy_tool_call_count", action=StateUpdateAction.SET, value=1)],
        approved=True,
    )
    stored = conversations.get_conversation(session.id)
    assert stored is not None
    assert stored.session_state == {"_policy_tool_call_count": 9, "risk": 80}


@pytest.mark.asyncio
async def test_a_loop_is_still_seen_after_a_late_answer(db_uri: str) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    policies = SqlAlchemyPolicyStore(db_uri)
    session = conversations.create_conversation()
    safety = "zof_neutral.policies.builtins.safety"
    policies.create_default(
        "a" * 32, "loop", "python", f"{safety}.detect_loop", factory_params={"threshold": 3}
    )
    policies.create("b" * 32, session.id, "added", "python", f"{safety}.ask_on_os_tools")

    def engine() -> PolicyEngine:
        invalidate_default_policy_specs_cache()
        invalidate_session_policy_specs_cache(session.id)
        return build_policy_engine(
            spec=AgentSpec(spec_version=1, name="agent"),
            conversation_id=session.id,
            conversation_store=conversations,
            policy_store=policies,
        )

    def call(name: str) -> EvaluationContext:
        content = {"name": name, "arguments": {}}
        return EvaluationContext(phase=Phase.TOOL_CALL, content=content, tool_name=name)

    waiting = engine()
    asked = await waiting.evaluate(call("Bash"))
    assert asked.action is PolicyAction.ASK
    for _ in range(2):
        assert (await engine().evaluate(call("fetch"))).action is PolicyAction.ALLOW
    waiting.apply_state_updates(asked.state_updates, approved=True)
    assert (await engine().evaluate(call("fetch"))).action is PolicyAction.ASK
