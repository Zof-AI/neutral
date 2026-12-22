"""Starting a Zof test for one person through the console's run tools, and reading its result."""

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.db.db_models import workspace_scope
from zof_neutral.runner.identity import ORCHESTRATION_SOURCE_HEADER
from zof_neutral.server import zof_live_view, zof_runs, zof_status
from zof_neutral.server.routes.zof_runs import create_zof_runs_router
from zof_neutral.server.zof_repository_binding import ControlPlaneRepositories
from zof_neutral.server.zof_room_runs import VIEW_ONLY, chat_reply, chat_request
from zof_neutral.server.zof_runs import RunRequest

WORKSPACE_TOKEN = "workspace-token-value"
CONFIRM = "zofmcp_run_" + "a" * 43
CONSOLE = "https://console.example.test"
BOUND = {
    "schema_version": 1,
    "workspace_id": "17",
    "company_id": "company-a",
    "company_name": "Example Co",
    "connected_at": "2026-12-01T00:00:00Z",
}
MINTED = {
    "schema_version": 1,
    "token": WORKSPACE_TOKEN,
    "token_type": "Bearer",
    "audience": "zof-console-mcp",
    "expires_at": "2026-12-12T00:10:00Z",
    "expires_in": 600,
    "jti": "6f2b8e4e-0c1d-4c55-9a43-2d1f0a7f3b11",
    "kid": "k1",
    "actor_status": "linked",
}


def ok(result: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"structuredContent": {"schema_version": 1, "result": result}})


def err(error: dict[str, Any]) -> httpx.Response:
    return httpx.Response(
        200, json={"isError": True, "structuredContent": {"schema_version": 1, "error": error}}
    )


# Zof names a version only when it replays saved steps; a start from a plan shows the plan instead.
SAVED = [{"label": "Site", "value": "shop.example.test"}, {"label": "Version", "value": "3"}]
PLAN = [
    {"label": "Kind", "value": "Checks a flow"},
    {"label": "Site", "value": "shop.example.test"},
    {"label": "Starts at", "value": "/cart"},
    {"label": "What to do", "value": "Buy one item."},
    {"label": "Worked when", "value": "shows \u201cThank you\u201d"},
]


def plan_preview(
    token: str = CONFIRM, *, details: object = PLAN, credits: object = 0
) -> httpx.Response:
    return ok({
        "status": "preview",
        "will_run": {"label": "Record Checkout", "summary": "x", "details": details},
        "estimated_credits": credits,
        "confirm_token": token,
    })  # fmt: skip


def preview(credits: object = 0) -> httpx.Response:
    return ok({
        "status": "preview",
        "will_run": {"label": "Run Checkout", "summary": "Saved steps.", "details": SAVED},
        "estimated_credits": credits,
        "confirm_token": CONFIRM,
    })  # fmt: skip


STARTED = ok({
    "status": "started",
    "kind": "routine",
    "run_id": "jrun_1",
    "watch_url": f"{CONSOLE}/routines/jrn_checkout/runs/jrun_1",
})  # fmt: skip


def console_for(*answers: httpx.Response) -> Callable[[httpx.Request], httpx.Response]:
    queue = list(answers)
    return lambda _request: queue.pop(0)


class Recorder:
    """Plays the Control Plane and the console, recording every request."""

    def __init__(
        self,
        console: Callable[[httpx.Request], httpx.Response],
        *,
        token: tuple[int, object] = (201, MINTED),
        workspace: str = "17",
    ) -> None:
        self.console, self.token, self.workspace = console, token, workspace
        self.seen: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.host == "console.example.test":
            return self.console(request)
        if request.url.path.endswith("/tokens"):
            return httpx.Response(self.token[0], json=self.token[1])
        return httpx.Response(200, json={**BOUND, "workspace_id": self.workspace})

    def calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            (r.url.path.rsplit("/", 1)[-1], json.loads(r.read())["arguments"])
            for r in self.seen
            if r.url.host == "console.example.test"
        ]

    def lookup(self) -> ControlPlaneRepositories:
        return ControlPlaneRepositories(
            "https://cp.example.test", "instance-credential", transport=httpx.MockTransport(self)
        )


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    zof_status.clear_cache()
    zof_live_view.clear_cache()
    monkeypatch.setenv("ZOF_CONSOLE_ORIGIN", CONSOLE)


async def _start(recorder: Recorder, request: RunRequest) -> zof_runs.RunAnswer:
    with workspace_scope(17):
        return await zof_runs.start(request, "person-1", lookup=recorder.lookup())


