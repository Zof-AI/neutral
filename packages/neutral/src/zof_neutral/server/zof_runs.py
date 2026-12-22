"""Start a Zof test for one signed-in person, through the console's run tools, and read its result.

The console tools are the ones coding agents call over MCP; Neutral calls them server-side with a
``zof-console-mcp`` token naming the person, so the token never reaches the browser. A free run
of saved steps starts at once; one from a plan starts only after the person sees the plan and says
yes. A paid run is never confirmed here: the person approves it in Zof.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Final, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from zof_neutral.db.db_models import current_workspace_id
from zof_neutral.server.zof_live_view import _forget, _mint, _NotLinked, _read_capped, not_member
from zof_neutral.server.zof_repository_binding import (
    ControlPlaneRepositories,
    RepositoryLookup,
    lookup_from_env,
)
from zof_neutral.server.zof_status import configured_console_origin, workspace_binding
from zof_neutral.zof.copilot_client import _untraced_send

RunKind = Literal["routine", "desktop", "mobile"]
_TOOLS: Final[dict[str, str]] = {
    "routine": "zof_run_routine",
    "desktop": "zof_start_desktop_test",
    "mobile": "zof_start_mobile_test",
}
# A start previews then confirms; each console call is bounded, and a wait holds at most 50 s.
_CALL_TIMEOUT_SECONDS: Final = 20.0
_WAIT_TIMEOUT_SECONDS: Final = 60.0
_MAX_ANSWER: Final = 65_536
_RUN_ID: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")
_MAX_TEXT: Final = 600
_MAX_ROUTINES: Final = 50
_HOST: Final = re.compile(r"[A-Za-z0-9.-]+(?::\d{1,5})?")
# The console's summary is one string: "<word>: <title>. <sentences> Failure code X (…). Steps: …".
_SUMMARY_FACTS: Final = re.compile(
    r"\s(?:Failure code [A-Z0-9_]{1,40}\b|Steps: \d+ of \d+ passed|Step \d+ \()"
)
_FAILURE_CODE: Final = re.compile(r"\sFailure code ([A-Z0-9_]{1,40})\b")
_FAILED_AT: Final = re.compile(r"[^.]* at step \d+ of \d+\.")
_ALL_PASSED: Final = re.compile(r"(?:The step|All \d+ steps) passed\.")
_SENTENCE_END: Final = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9])")
_logger = logging.getLogger(__name__)

Outcome = Literal[
    "started",
    "needs_choice",
    "needs_confirmation",
    "needs_approval",
    "refused",
    "link_zof_account",
    "not_connected",
    "paused",
]


class RunRequest(BaseModel):
    """What a person asked to run; each kind's console tool checks the fields it needs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: RunKind
    routine_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,64}$")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    app: str | None = Field(default=None, min_length=1, max_length=200)
    platform: Literal["windows", "linux"] | None = None
    plan: str | None = Field(default=None, min_length=1, max_length=2000)
    build: str | None = Field(default=None, min_length=1, max_length=200)
    goals: tuple[str, ...] | None = Field(default=None, max_length=10)
    # Set by the website card: a routine Zof says is a desktop app's is refused, never started.
    target: Literal["web"] | None = None
    # The person's yes to a plan they were shown: that answer's ``confirmation``.
    confirmation: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{1,200}$", repr=False)
    # Only show what would run: a page reading a waiting plan again must never start it.
    show_only: bool = False

    @field_validator("goals")
    @classmethod
    def _short_goals(cls, goals: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if goals is not None and any(not g.strip() or len(g) > 300 for g in goals):
            raise ValueError("each goal is 1 to 300 characters")
        return goals

    def arguments(self) -> dict[str, Any]:
        allowed = {
            "routine": ("routine_id", "name"),
            "desktop": ("routine_id", "app", "platform", "plan"),
            "mobile": ("build", "goals"),
        }[self.kind]
        values = self.model_dump(include=set(allowed), exclude_none=True)
        if "goals" in values:
            values["goals"] = list(values["goals"])
        return values


class Choice(BaseModel):
    value: str
    label: str
    description: str | None = None


class Missing(BaseModel):
    code: str
    detail: str
    fix_url: str | None = None


class PlanFact(BaseModel):
    label: str
    value: str


class RunAnswer(BaseModel):
    """What the browser and the room get: never a token, only console links on its own origin."""

    outcome: Outcome
    message: str
    run_id: str | None = None
    run_kind: Literal["routine", "mobile"] | None = None
    label: str | None = None
    watch_url: str | None = None
    choice_field: str | None = None
    choices: list[Choice] = Field(default_factory=list)
    missing: list[Missing] = Field(default_factory=list)
    plan: list[PlanFact] = Field(default_factory=list)
    plan_url: str | None = None
    plan_shortened: bool = False
    # Zof's one-use approval of exactly this plan. Zof takes it only from this person, through
    # this workspace, for ten minutes; it still goes only to them, never into a room or a log.
    confirmation: str | None = Field(default=None, repr=False)


class Steps(BaseModel):
    passed: int
    total: int


class RunResult(BaseModel):
    """A run's state for a receipt, each fact once; only a pass the console reported is passed.

    ``unknown`` is every other ending, such as a run that never started; ``status_word`` says it.
    """

    state: Literal["running", "passed", "failed", "unknown"]
    status_word: str | None = None
    summary: str
    steps: Steps | None = None
    report_url: str | None = None
    failures: list[str] = Field(default_factory=list)
    more: str | None = None
    # A person did a step: Zof doesn't count it as a pass, but the run did get to its end.
    helped: Literal[True] | None = None
    code: str | None = None


class Routine(BaseModel):
    """A saved routine to pick; ``target`` is ``None`` when Zof doesn't say web or desktop."""

    routine_id: str
    name: str
    site: str
    environment: str | None = None
    last_result: str | None = None
    paused: bool
    can_run: bool
    target: Literal["web", "desktop"] | None = None


class RoutineList(BaseModel):
    routines: list[Routine]
    truncated: bool


NOT_CONNECTED: Final = RunAnswer(
    outcome="not_connected", message="This workspace isn't connected to Zof."
)
NOT_LINKED: Final = RunAnswer(
    outcome="link_zof_account", message="Link your Zof account to run tests."
)
PAUSED: Final = RunAnswer(
    outcome="paused", message="Zof didn't answer. Nothing started; try again shortly."
)


class _Unavailable(Exception):
    """The console couldn't be reached or answered something unexpected."""


def _text(value: object, limit: int = _MAX_TEXT) -> str | None:
    return value[:limit] if isinstance(value, str) and value.strip() else None


def _console_link(value: object, console: str) -> str | None:
    """A link only when it is on the console's own origin; anything else is dropped."""
    if isinstance(value, str) and (value == console or value.startswith(console + "/")):
        return value[:2000]
    return None


async def _call(
    name: str, arguments: dict[str, Any], user_id: str, lookup: ControlPlaneRepositories
) -> tuple[bool, dict[str, Any]]:
    """One console tool call: ``(ok, result)`` or ``(False, error)``.

    :raises _NotLinked: the person has no linked Zof account.
    :raises _Unavailable: anything that isn't a well-formed tool answer.
    """
    workspace_id = current_workspace_id()
    console = configured_console_origin()
    status, company_id = await workspace_binding(lookup, workspace_id)
    if not status.connected or company_id is None or console is None:
        raise _Unavailable("not_connected")
    token = await _mint(lookup, workspace_id, user_id)
    if token is None:
        raise _Unavailable
    body = json.dumps({"arguments": arguments}, separators=(",", ":")).encode()
    timeout = _WAIT_TIMEOUT_SECONDS if name == "zof_wait_for_run" else _CALL_TIMEOUT_SECONDS
    with _untraced_send():
        async with (
            asyncio.timeout(timeout),
            httpx.AsyncClient(
                transport=lookup.transport, trust_env=False, follow_redirects=False
            ) as client,
            client.stream(
                "POST",
                f"{console}/api/neutral/v1/tools/{name}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "Accept-Encoding": "identity",
                },
                content=body,
            ) as response,
        ):
            raw = await _read_capped(response, _MAX_ANSWER)
            code = response.status_code
    if code == 401:
        _forget(lookup, workspace_id, user_id)
        raise _Unavailable
    try:
        payload = json.loads(raw) if raw else None
    except ValueError:
        raise _Unavailable from None
    if code == 403 and isinstance(payload, dict) and payload.get("error") == "link_required":
        raise _NotLinked
    if code == 403 and isinstance(payload, dict) and payload.get("error") == "actor_not_member":
        # A relink or a membership change mints a different token, so drop the cached one.
        _forget(lookup, workspace_id, user_id)
        reason, words = not_member(payload, _logger)
        detail = words or "Your Zof account can't run tests here."
        return False, {"code": "actor_not_member", "reason": reason, "detail": detail}
    if code != 200 or not isinstance(payload, dict):
        raise _Unavailable
    content = payload.get("structuredContent")
    if not isinstance(content, dict):
        raise _Unavailable
    if payload.get("isError") is True:
        error = content.get("error")
        if not isinstance(error, dict) or not isinstance(error.get("code"), str):
            raise _Unavailable
        return False, error
    result = content.get("result")
    if not isinstance(result, dict):
        raise _Unavailable
    return True, result


