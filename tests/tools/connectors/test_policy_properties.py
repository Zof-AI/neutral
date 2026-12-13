from hypothesis import given
from hypothesis import strategies as st

from zof_neutral.tools.connectors.policy import PolicyInput, resolve_tool_policy
from zof_neutral.tools.connectors.types import ConnectorSource, ToolRisk, ToolRule

_rules = st.one_of(st.none(), st.sampled_from(["allow", "ask", "block"]), st.text(max_size=8))
_inputs = st.builds(
    PolicyInput,
    connector_id=st.just("c1"),
    tool=st.text(max_size=8),
    source=st.sampled_from(ConnectorSource),
    known_tool=st.booleans(),
    risk=st.one_of(st.none(), st.sampled_from(ToolRisk)),
    workspace_rule=_rules,
    user_rule=_rules,
    tools_refreshed_at=st.one_of(st.none(), st.integers(0, 2_000_000_000)),
    now=st.integers(0, 2_000_000_000),
    untrusted_in_turn=st.booleans(),
    for_outside_agent=st.booleans(),
)


@given(_inputs)
def test_never_allow_without_explicit_allow(inp: PolicyInput) -> None:
    if resolve_tool_policy(inp).rule == ToolRule.ALLOW:
        assert inp.workspace_rule == "allow"
        assert inp.user_rule in (None, "allow")
        assert inp.known_tool


@given(_inputs)
def test_untrusted_write_never_allow(inp: PolicyInput) -> None:
    if inp.untrusted_in_turn and inp.risk != ToolRisk.READ:
        assert resolve_tool_policy(inp).rule != ToolRule.ALLOW


@given(_inputs)
def test_outside_agent_result_is_allow_or_block(inp: PolicyInput) -> None:
    if inp.for_outside_agent:
        assert resolve_tool_policy(inp).rule in (ToolRule.ALLOW, ToolRule.BLOCK)


@given(_inputs)
def test_deterministic(inp: PolicyInput) -> None:
    assert resolve_tool_policy(inp) == resolve_tool_policy(inp)