async def test_a_free_run_previews_then_confirms_as_the_person() -> None:
    recorder = Recorder(console_for(preview(0), STARTED))
    answer = await _start(recorder, RunRequest(kind="routine", name="checkout"))
    assert answer.outcome == "started"
    assert (answer.run_id, answer.run_kind, answer.label) == ("jrun_1", "routine", "Run Checkout")
    assert answer.watch_url == f"{CONSOLE}/routines/jrn_checkout/runs/jrun_1"
    assert recorder.calls() == [
        ("zof_run_routine", {"name": "checkout"}),
        ("zof_run_routine", {"name": "checkout", "confirm_token": CONFIRM}),
    ]
    mint = next(r for r in recorder.seen if r.url.path.endswith("/tokens"))
    assert json.loads(mint.read())["neutral_user_id"] == "person-1"
    console = [r for r in recorder.seen if r.url.host == "console.example.test"]
    assert all(r.headers["Authorization"] == f"Bearer {WORKSPACE_TOKEN}" for r in console)
    assert WORKSPACE_TOKEN not in answer.model_dump_json()
    assert CONFIRM not in answer.model_dump_json()


@pytest.mark.parametrize("credits", [5, None, "0", -1])
async def test_a_paid_or_unknown_cost_run_is_never_confirmed_here(credits: object) -> None:
    recorder = Recorder(console_for(preview(credits)))
    answer = await _start(recorder, RunRequest(kind="routine", routine_id="jrn_checkout"))
    assert answer.outcome == "needs_approval"
    assert "approves it in Zof" in answer.message
    assert [name for name, _ in recorder.calls()] == ["zof_run_routine"]


async def test_the_console_refusing_a_paid_confirm_is_needs_approval_with_its_link() -> None:
    refusal = err({
        "code": "confirm_required",
        "detail": "Run Checkout costs about 5 credits, so a person approves it in Zof.",
        "missing": [{
            "code": "needs_approval",
            "detail": "Run Checkout costs about 5 credits, so a person approves it in Zof.",
            "fix_url": f"{CONSOLE}/routines/jrn_checkout",
        }],
    })  # fmt: skip
    answer = await _start(Recorder(console_for(preview(0), refusal)), RunRequest(kind="routine"))
    assert answer.outcome == "needs_approval"
    assert answer.missing[0].fix_url == f"{CONSOLE}/routines/jrn_checkout"


async def test_an_ambiguous_request_comes_back_as_the_consoles_choices() -> None:
    choice = err({
        "code": "invalid_input",
        "detail": "Which routine?",
        "choices": {
            "field": "routine_id",
            "options": [
                {"value": "jrn_a", "label": "Checkout", "description": None},
                {"value": "jrn_b", "label": "Checkout (small)", "description": "Phone size"},
            ],
        },
    })  # fmt: skip
    answer = await _start(
        Recorder(console_for(choice)), RunRequest(kind="routine", name="checkout")
    )
    assert answer.outcome == "needs_choice"
    assert answer.choice_field == "routine_id"
    assert [c.value for c in answer.choices] == ["jrn_a", "jrn_b"]


async def test_a_refusal_keeps_its_words_and_drops_links_off_the_console() -> None:
    refusal = err({
        "code": "needs_setup",
        "detail": "Nothing started. Verify the site first.",
        "missing": [
            {
                "code": "domain_unverified",
                "detail": "Verify the site.",
                "fix_url": f"{CONSOLE}/routines/sites",
            },
            {"code": "x", "detail": "Elsewhere.", "fix_url": "https://elsewhere.example.test/x"},
        ],
    })  # fmt: skip
    answer = await _start(Recorder(console_for(refusal)), RunRequest(kind="routine"))
    assert answer.outcome == "refused"
    assert answer.message == "Nothing started. Verify the site first."
    assert [m.fix_url for m in answer.missing] == [f"{CONSOLE}/routines/sites", None]


async def test_an_unlinked_person_is_asked_to_link_and_nothing_is_called() -> None:
    recorder = Recorder(console_for(), token=(201, {**MINTED, "actor_status": "not_linked"}))
    answer = await _start(recorder, RunRequest(kind="routine"))
    assert answer.outcome == "link_zof_account"
    assert recorder.calls() == []


async def test_the_console_saying_link_required_is_link_your_account() -> None:
    linked = Recorder(console_for(httpx.Response(403, json={"error": "link_required"})))
    assert (await _start(linked, RunRequest(kind="routine"))).outcome == "link_zof_account"


RELINK = "Zof needs a fresher sign-in for your company. Link your Zof account again."
NOT_A_MEMBER = "Your Zof account isn't an active member of this company. Ask your Zof admin."


def not_member(reason: object = None) -> httpx.Response:
    body = {"error": "actor_not_member", "message": "x"}
    return httpx.Response(403, json=body if reason is None else {**body, "reason": reason})