def _refusal(error: dict[str, Any], console: str) -> RunAnswer:
    if error.get("code") == "actor_not_member" and error.get("reason") == "link_too_old":
        return RunAnswer(outcome="link_zof_account", message=str(error["detail"]))
    missing = [
        Missing(
            code=str(item.get("code"))[:64],
            detail=_text(item.get("detail")) or "",
            fix_url=_console_link(item.get("fix_url"), console),
        )
        for item in (error.get("missing") or [])[:12]
        if isinstance(item, dict) and _text(item.get("detail"))
    ]
    choices = error.get("choices")
    if isinstance(choices, dict) and isinstance(choices.get("field"), str):
        options = [
            Choice(
                value=str(o["value"])[:200],
                label=_text(o.get("label"), 200) or str(o["value"])[:200],
                description=_text(o.get("description"), 300),
            )
            for o in (choices.get("options") or [])[:20]
            if isinstance(o, dict) and isinstance(o.get("value"), str) and o["value"]
        ]
        if options:
            return RunAnswer(
                outcome="needs_choice",
                message=_text(error.get("detail")) or "Which one?",
                choice_field=choices["field"][:40],
                choices=options,
            )
    if any(m.code == "needs_approval" for m in missing):
        return RunAnswer(
            outcome="needs_approval",
            message=next(m.detail for m in missing if m.code == "needs_approval"),
            missing=missing,
        )
    if error.get("code") == "unavailable":
        return PAUSED
    detail = _text(error.get("detail")) or "Zof couldn't start this run."
    return RunAnswer(outcome="refused", message=detail, missing=missing)


