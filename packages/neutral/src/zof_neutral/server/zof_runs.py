"""Start a Zof test for one signed-in person, through the console's run tools, and read its result.

The console tools are the ones coding agents call over MCP; Neutral calls them server-side with a
``zof-console-mcp`` token naming the person, so the token never reaches the browser. A free run
starts at once. A paid run is never confirmed here: the person approves it in Zof.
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
_logger = logging.getLogger(__name__)

Outcome = Literal[
    "started",
    "needs_choice",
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


class RunResult(BaseModel):
    """A run's state for a receipt; ``passed`` is true only for a pass the console reported."""

    state: Literal["running", "passed", "failed", "unknown"]
    summary: str
    report_url: str | None = None
    failures: list[str] = Field(default_factory=list)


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


async def start(
    request: RunRequest, user_id: str, *, lookup: RepositoryLookup | None = None
) -> RunAnswer:
    """Preview, then confirm a free run as *user_id*; a paid one waits for the person in Zof."""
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
        if not _free(preview):
            credits = preview.get("estimated_credits")
            cost = f"about {credits:g} credits" if type(credits) in (int, float) else "credits"
            return RunAnswer(
                outcome="needs_approval",
                message=f"{label or 'This run'} costs {cost}, so a person approves it in Zof.",
                label=label,
            )
        ok, started = await _call(tool, {**arguments, "confirm_token": token}, user_id, lookup)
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
    passed = result.get("passed")
    # Only an explicit pass or fail counts; anything else is unknown, never passed.
    state = "passed" if passed is True else "failed" if passed is False else "unknown"
    failures = [
        _text(f.get("what"), 300) or ""
        for f in (result.get("failures") or [])[:10]
        if isinstance(f, dict) and _text(f.get("what"))
    ]
    return RunResult(
        state=state,
        summary=_text(result.get("summary")) or "Finished.",
        report_url=_console_link(result.get("report_url"), console),
        failures=failures,
    )