@pytest.mark.parametrize(
    ("reason", "outcome", "message"),
    [
        ("link_too_old", "link_zof_account", RELINK),
        (
            "two_factor_required",
            "refused",
            "Your company requires two-step sign-in. Turn it on in Zof, then try again.",
        ),
        (
            "ip_allowlist",
            "refused",
            "Your company only allows Zof from approved networks. Ask your Zof admin.",
        ),
        ("suspended", "refused", NOT_A_MEMBER),
        ("no_membership", "refused", NOT_A_MEMBER),
        ("something_new", "refused", "Your Zof account can't run tests here."),
        (None, "refused", "Your Zof account can't run tests here."),
        (7, "refused", "Your Zof account can't run tests here."),
    ],
)
async def test_a_not_member_answer_says_why_and_what_to_do(
    reason: object, outcome: str, message: str, caplog: pytest.LogCaptureFixture
) -> None:
    recorder = Recorder(console_for(not_member(reason)))
    with caplog.at_level("INFO", logger="zof_neutral.server.zof_runs"):
        answer = await _start(recorder, RunRequest(kind="routine"))
    assert (answer.outcome, answer.message) == (outcome, message)
    logged = [r.getMessage() for r in caplog.records if r.name == "zof_neutral.server.zof_runs"]
    assert any("actor_not_member" in line for line in logged)
    assert all(WORKSPACE_TOKEN not in line for line in logged)


async def test_reading_a_run_as_a_lapsed_member_says_why() -> None:
    answer = await _read(Recorder(console_for(not_member("link_too_old"))))
    assert isinstance(answer, zof_runs.RunAnswer)
    assert (answer.outcome, answer.message) == ("link_zof_account", RELINK)


async def test_a_not_member_answer_mints_a_fresh_token_next_time() -> None:
    recorder = Recorder(console_for(not_member("link_too_old"), preview(0), STARTED))
    await _start(recorder, RunRequest(kind="routine"))
    await _start(recorder, RunRequest(kind="routine"))
    assert sum(r.url.path.endswith("/tokens") for r in recorder.seen) == 2


async def test_a_lapsed_member_in_a_room_is_told_to_link_again() -> None:
    answer = await _start(
        Recorder(console_for(not_member("link_too_old"))), RunRequest(kind="routine")
    )
    assert chat_reply(answer) == RELINK


async def test_not_connected_never_mints() -> None:
    recorder = Recorder(console_for(), workspace="99")
    answer = await _start(recorder, RunRequest(kind="routine"))
    assert answer.outcome == "not_connected"
    assert not any(r.url.path.endswith("/tokens") for r in recorder.seen)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(503, json={"code": "unavailable"}),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json={"structuredContent": {"result": "x"}}),
        ok({"status": "preview", "estimated_credits": 0}),
        err({"code": "unavailable", "detail": "Engine down."}),
    ],
)
async def test_anything_unexpected_is_paused_and_nothing_starts(response: httpx.Response) -> None:
    recorder = Recorder(console_for(response))
    answer = await _start(recorder, RunRequest(kind="routine"))
    assert answer.outcome == "paused"
    assert len(recorder.calls()) == 1


async def test_a_started_answer_without_a_good_run_id_is_paused() -> None:
    bad = ok({"status": "started", "kind": "routine", "run_id": "a/b"})
    assert (
        await _start(Recorder(console_for(preview(0), bad)), RunRequest(kind="routine"))
    ).outcome == "paused"


async def test_the_console_down_is_paused() -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert (await _start(Recorder(down), RunRequest(kind="routine"))).outcome == "paused"


def test_each_kind_sends_only_its_own_fields() -> None:
    asked = RunRequest(kind="mobile", build="Shop 2.4", goals=("Sign in",), name="ignored")
    assert asked.arguments() == {"build": "Shop 2.4", "goals": ["Sign in"]}
    desktop = RunRequest(kind="desktop", app="Ledger", platform="windows", plan="Open a file")
    assert desktop.arguments() == {"app": "Ledger", "platform": "windows", "plan": "Open a file"}
    with pytest.raises(ValueError):
        RunRequest(kind="routine", routine_id="a/b")
    with pytest.raises(ValueError):
        RunRequest.model_validate({"kind": "security"})


async def _read(recorder: Recorder) -> zof_runs.RunResult | zof_runs.RunAnswer:
    with workspace_scope(17):
        return await zof_runs.read("jrun_1", "routine", "person-1", lookup=recorder.lookup())