def _free(preview: dict[str, Any]) -> bool:
    """Only a preview that says it costs nothing is free; an unknown cost counts as paid."""
    credits = preview.get("estimated_credits")
    return type(credits) in (int, float) and credits == 0


def _facts(preview: dict[str, Any]) -> list[PlanFact] | None:
    """What the preview says will run, or ``None`` when any of it can't be shown whole."""
    will_run = preview.get("will_run")
    details = will_run.get("details") if isinstance(will_run, dict) else None
    if not isinstance(details, list):
        return None
    facts: list[PlanFact] = []
    for item in details:
        label, value = (
            (item.get("label"), item.get("value")) if isinstance(item, dict) else (None, None)
        )
        if _text(label) != label or _text(value) != value or label is None or value is None:
            return None
        facts.append(PlanFact(label=label, value=value))
    return facts


def _whole_plan(facts: list[PlanFact]) -> bool:
    """Whether the facts say where it acts and what it does there."""
    labels = {fact.label for fact in facts}
    explores = PlanFact(label="Kind", value="Finds issues") in facts
    return bool(labels & {"Site", "Platform"}) and (explores or "What to do" in labels)


def _shortened(facts: list[PlanFact]) -> bool:
    """Whether Zof cut a value to fit, which it marks in the value itself."""
    return any(f.value.endswith("…") or "on the routine page" in f.value for f in facts)


