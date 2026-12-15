"""The Control Plane's policy verdict is parsed at the boundary; anything else is unknown."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import pytest

from zof_neutral.server import zof_policy_verdict
from zof_neutral.server.zof_policy_verdict import (
    CheckSubject,
    Decided,
    NoVerdict,
    PolicyVerdict,
    VerdictAnswer,
    parse_verdict,
    policy_verdict,
)

_SUBJECT = CheckSubject(
    workspace_id=1,
    room_id="room",
    repo="example/checkout",
    commit="ab" * 20,
    run_id="arun_" + "A" * 26,
    status="passed",
)
_DECISION = {
    "schema_version": 1,
    "run_id": _SUBJECT.run_id,
    "commit": _SUBJECT.commit,
    "verdict": "block",
    "decided_at": "2026-12-11T12:00:00+00:00",
}


def test_a_decision_on_this_run_is_the_verdict() -> None:
    assert parse_verdict(200, _DECISION, _SUBJECT) == Decided(
        PolicyVerdict(
            verdict="block",
            source="control_plane",
            decided_at=datetime(2026, 12, 11, 12, tzinfo=UTC),
        )
    )
    with_id = parse_verdict(200, {**_DECISION, "decision_id": "dec_9"}, _SUBJECT)
    assert isinstance(with_id, Decided) and with_id.verdict.decision_id == "dec_9"
    assert with_id.verdict.source == "control_plane"


@pytest.mark.parametrize(
    ("status", "payload", "problem"),
    [
        (404, {"code": "no_decision"}, "no_decision"),
        (404, {"code": "room_not_bound"}, "invalid_answer"),
        (500, _DECISION, "invalid_answer"),
        (200, None, "invalid_answer"),
        (200, [], "invalid_answer"),
        (200, {**_DECISION, "schema_version": 2}, "invalid_answer"),
        (200, {**_DECISION, "run_id": "arun_" + "B" * 26}, "invalid_answer"),
        (200, {**_DECISION, "commit": "cd" * 20}, "invalid_answer"),
        (200, {**_DECISION, "verdict": "approved"}, "invalid_answer"),
        (200, {**_DECISION, "verdict": None}, "invalid_answer"),
        (200, {**_DECISION, "decided_at": "yesterday"}, "invalid_answer"),
        (200, {**_DECISION, "decided_at": "2026-12-11T12:00:00"}, "invalid_answer"),
        (200, {**_DECISION, "decided_at": 1765454400}, "invalid_answer"),
        (200, {**_DECISION, "decision_id": ""}, "invalid_answer"),
        (200, {**_DECISION, "decision_id": 7}, "invalid_answer"),
    ],
)
def test_anything_else_is_no_verdict(status: int, payload: object, problem: str) -> None:
    assert parse_verdict(status, payload, _SUBJECT) == NoVerdict(problem)


async def test_no_configured_source_means_null() -> None:
    assert await policy_verdict(_SUBJECT) is None


async def test_a_slow_or_failing_lookup_is_null(monkeypatch: pytest.MonkeyPatch) -> None:
    class Slow:
        async def lookup(self, subject: CheckSubject) -> VerdictAnswer:
            await asyncio.sleep(10)
            return parse_verdict(200, _DECISION, subject)

    class Failing:
        async def lookup(self, subject: CheckSubject) -> VerdictAnswer:
            raise RuntimeError("down")

    monkeypatch.setattr(zof_policy_verdict, "_TIMEOUT_SECONDS", 0.01)
    assert await policy_verdict(_SUBJECT, Slow()) is None
    assert await policy_verdict(_SUBJECT, Failing()) is None


async def test_a_failing_lookup_source_is_null(monkeypatch: pytest.MonkeyPatch) -> None:
    def unconfigurable() -> zof_policy_verdict.PolicyVerdictLookup:
        raise RuntimeError("bad Control Plane settings")

    monkeypatch.setattr(zof_policy_verdict, "lookup_from_env", unconfigurable)
    assert await policy_verdict(_SUBJECT) is None