async def test_a_finished_run_reads_as_its_result_and_only_true_is_a_pass() -> None:
    def finished(passed: object) -> httpx.Response:
        return ok({
            "run_id": "jrun_1",
            "kind": "routine",
            "finished": True,
            "result": {
                "passed": passed,
                "summary": "2 of 9 steps failed.",
                "failures": [{"step": 3, "what": "Pay button missing", "why": None}],
                "report_url": f"{CONSOLE}/routines/jrn/runs/jrun_1",
            },
        })  # fmt: skip

    failed = await _read(Recorder(console_for(finished(False))))
    assert isinstance(failed, zof_runs.RunResult)
    assert (failed.state, failed.failures) == ("failed", ["Failed at step 3: Pay button missing"])
    assert failed.report_url == f"{CONSOLE}/routines/jrn/runs/jrun_1"
    assert (await _read(Recorder(console_for(finished(True))))).state == "passed"  # type: ignore[union-attr]
    assert (await _read(Recorder(console_for(finished(None))))).state == "unknown"  # type: ignore[union-attr]
    running = await _read(Recorder(console_for(ok({"finished": False}))))
    assert running.state == "running"  # type: ignore[union-attr]


def finished_run(**result: object) -> httpx.Response:
    return ok({"run_id": "jrun_1", "kind": "routine", "finished": True, "result": result})


async def test_a_failed_run_says_each_fact_once() -> None:
    what = "Your app no longer has what this step uses."
    failed = await _read(
        Recorder(
            console_for(
                finished_run(
                    kind="routine",
                    status="failed",
                    status_word="Failed",
                    passed=False,
                    summary=(
                        f"Failed: Failed at step 11 of 19. {what} Record this step again."
                        f" Failure code NOT_FOUND ({what}). Steps: 10 of 19 passed, 1 failed,"
                        f" 8 skipped. Step 11 (Click) failed: {what}"
                    ),
                    steps={"passed": 10, "failed": 1, "skipped": 8, "total": 19},
                    failures=[{"step": 11, "what": "Click", "why": what}],
                )
            )
        )
    )
    assert isinstance(failed, zof_runs.RunResult)
    assert failed.model_dump(exclude_none=True) == {
        "state": "failed",
        "status_word": "Failed",
        "summary": what,
        "steps": {"passed": 10, "total": 19},
        "failures": ["Failed at step 11: Click"],
        "more": "Record this step again.",
        "code": "NOT_FOUND",
    }


async def test_a_run_that_never_started_keeps_zofs_word_and_is_neither_failed_nor_passed() -> None:
    result = await _read(
        Recorder(
            console_for(
                finished_run(
                    kind="desktop",
                    status="incomplete",
                    status_word="Stopped on our side",
                    passed=False,
                    summary=(
                        "Stopped on our side: Stopped on our side. Zof couldn't get a machine."
                        " Nothing ran; try again. Your app is not at fault. Run it again."
                        " Failure code ENGINE_ERROR (Something went wrong on our side.)."
                    ),
                    steps=None,
                    failures=[],
                )
            )
        )
    )
    assert isinstance(result, zof_runs.RunResult)
    assert (result.state, result.status_word) == ("unknown", "Stopped on our side")
    assert result.summary == "Zof couldn't get a machine."
    assert result.more == "Nothing ran; try again. Your app is not at fault. Run it again."
    assert (result.code, result.steps, result.failures) == ("ENGINE_ERROR", None, [])


@pytest.mark.parametrize(
    ("status", "passed", "state"),
    [
        ("passed", True, "passed"),
        ("passed_with_repair", True, "passed"),
        ("incomplete", True, "unknown"),
        ("passed_with_assist", False, "unknown"),
        ("blocked", False, "unknown"),
        ("cancelled", False, "unknown"),
        ("failed", False, "failed"),
        ("failed", True, "unknown"),
        ("failed", None, "unknown"),
    ],
)
async def test_only_a_status_and_verdict_that_agree_are_a_pass_or_a_fail(
    status: str, passed: object, state: str
) -> None:
    answer = finished_run(status=status, status_word="Word", passed=passed, summary="Word.")
    result = await _read(Recorder(console_for(answer)))
    assert isinstance(result, zof_runs.RunResult)
    assert result.state == state


async def test_a_pass_a_person_helped_with_is_told_apart_from_a_run_that_never_started() -> None:
    async def read(status: str, word: str) -> zof_runs.RunResult:
        answer = finished_run(status=status, status_word=word, passed=False, summary=f"{word}.")
        result = await _read(Recorder(console_for(answer)))
        assert isinstance(result, zof_runs.RunResult)
        return result

    helped = await read("passed_with_assist", "Passed with help")
    assert (helped.state, helped.status_word, helped.helped) == (
        "unknown",
        "Passed with help",
        True,
    )
    assert (await read("incomplete", "Stopped on our side")).helped is None