async def _routine_path(
    request: RunRequest, label: str | None, user_id: str, lookup: RepositoryLookup
) -> str:
    """The console page of the routine shown, or the list when its name doesn't settle which."""
    routine_id = request.routine_id
    if routine_id is None and label is not None:
        # Zof's preview names the routine ("Record Checkout") but not its id.
        name = re.sub(r"^(?:Record|Test|Run|Find issues:) ", "", label)
        listed = await list_routines(user_id, lookup=lookup)
        if isinstance(listed, RoutineList) and not listed.truncated:
            cut = name.removesuffix("…")
            ids = [
                routine.routine_id
                for routine in listed.routines
                if routine.name == name or (cut != name and routine.name.startswith(cut))
            ]
            routine_id = ids[0] if len(ids) == 1 else None
    return "/routines" if routine_id is None else f"/routines/{routine_id}"


def _yes_not_taken(error: dict[str, Any]) -> bool:
    """Zof refused the confirmation itself: expired, used, not this person's, or an older plan."""
    missing = error.get("missing")
    codes = [m.get("code") for m in missing if isinstance(m, dict)] if missing else []
    return error.get("code") in ("confirm_invalid", "plan_changed") or "plan_changed" in codes


async def start(
    request: RunRequest, user_id: str, *, lookup: RepositoryLookup | None = None
) -> RunAnswer:
    """Preview, then confirm a free run as *user_id*; a paid one waits for the person in Zof.

    A run from a plan is confirmed only with the ``confirmation`` of the plan the person saw,
    and ``show_only`` confirms nothing.
    """
    lookup = lookup if lookup is not None else await lookup_from_env()
    console = configured_console_origin()
    if not isinstance(lookup, ControlPlaneRepositories) or console is None:
        return NOT_CONNECTED
    tool, arguments = _TOOLS[request.kind], request.arguments()
    try:
        ok, preview = await _call(tool, arguments, user_id, lookup)
        if not ok:
            return _refusal(preview, console)
        label = (
            _text(preview.get("will_run", {}).get("label"), 200)
            if isinstance(preview.get("will_run"), dict)
            else None
        )
        token = preview.get("confirm_token")
        if preview.get("status") != "preview" or not isinstance(token, str):
            return PAUSED
        facts = _facts(preview)
        labels = {fact.label for fact in facts or []}
        if request.target == "web" and "Platform" in labels:
            return RunAnswer(
                outcome="refused",
                message="That routine tests a desktop app, not a website. Pick another one.",
            )
        if not _free(preview):
            credits = preview.get("estimated_credits")
            cost = f"about {credits:g} credits" if type(credits) in (int, float) else "credits"
            return RunAnswer(
                outcome="needs_approval",
                message=f"{label or 'This run'} costs {cost}, so a person approves it in Zof.",
                label=label,
            )
        # Only a start from saved steps names their version; anything else approves a plan.
        from_plan = request.kind != "mobile" and "Version" not in labels

        async def show(message: str) -> RunAnswer:
            url = console + await _routine_path(request, label, user_id, lookup)
            if not facts or (from_plan and not _whole_plan(facts)):
                detail = "Zof couldn't read this routine's plan, so nothing started."
                see = Missing(code="plan_unreadable", detail="Open it in Zof", fix_url=url)
                return RunAnswer(outcome="refused", message=detail, missing=[see])
            return RunAnswer(
                outcome="needs_confirmation",
                message=message,
                label=label,
                plan=facts,
                plan_url=url,
                plan_shortened=_shortened(facts),
                confirmation=token,
            )

        unreadable = from_plan and (not facts or not _whole_plan(facts))
        if request.show_only or unreadable or (from_plan and request.confirmation is None):
            return await show("Check the plan. Nothing starts until you press Start.")
        confirm = {**arguments, "confirm_token": request.confirmation or token}
        ok, started = await _call(tool, confirm, user_id, lookup)
        if not ok and request.confirmation is not None and _yes_not_taken(started):
            if from_plan:
                return await show("The plan changed or your approval expired. Check it again.")
            # Steps saved since start at once on a new ask, so this yes isn't carried over.
            stale = "The routine changed or your approval expired. Nothing started; run it again."
            return RunAnswer(outcome="refused", message=stale)
    except _NotLinked:
        return NOT_LINKED
    except _Unavailable as exc:
        return NOT_CONNECTED if exc.args == ("not_connected",) else PAUSED
    except (TimeoutError, httpx.HTTPError):
        return PAUSED
    if not ok:
        return _refusal(started, console)
    run_id, run_kind = started.get("run_id"), started.get("kind")
    if (
        started.get("status") != "started"
        or not isinstance(run_id, str)
        or not _RUN_ID.fullmatch(run_id)
        or run_kind not in ("routine", "mobile")
    ):
        return PAUSED
    return RunAnswer(
        outcome="started",
        message=f"Started {label or 'the run'}.",
        run_id=run_id,
        run_kind=run_kind,
        label=label,
        watch_url=_console_link(started.get("watch_url"), console),
    )


