"""The Control Plane's policy verdict on a Zof check, read at the boundary.

The Control Plane owns company policy and decides pass, hold or block. Neutral never
computes a verdict: it asks, checks the answer, and reports ``None`` whenever there is
no decision or the answer can't be trusted. The verifier's own result stays separate.

The Control Plane call itself plugs in at :func:`lookup_from_env`. Until then
every check reports ``policy_verdict: null``.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Literal, Protocol

from pydantic import AwareDatetime, BaseModel, ConfigDict

_logger = logging.getLogger(__name__)

_DECISION_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_TIMEOUT_SECONDS: Final = 2.0


class PolicyVerdict(BaseModel):
    """A Control Plane decision on one check, as Neutral reports it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    verdict: Literal["pass", "hold", "block"]
    source: Literal["control_plane"]
    decided_at: AwareDatetime
    decision_id: str | None = None


@dataclass(frozen=True)
class CheckSubject:
    """The check a verdict must be about. A verdict for any other run is not this one's."""

    workspace_id: int
    room_id: str
    repo: str
    commit: str
    run_id: str
    status: str
    verification_run_id: str | None = None


@dataclass(frozen=True)
class Decided:
    verdict: PolicyVerdict


@dataclass(frozen=True)
class NoVerdict:
    """No usable decision: none made yet, none configured, or an answer that failed its check."""

    problem: str


type VerdictAnswer = Decided | NoVerdict


class PolicyVerdictLookup(Protocol):
    async def lookup(self, subject: CheckSubject) -> VerdictAnswer: ...


def parse_verdict(status: int, payload: object, subject: CheckSubject) -> VerdictAnswer:
    """The Control Plane's answer, checked at the boundary. Anything unexpected is no verdict.

    Expected: ``200 {"schema_version": 1, "run_id", "commit", "verdict", "decided_at",
    "decision_id"?}`` for a decision on this run, or ``404 {"code": "no_decision"}``.
    """
    if status == 404:
        if isinstance(payload, dict) and payload.get("code") == "no_decision":
            return NoVerdict("no_decision")
        return NoVerdict("invalid_answer")
    if status != 200 or not isinstance(payload, dict):
        return NoVerdict("invalid_answer")
    verdict, decided_at = payload.get("verdict"), payload.get("decided_at")
    decision_id = payload.get("decision_id")
    if (
        payload.get("schema_version") != 1
        or payload.get("run_id") != subject.run_id
        or payload.get("commit") != subject.commit
        or verdict not in ("pass", "hold", "block")
        or not isinstance(decided_at, str)
        or not (
            decision_id is None
            or (isinstance(decision_id, str) and _DECISION_ID.fullmatch(decision_id))
        )
    ):
        return NoVerdict("invalid_answer")
    try:
        when = datetime.fromisoformat(decided_at)
    except ValueError:
        return NoVerdict("invalid_answer")
    if when.tzinfo is None:
        return NoVerdict("invalid_answer")
    return Decided(
        PolicyVerdict(
            verdict=verdict, source="control_plane", decided_at=when, decision_id=decision_id
        )
    )


class NoPolicyDecisions:
    """No Control Plane decision source on this server: every check has no verdict."""

    async def lookup(self, subject: CheckSubject) -> VerdictAnswer:  # noqa: ARG002 — one answer for every check
        return NoVerdict("not_configured")


def lookup_from_env() -> PolicyVerdictLookup:
    """Read at the point of use. The Control Plane decision client plugs in here."""
    return NoPolicyDecisions()


async def policy_verdict(
    subject: CheckSubject, lookup: PolicyVerdictLookup | None = None
) -> PolicyVerdict | None:
    """The Control Plane's verdict on this check, or ``None`` when there is no usable one."""
    try:
        lookup = lookup if lookup is not None else lookup_from_env()
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            answer = await lookup.lookup(subject)
    except Exception:
        # The verdict only adds to the check; the verifier's result must still load.
        _logger.warning(
            "could not read the policy verdict for run %s", subject.run_id, exc_info=True
        )
        return None
    if isinstance(answer, Decided):
        return answer.verdict
    if not isinstance(answer, NoVerdict):
        _logger.warning("policy verdict lookup returned %r", type(answer).__name__)
    return None