async def test_a_pass_counts_its_steps_once() -> None:
    answer = finished_run(
        status="passed",
        status_word="Passed",
        passed=True,
        summary="Passed: Passed. All 9 steps passed. Steps: 9 of 9 passed.",
        steps={"passed": 9, "failed": 0, "skipped": 0, "total": 9},
    )
    result = await _read(Recorder(console_for(answer)))
    assert isinstance(result, zof_runs.RunResult)
    assert (result.summary, result.steps) == ("", zof_runs.Steps(passed=9, total=9))


async def test_a_mobile_result_keeps_its_goals_and_findings_in_view() -> None:
    answer = finished_run(
        kind="mobile",
        status="failed",
        status_word="Failed",
        passed=False,
        summary="Failed. 1 of 2 goals done. 1 finding. 14 steps.",
        steps=None,
        failures=[{"step": 5, "what": "Pay", "why": "The card was declined."}],
    )
    result = await _read(Recorder(console_for(answer)))
    assert isinstance(result, zof_runs.RunResult)
    assert result.summary == "1 of 2 goals done. 1 finding. 14 steps."
    assert result.failures == ["Failed at step 5: Pay. The card was declined."]


def routine_row(**changes: object) -> dict[str, object]:
    return {
        "routine_id": "jrn_a",
        "name": "Checkout",
        "site": "shop.example.test",
        "environment": "staging",
        "last_result": {"status": "Passed", "at": "2026-12-01T00:00:00Z"},
        "paused": False,
        "can_run": True,
        "description": "x",
        "url": f"{CONSOLE}/routines/jrn_a",
        **changes,
    }


async def _routines(recorder: Recorder) -> zof_runs.RoutineList | zof_runs.RunAnswer:
    with workspace_scope(17):
        return await zof_runs.list_routines("person-1", lookup=recorder.lookup())


async def test_the_routine_list_says_web_or_desktop_only_when_zof_does() -> None:
    recorder = Recorder(
        console_for(
            ok(
                {
                    "routines": [
                        routine_row(),
                        routine_row(routine_id="jrn_b", site="offline desktop app"),
                        routine_row(routine_id="jrn_c", target="desktop"),
                        routine_row(routine_id="jrn_d", target="web", last_result=None),
                        routine_row(routine_id="a/b"),
                        "not a row",
                    ],
                    "truncated": True,
                }
            )
        )
    )
    answer = await _routines(recorder)
    assert isinstance(answer, zof_runs.RoutineList)
    assert recorder.calls() == [("zof_list_routines", {})]
    assert answer.truncated is True
    assert [(r.routine_id, r.target) for r in answer.routines] == [
        ("jrn_a", None),
        ("jrn_b", "desktop"),
        ("jrn_c", "desktop"),
        ("jrn_d", "web"),
    ]
    first = answer.routines[0]
    assert (first.site, first.environment, first.last_result, first.paused, first.can_run) == (
        "shop.example.test",
        "staging",
        "Passed",
        False,
        True,
    )


async def test_an_unreadable_or_refused_routine_list_is_an_answer_not_an_empty_list() -> None:
    unreadable = await _routines(Recorder(console_for(ok({"routines": "x"}))))
    assert isinstance(unreadable, zof_runs.RunAnswer) and unreadable.outcome == "paused"
    lapsed = await _routines(Recorder(console_for(not_member("link_too_old"))))
    assert isinstance(lapsed, zof_runs.RunAnswer) and lapsed.outcome == "link_zof_account"


PLANNED = RunRequest(kind="routine", routine_id="jrn_checkout")
SHOWN = "zofmcp_run_" + "b" * 43


async def test_a_plan_is_shown_and_nothing_starts_without_the_persons_yes() -> None:
    recorder = Recorder(console_for(plan_preview()))
    answer = await _start(recorder, PLANNED)
    assert (answer.outcome, answer.run_id, answer.label) == (
        "needs_confirmation",
        None,
        "Record Checkout",
    )
    assert [(f.label, f.value) for f in answer.plan] == [(d["label"], d["value"]) for d in PLAN]
    assert answer.confirmation == CONFIRM
    assert answer.plan_url == f"{CONSOLE}/routines/jrn_checkout"
    assert recorder.calls() == [("zof_run_routine", {"routine_id": "jrn_checkout"})]


async def test_a_yes_starts_exactly_the_plan_that_was_shown() -> None:
    recorder = Recorder(console_for(plan_preview(), STARTED))
    answer = await _start(recorder, PLANNED.model_copy(update={"confirmation": SHOWN}))
    assert (answer.outcome, answer.label) == ("started", "Record Checkout")
    # The token of the plan the person saw, never the one of the plan as it is now.
    assert recorder.calls()[1] == (
        "zof_run_routine",
        {"routine_id": "jrn_checkout", "confirm_token": SHOWN},
    )


