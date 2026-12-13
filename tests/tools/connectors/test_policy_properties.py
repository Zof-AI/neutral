from hypothesis import given, settings
from hypothesis import strategies as st

from zof_neutral.tools.connectors.policy import (
    TOOL_LIST_MAX_AGE_S,
    PolicyInput,
    resolve_tool_policy,
)
from zof_neutral.tools.connectors.types import ConnectorSource, ToolRisk, ToolRule

_rules = st.one_of(
    st.sampled_from(["allow", "allow", "allow", "ask", "block"]),
    st.none(),
    st.text(max_size=8),
)


@st.composite
def _inputs(draw: st.DrawFn) -> PolicyInput:
    now = draw(st.integers(TOOL_LIST_MAX_AGE_S * 2, 2_000_000_000))
    refreshed = draw(
        st.one_of(
            st.integers(0, TOOL_LIST_MAX_AGE_S).map(lambda age: now - age),
            st.integers(0, TOOL_LIST_MAX_AGE_S * 2).map(lambda age: now - age),
            st.just(None),
        )
    )
    return PolicyInput(
        connector_id="c1",
        tool=draw(st.text(max_size=8)),
        source=draw(st.sampled_from(ConnectorSource)),
        known_tool=draw(st.sampled_from([True, True, True, False])),
        risk=draw(st.one_of(st.none(), st.sampled_from(ToolRisk))),
        workspace_rule=draw(_rules),
        user_rule=draw(st.one_of(st.none(), st.none(), _rules)),
        tools_refreshed_at=refreshed,
        now=now,
        untrusted_in_turn=draw(st.booleans()),
        for_outside_agent=draw(st.booleans()),
    )


def test_generator_reaches_allow_and_ask() -> None:
    seen: set[ToolRule] = set()

    @settings(max_examples=300, database=None, derandomize=True)
    @given(_inputs())
    def collect(inp: PolicyInput) -> None:
        seen.add(resolve_tool_policy(inp).rule)

    collect()
    assert seen == {ToolRule.ALLOW, ToolRule.ASK, ToolRule.BLOCK}


@given(_inputs())
def test_never_allow_without_explicit_allow(inp: PolicyInput) -> None:
    if resolve_tool_policy(inp).rule == ToolRule.ALLOW:
        assert inp.workspace_rule == "allow"
        assert inp.user_rule in (None, "allow")
        assert inp.known_tool


@given(_inputs())
def test_untrusted_write_never_allow(inp: PolicyInput) -> None:
    if inp.untrusted_in_turn and inp.risk != ToolRisk.READ:
        assert resolve_tool_policy(inp).rule != ToolRule.ALLOW


@given(_inputs())
def test_outside_agent_result_is_allow_or_block(inp: PolicyInput) -> None:
    if inp.for_outside_agent:
        assert resolve_tool_policy(inp).rule in (ToolRule.ALLOW, ToolRule.BLOCK)


@given(_inputs())
def test_deterministic(inp: PolicyInput) -> None:
    assert resolve_tool_policy(inp) == resolve_tool_policy(inp)
