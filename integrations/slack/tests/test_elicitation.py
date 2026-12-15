from __future__ import annotations

import asyncio
import logging
from typing import Any

from zof_neutral_slack.approvals import ElicitationCoordinator, Verdict
from zof_neutral_slack.elicitation import (
    ElicitationController,
    ElicitationTurnState,
    PendingElicitation,
)
from zof_neutral_slack.events import BrowserAnswerRequired, ElicitationRequest
from zof_neutral_slack.models import SlackTurn, ThreadKey

_KEY = ThreadKey(team_id="T1", channel_id="C1", thread_ts="100.1")


class _RecordingZofNeutral:
    """Records resolve_elicitation calls; optionally fails the decline POST."""

    def __init__(self, *, fail_resolve: bool = False) -> None:
        self.resolve_calls: list[tuple[str, str, bool]] = []
        self._fail_resolve = fail_resolve

    async def resolve_elicitation(
        self,
        session_id: str,
        elicitation_id: str,
        *,
        accepted: bool,
        content: dict[str, Any] | None = None,
        request_digest: str | None = None,
    ) -> None:
        self.resolve_calls.append((session_id, elicitation_id, accepted))
        if self._fail_resolve:
            raise RuntimeError("resolve POST failed")


class _FakeSlack:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    async def chat_update(self, **kwargs: Any) -> dict[str, Any]:
        self.updates.append(kwargs)
        return {"ok": True}


def _controller() -> ElicitationController:
    async def _post_reply(client: Any, key: ThreadKey, text: str) -> None:
        return None

    return ElicitationController(
        ElicitationCoordinator(),
        server_url="http://zof-neutral.test",
        post_reply=_post_reply,
        logger=logging.getLogger("test.elicitation"),
    )


def _turn() -> SlackTurn:
    return SlackTurn(
        key=_KEY,
        text="",
        user_id="U1",
        create_if_missing=False,
        title="",
        slack_client=_FakeSlack(),
        agent_id="",
        owner_user_id="U1",
    )


def _pending(**flags: Any) -> PendingElicitation:
    request = ElicitationRequest(elicitation_id="el_1", message="ok?", session_id="conv_1")
    return PendingElicitation(request=request, card_ts="200.1", **flags)


async def test_finish_pending_declines_when_timeout_decline_post_failed() -> None:
    # Regression: a timed-out elicitation whose decline POST ALSO failed leaves
    # the server parked (timed_out=True AND delivery_failed=True). finish_pending
    # must still re-decline to release the park — timed_out must not mask
    # delivery_failed and skip the release, or the session wedges.
    zof_neutral = _RecordingZofNeutral()
    controller = _controller()
    turn = _turn()
    state = ElicitationTurnState()
    state.pending["el_1"] = _pending(timed_out=True, delivery_failed=True)

    await controller.finish_pending(zof_neutral, turn, state)  # type: ignore[arg-type]

    # The park was released with a best-effort decline.
    assert zof_neutral.resolve_calls == [("conv_1", "el_1", False)]


async def test_finish_pending_no_redecline_when_timeout_decline_succeeded() -> None:
    # A clean timeout (decline POST landed) must NOT be re-declined — the park is
    # already released; a second POST would be wasteful.
    zof_neutral = _RecordingZofNeutral()
    controller = _controller()
    state = ElicitationTurnState()
    state.pending["el_1"] = _pending(timed_out=True)

    await controller.finish_pending(zof_neutral, _turn(), state)  # type: ignore[arg-type]

    assert zof_neutral.resolve_calls == []


async def test_finish_pending_declines_unanswered() -> None:
    # A card left genuinely unanswered (server still parked) is declined.
    zof_neutral = _RecordingZofNeutral()
    controller = _controller()
    state = ElicitationTurnState()
    state.pending["el_1"] = _pending()

    await controller.finish_pending(zof_neutral, _turn(), state)  # type: ignore[arg-type]

    assert zof_neutral.resolve_calls == [("conv_1", "el_1", False)]


async def test_finish_pending_no_redecline_when_verdict_delivered() -> None:
    # A delivered verdict already released the park — no re-decline.
    zof_neutral = _RecordingZofNeutral()
    controller = _controller()
    state = ElicitationTurnState()
    state.pending["el_1"] = _pending(verdict=Verdict(accepted=True))

    await controller.finish_pending(zof_neutral, _turn(), state)  # type: ignore[arg-type]

    assert zof_neutral.resolve_calls == []


async def test_approve_shows_the_neutral_link_and_decline_still_works() -> None:
    controller, turn, pending = _controller(), _turn(), _pending()
    calls: list[bool] = []

    class _SignedInServer:
        async def resolve_elicitation(
            self,
            session_id: str,
            elicitation_id: str,
            *,
            accepted: bool,
            content: Any = None,
            request_digest: str | None = None,
        ) -> None:
            calls.append(accepted)
            if accepted:
                raise BrowserAnswerRequired("Approve this in Neutral")

    coordinator = controller._coordinator
    coordinator.register("conv_1", "el_1")
    resolver = asyncio.create_task(
        controller._resolve_verdict(_SignedInServer(), pending.request, pending, turn)  # type: ignore[arg-type]
    )
    assert coordinator.resolve("conv_1", "el_1", Verdict(accepted=True))
    updates = turn.slack_client.updates  # type: ignore[attr-defined]
    async with asyncio.timeout(5):
        while not updates:
            await asyncio.sleep(0)
    section, actions = updates[0]["blocks"]
    link = "<http://zof-neutral.test/approve/conv_1/el_1|Approve this in Neutral>"
    assert link in section["text"]["text"]
    assert [button["text"]["text"] for button in actions["elements"]] == ["Decline"]
    assert pending.verdict is None and not pending.delivery_failed
    assert coordinator.resolve("conv_1", "el_1", Verdict(accepted=False))
    await asyncio.wait_for(resolver, 5)
    assert calls == [True, False]
    assert pending.verdict == Verdict(accepted=False)