@pytest.mark.parametrize(
    "refusal",
    [
        # Expired, used, another person's or another request's: Zof answers them all alike.
        err({"code": "confirm_invalid", "detail": "x"}),
        err(
            {
                "code": "needs_setup",
                "detail": "x",
                "missing": [{"code": "plan_changed", "detail": "The plan changed."}],
            }
        ),
    ],
)
async def test_a_yes_zof_no_longer_takes_shows_the_plan_again(refusal: httpx.Response) -> None:
    changed = [*PLAN[:3], {"label": "What to do", "value": "Buy two items."}]
    recorder = Recorder(console_for(plan_preview(details=changed), refusal))
    answer = await _start(recorder, PLANNED.model_copy(update={"confirmation": SHOWN}))
    assert answer.outcome == "needs_confirmation"
    assert (answer.plan[-1].value, answer.confirmation) == ("Buy two items.", CONFIRM)
    assert len(recorder.calls()) == 2


async def test_a_stale_yes_never_starts_steps_saved_since() -> None:
    invalid = err({"code": "confirm_invalid", "detail": "x"})
    recorder = Recorder(console_for(preview(0), invalid))
    answer = await _start(recorder, PLANNED.model_copy(update={"confirmation": SHOWN}))
    assert (answer.outcome, answer.run_id) == ("refused", None)
    assert len(recorder.calls()) == 2


@pytest.mark.parametrize(
    "details",
    [
        None,
        [],
        "x",
        [*PLAN, {"label": "Forms"}],
        [d for d in PLAN if d["label"] != "What to do"],
        [d for d in PLAN if d["label"] != "Site"],
        [*PLAN, {"label": "More", "value": "x" * 601}],
    ],
)
async def test_a_plan_we_cant_read_in_full_never_starts(details: object) -> None:
    for asked in (PLANNED, PLANNED.model_copy(update={"confirmation": SHOWN})):
        recorder = Recorder(console_for(plan_preview(details=details)))
        answer = await _start(recorder, asked)
        assert (answer.outcome, answer.confirmation) == ("refused", None)
        assert "couldn't read" in answer.message
        assert len(recorder.calls()) == 1


async def test_a_paid_plan_is_approved_in_zof_not_here() -> None:
    recorder = Recorder(console_for(plan_preview(credits=5)))
    answer = await _start(recorder, PLANNED.model_copy(update={"confirmation": SHOWN}))
    assert (answer.outcome, answer.confirmation) == ("needs_approval", None)
    assert len(recorder.calls()) == 1


async def test_a_desktop_apps_plan_and_a_find_issues_plan_are_shown_too() -> None:
    desktop = [{"label": "Platform", "value": "Windows app"}, PLAN[3], PLAN[4]]
    app = RunRequest(kind="desktop", app="Ledger")
    explore = [{"label": "Kind", "value": "Finds issues"}, PLAN[1]]
    for asked, details in ((app, desktop), (PLANNED, explore)):
        console = console_for(plan_preview(details=details), ok({"routines": []}))
        answer = await _start(Recorder(console), asked)
        assert answer.outcome == "needs_confirmation"
    assert "until the person who asked presses Start" in chat_reply(answer)


async def test_looking_at_a_plan_again_never_starts_it_even_with_steps_saved_since() -> None:
    look = PLANNED.model_copy(update={"show_only": True})
    for shown in (plan_preview(), preview(0)):
        recorder = Recorder(console_for(shown))
        answer = await _start(recorder, look)
        assert (answer.outcome, answer.confirmation) == ("needs_confirmation", CONFIRM)
        assert len(recorder.calls()) == 1


@pytest.mark.parametrize(
    ("names", "truncated", "path"),
    [
        (["Checkout", "Refund"], False, "/routines/jrn_0"),
        # Which of two it means, or whether the rest of the list has another, isn't known.
        (["Checkout", "Checkout"], False, "/routines"),
        (["Checkout"], True, "/routines"),
    ],
)
async def test_a_plan_found_by_name_links_to_that_routine(
    names: list[str], truncated: bool, path: str
) -> None:
    rows = [routine_row(routine_id=f"jrn_{i}", name=name) for i, name in enumerate(names)]
    listed = ok({"routines": rows, "truncated": truncated})
    recorder = Recorder(console_for(plan_preview(), listed))
    answer = await _start(recorder, RunRequest(kind="routine", name="checkout"))
    assert answer.outcome == "needs_confirmation"
    assert answer.plan_url == f"{CONSOLE}{path}"
    assert recorder.calls()[1][0] == "zof_list_routines"


@pytest.mark.parametrize(
    ("value", "shortened"),
    [
        ("Buy one item.", False),
        ("Buy one\u2026 (full plan on the routine page)", True),
        ("shows Thanks; and 2 more on the routine page", True),
        ("Buy one\u2026", True),
    ],
)
async def test_a_shortened_plan_says_so(value: str, shortened: bool) -> None:
    details = [*PLAN[:3], {"label": "What to do", "value": value}]
    answer = await _start(Recorder(console_for(plan_preview(details=details))), PLANNED)
    assert answer.plan_shortened is shortened