def _routine(row: object) -> Routine | None:
    """One listed routine, or ``None`` when a field the choice needs is missing."""
    if not isinstance(row, dict):
        return None
    routine_id, name, site = row.get("routine_id"), _text(row.get("name"), 200), row.get("site")
    if (
        not isinstance(routine_id, str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", routine_id)
        or name is None
        or not isinstance(site, str)
    ):
        return None
    target = row.get("target")
    if target not in ("web", "desktop"):
        # An offline desktop routine has words where a website has its host; a host alone proves
        # nothing, because an online desktop routine has one too.
        target = None if _HOST.fullmatch(site) else "desktop"
    last = row.get("last_result")
    return Routine(
        routine_id=routine_id,
        name=name,
        site=site[:200],
        environment=_text(row.get("environment"), 40),
        last_result=_text(last.get("status"), 60) if isinstance(last, dict) else None,
        paused=row.get("paused") is True,
        can_run=row.get("can_run") is True,
        target=target,
    )


async def list_routines(
    user_id: str, *, lookup: RepositoryLookup | None = None
) -> RoutineList | RunAnswer:
    """The routines *user_id* can pick from; a refusal or a failed read is a :class:`RunAnswer`."""
    lookup = lookup if lookup is not None else await lookup_from_env()
    console = configured_console_origin()
    if not isinstance(lookup, ControlPlaneRepositories) or console is None:
        return NOT_CONNECTED
    try:
        ok, answer = await _call("zof_list_routines", {}, user_id, lookup)
    except _NotLinked:
        return NOT_LINKED
    except _Unavailable as exc:
        return NOT_CONNECTED if exc.args == ("not_connected",) else PAUSED
    except (TimeoutError, httpx.HTTPError):
        return PAUSED
    if not ok:
        return _refusal(answer, console)
    rows = answer.get("routines")
    if not isinstance(rows, list):
        return PAUSED
    routines = [r for row in rows[:_MAX_ROUTINES] if (r := _routine(row)) is not None]
    truncated = answer.get("truncated") is True or len(rows) > _MAX_ROUTINES
    return RoutineList(routines=routines, truncated=truncated)


def valid_run_id(run_id: str) -> bool:
    return _RUN_ID.fullmatch(run_id) is not None


async def read(
    run_id: str,
    run_kind: Literal["routine", "mobile"],
    user_id: str,
    *,
    wait_s: int = 1,
    lookup: RepositoryLookup | None = None,
) -> RunResult | RunAnswer:
    """The run's state as *user_id* sees it; a refusal comes back as a :class:`RunAnswer`."""
    lookup = lookup if lookup is not None else await lookup_from_env()
    console = configured_console_origin()
    if not isinstance(lookup, ControlPlaneRepositories) or console is None:
        return NOT_CONNECTED
    arguments = {"run_id": run_id, "kind": run_kind, "wait_s": max(1, min(wait_s, 50))}
    try:
        ok, answer = await _call("zof_wait_for_run", arguments, user_id, lookup)
    except _NotLinked:
        return NOT_LINKED
    except _Unavailable as exc:
        return NOT_CONNECTED if exc.args == ("not_connected",) else PAUSED
    except (TimeoutError, httpx.HTTPError):
        return PAUSED
    if not ok:
        return _refusal(answer, console)
    result = answer.get("result")
    if answer.get("finished") is not True or not isinstance(result, dict):
        return RunResult(state="running", summary="Running.")
    return _result(result, console)


def _state(result: dict[str, Any]) -> Literal["passed", "failed", "unknown"]:
    """Passed or failed only when the verdict and the status agree; any other ending is neither."""
    passed, status = result.get("passed"), result.get("status")
    if passed is True and (status is None or str(status).startswith("passed")):
        return "passed"
    return "failed" if passed is False and status in (None, "failed") else "unknown"


def _steps(value: object) -> Steps | None:
    if not isinstance(value, dict):
        return None
    passed, total = value.get("passed"), value.get("total")
    if type(passed) is not int or type(total) is not int or not 0 <= passed <= total or not total:
        return None
    return Steps(passed=passed, total=total)


def _sentences(summary: str, word: str | None) -> list[str]:
    """The summary's own sentences, without what the status, steps and failures already say."""
    text = summary.strip()
    if word and text.startswith(f"{word}: "):
        text = text[len(word) + 2 :]
    facts = _SUMMARY_FACTS.search(text)
    if facts:
        text = text[: facts.start()]
    sentences = [part.strip() for part in _SENTENCE_END.split(text) if part.strip()]
    if sentences and (
        (word and sentences[0].rstrip(".") == word) or _FAILED_AT.fullmatch(sentences[0])
    ):
        sentences = sentences[1:]
    return sentences


def _failure(item: dict[str, Any], state: str, said: str) -> str | None:
    """``Failed at step 11: Click``, with the reason only when the summary doesn't give it."""
    what, why, step = _text(item.get("what"), 300), _text(item.get("why"), 300), item.get("step")
    if what is None:
        return None
    line = what
    if type(step) is int:
        at = f"Failed at step {step}" if state == "failed" else f"Step {step} didn't work"
        line = at if what == f"Step {step}" else f"{at}: {what}"
    return line if why is None or why in said else f"{line.rstrip('.')}. {why}"


def _result(result: dict[str, Any], console: str) -> RunResult:
    state, word = _state(result), _text(result.get("status_word"), 60)
    raw = result.get("summary") if isinstance(result.get("summary"), str) else ""
    steps, sentences = _steps(result.get("steps")), _sentences(raw, word)
    if steps and sentences and _ALL_PASSED.fullmatch(sentences[0]):
        sentences = sentences[1:]
    # A mobile summary is its goals and findings, which nothing else here shows.
    shown = len(sentences) if result.get("kind") == "mobile" else 1
    code = _FAILURE_CODE.search(raw)
    said, listed = " ".join(sentences), result.get("failures")
    failures = [
        line
        for item in (listed if isinstance(listed, list) else [])[:10]
        if isinstance(item, dict) and (line := _failure(item, state, said))
    ]
    return RunResult(
        state=state,
        status_word=word,
        summary=_text(" ".join(sentences[:shown])) or "",
        steps=steps,
        helped=True if result.get("status") == "passed_with_assist" else None,
        report_url=_console_link(result.get("report_url"), console),
        failures=failures,
        more=_text(" ".join(sentences[shown:])),
        code=code[1] if code else None,
    )