def test_a_confirmation_stays_out_of_logged_values() -> None:
    assert SHOWN not in repr(PLANNED.model_copy(update={"confirmation": SHOWN}))
    answer = zof_runs.RunAnswer(outcome="needs_confirmation", message="x", confirmation=SHOWN)
    assert SHOWN not in repr(answer)


async def test_a_website_card_starts_a_website_routine() -> None:
    website = ok({
        "status": "preview",
        "will_run": {
            "label": "Run Checkout",
            "details": SAVED,
        },
        "estimated_credits": 0,
        "confirm_token": CONFIRM,
    })  # fmt: skip
    recorder = Recorder(console_for(website, STARTED))
    asked = RunRequest(kind="routine", routine_id="jrn_a", target="web")
    assert (await _start(recorder, asked)).outcome == "started"
    assert recorder.calls() == [
        ("zof_run_routine", {"routine_id": "jrn_a"}),
        ("zof_run_routine", {"routine_id": "jrn_a", "confirm_token": CONFIRM}),
    ]


async def test_a_website_card_never_starts_a_desktop_routine() -> None:
    desktop = ok({
        "status": "preview",
        "will_run": {
            "label": "Run Ledger",
            "details": [
                {"label": "Internet", "value": "Allowed to ledger.example.test"},
                {"label": "Platform", "value": "Windows app"},
                {"label": "Version", "value": "1"},
            ],
        },
        "estimated_credits": 0,
        "confirm_token": CONFIRM,
    })  # fmt: skip
    asked = RunRequest(kind="routine", routine_id="jrn_l", target="web")
    recorder = Recorder(console_for(desktop))
    answer = await _start(recorder, asked)
    assert answer.outcome == "refused"
    assert "desktop app" in answer.message
    assert recorder.calls() == [("zof_run_routine", {"routine_id": "jrn_l"})]
    # A room's "@Zof run" names no kind of app, so the same routine still starts there.
    room = Recorder(console_for(desktop, STARTED))
    started = await _start(room, RunRequest(kind="routine", routine_id="jrn_l"))
    assert started.outcome == "started"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("run checkout", RunRequest(kind="routine", name="checkout")),
        ("Run the checkout routine.", RunRequest(kind="routine", name="checkout")),
        ("run", RunRequest(kind="routine")),
        ("run the android app", RunRequest(kind="mobile")),
        (
            "run Ledger on windows",
            RunRequest(kind="desktop", platform="windows", plan="Ledger on windows"),
        ),
        ("what did my last run do?", None),
        ("running late", None),
        ("review this", None),
    ],
)
def test_chat_request_reads_only_the_kind(text: str, expected: RunRequest | None) -> None:
    assert chat_request(text) == expected


def test_chat_reply_for_a_choice_lists_the_options() -> None:
    answer = zof_runs.RunAnswer(
        outcome="needs_choice",
        message="Which routine?",
        choices=[zof_runs.Choice(value="jrn_a", label="Checkout")],
    )
    assert "Checkout" in chat_reply(answer)


class FakeRoomRuns:
    def __init__(
        self, *, editable: bool = True, started: bool = True, level: str = "edit"
    ) -> None:
        self.editable, self.started, self.level = editable, started, level
        self.started_checks: list[str] = []
        self.starts: list[tuple[str, str, RunRequest, str]] = []
        self.collected: list[str] = []

    async def start(
        self, session_id: str, user_id: str, request: RunRequest, *, source: str
    ) -> zof_runs.RunAnswer:
        self.starts.append((session_id, user_id, request, source))
        if not self.editable:
            return VIEW_ONLY
        return zof_runs.RunAnswer(outcome="started", message="Started.", run_id="jrun_1")

    async def started_in(self, session_id: str, run_id: str) -> bool:
        self.started_checks.append(session_id)
        return self.started and session_id == "room-1"

    async def access(self, user_id: str, session_id: str) -> str:
        return self.level

    def collect(self, session_id: str, run_id: str, run_kind: str, user_id: str) -> None:
        self.collected.append(run_id)


def _client(room_runs: FakeRoomRuns | None = None) -> TestClient:
    app = FastAPI()
    app.include_router(create_zof_runs_router(None, room_runs=room_runs))  # type: ignore[arg-type]
    return TestClient(app)


def test_route_refuses_an_agent() -> None:
    rooms = FakeRoomRuns()
    client = _client(rooms)
    body = {"request": {"kind": "routine"}, "session_id": "room-1"}
    response = client.post("/v1/zof/runs", json=body, headers={ORCHESTRATION_SOURCE_HEADER: "c1"})
    assert response.status_code == 403
    assert response.json()["error"] == "agents_use_tools"
    assert rooms.starts == []
    read = client.get("/v1/zof/runs/jrun_1", headers={ORCHESTRATION_SOURCE_HEADER: "c1"})
    assert read.status_code == 403


def test_route_lists_routines_for_a_person_not_an_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    async def listed(_user_id: str) -> zof_runs.RoutineList:
        return zof_runs.RoutineList(routines=[], truncated=False)

    monkeypatch.setattr(zof_runs, "list_routines", listed)
    client = _client()
    response = client.get("/v1/zof/routines")
    assert response.json() == {"routines": [], "truncated": False}
    assert "no-store" in response.headers["cache-control"]
    agent = client.get("/v1/zof/routines", headers={ORCHESTRATION_SOURCE_HEADER: "c1"})
    assert agent.status_code == 403


def test_route_refuses_a_view_only_member_in_a_room() -> None:
    client = _client(FakeRoomRuns(editable=False))
    response = client.post(
        "/v1/zof/runs", json={"request": {"kind": "routine"}, "session_id": "room-1"}
    )
    assert response.status_code == 403
    assert response.json()["error"] == "view_only"


def test_route_starts_in_a_room_from_a_card() -> None:
    rooms = FakeRoomRuns()
    response = _client(rooms).post(
        "/v1/zof/runs",
        json={"request": {"kind": "routine", "name": "checkout"}, "session_id": "room-1"},
    )
    assert response.status_code == 200
    assert response.json()["run_id"] == "jrun_1"
    assert rooms.starts[0][0] == "room-1" and rooms.starts[0][3] == "card"


def test_route_refuses_a_body_naming_a_person_or_another_kind() -> None:
    client = _client(FakeRoomRuns())
    assert (
        client.post("/v1/zof/runs", json={"request": {"kind": "routine"}, "user": "x"}).status_code
        == 422
    )
    assert client.post("/v1/zof/runs", json={"request": {"kind": "security"}}).status_code == 422


def test_route_reads_a_room_run_only_if_it_was_started_there() -> None:
    rooms = FakeRoomRuns()
    client = _client(rooms)
    assert client.get("/v1/zof/runs/jrun_1?session_id=room-2").status_code == 404
    assert client.get("/v1/zof/runs/a.b").status_code == 404
    assert rooms.collected == []


async def test_at_zof_run_in_chat_starts_as_the_asker_and_returns_the_room_items() -> None:
    from types import SimpleNamespace

    from zof_neutral.server.zof_workspace_answers import workspace_turn

    calls: list[tuple[str, str, RunRequest, str]] = []
    marker = object()

    class Rooms:
        async def prepare(
            self, room: str, actor: str, request: RunRequest, *, source: str
        ) -> tuple[zof_runs.RunAnswer, list[object]]:
            calls.append((room, actor, request, source))
            return zof_runs.RunAnswer(outcome="started", message="Started Checkout."), [marker]

    checked: list[bool] = []

    async def recheck() -> None:
        checked.append(True)

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(zof_room_runs=Rooms())))
    reply = await workspace_turn(
        request,  # type: ignore[arg-type]
        None,
        "room-1",
        "person-1",
        "m1",
        "@Zof run checkout",
        recheck,
    )
    assert reply is not None and reply.advisory is False
    assert reply.items == (marker,)
    assert "Started Checkout." in reply.text
    assert calls == [("room-1", "person-1", RunRequest(kind="routine", name="checkout"), "m1")]
    assert checked == [True]


def test_route_hides_a_rooms_runs_from_someone_who_cant_read_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def never(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("no console read for a stranger")

    monkeypatch.setattr(zof_runs, "read", never)
    rooms = FakeRoomRuns(level="none")
    response = _client(rooms).get("/v1/zof/runs/jrun_1?session_id=room-1")
    assert response.status_code == 404
    assert rooms.started_checks == []
    assert rooms.collected == []


def test_route_lets_a_reader_see_a_room_run_but_only_an_editor_resumes_its_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def running(*_args: object, **_kwargs: object) -> zof_runs.RunResult:
        return zof_runs.RunResult(state="running", summary="Running.")

    monkeypatch.setattr(zof_runs, "read", running)
    reader = FakeRoomRuns(level="read")
    assert _client(reader).get("/v1/zof/runs/jrun_1?session_id=room-1").status_code == 200
    assert reader.collected == []
    editor = FakeRoomRuns(level="edit")
    assert _client(editor).get("/v1/zof/runs/jrun_1?session_id=room-1").status_code == 200
    assert editor.collected == ["jrun_1"]
