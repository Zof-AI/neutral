"""Zof runs asked for in a room: the Started receipt records the run's room; the Result follows.

Only this server writes ``zof.test_run`` items; a client's copy is turned into a reference when it
is parsed, so a room's run list can't be forged. Agents never start runs here: they use their own
Zof tools.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Final, Literal

from zof_neutral.db.db_models import current_workspace_id
from zof_neutral.runtime import session_stream
from zof_neutral.server import zof_runs
from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_READ
from zof_neutral.server.permissions import check_session_access
from zof_neutral.server.schemas import OutputItemDoneEvent
from zof_neutral.stores.conversation_store import ConversationStore
from zof_neutral.stores.entities import ConversationItem, NewConversationItem, ResourceEventData
from zof_neutral.stores.entities.conversation import ZOF_TEST_RUN_EVENT
from zof_neutral.stores.permission_store import PermissionStore
from zof_neutral.util.backoff import retry_delay

VIEW_ONLY: Final = zof_runs.RunAnswer(
    outcome="refused", message="You can only view this room, so you can't start a run here."
)
PLAN_WAITING: Final = "A plan is waiting for the person who asked to confirm it."
# A run is watched for at most this long; a later read of the receipt resumes it.
_COLLECTION_WINDOW_SECONDS: Final = 3 * 60 * 60
_WAIT_SECONDS: Final = 45
_MAX_COLLECTORS: Final = 32
_MAX_PAUSES: Final = 8


_RUN_ASK: Final = re.compile(r"^(?:please\s+)?run\b[\s:,-]*(?P<what>.*)$", re.I | re.S)
_MOBILE: Final = re.compile(r"\b(?:android|mobile|phone|apk)\b", re.I)
_DESKTOP: Final = re.compile(r"\b(?:desktop|windows|linux)\b", re.I)
_PLATFORM: Final = re.compile(r"\b(windows|linux)\b", re.I)
_FILLER: Final = re.compile(
    r"^(?:(?:the|a|an|my|our)\s+)?|\s+(?:routine|test|run|please)\s*[.!]?\s*$", re.I
)


def chat_request(text: str) -> zof_runs.RunRequest | None:
    """``@Zof run …`` as a run request, or ``None`` for anything else (it stays a question).

    Only the kind is read here; which routine, app or build is the console's to resolve, and it
    asks back with choices when the words match more than one.
    """
    match = _RUN_ASK.match(text.strip())
    if match is None:
        return None
    what = _FILLER.sub("", match["what"].strip()).strip()[:200]
    if _MOBILE.search(what):
        return zof_runs.RunRequest(kind="mobile")
    if _DESKTOP.search(what):
        said = _PLATFORM.search(what)
        platform = None if said is None else "windows" if said[1].lower() == "windows" else "linux"
        return zof_runs.RunRequest(kind="desktop", platform=platform, plan=what or None)
    return zof_runs.RunRequest(kind="routine", name=what or None)


def chat_reply(answer: zof_runs.RunAnswer) -> str:
    """The room's text answer to ``@Zof run``; the card beside it carries choices and links."""
    if answer.outcome == "started":
        return f"{answer.message} Watch it live in this room; the result is posted here."
    if answer.outcome == "needs_choice":
        options = ", ".join(choice.label for choice in answer.choices[:8])
        return f"{answer.message} Pick one on the card, or say `@Zof run <name>`: {options}."
    if answer.outcome == "needs_confirmation":
        return (
            "The plan is ready to check. Nothing starts until the person who asked presses Start."
        )
    return answer.message


def _key(*parts: str) -> str:
    return hashlib.sha256(json.dumps(["zof-test-run-v1", *parts]).encode()).hexdigest()[:32]


def run_key(session_id: str, run_id: str) -> str:
    return _key(str(current_workspace_id()), session_id, "run", run_id)


def _marker(
    key: str, resource_type: str, resource_id: str, resource: dict[str, Any]
) -> NewConversationItem:
    return NewConversationItem(
        stable_id=key,
        response_id=key,
        type="resource_event",
        data=ResourceEventData(
            event_type=ZOF_TEST_RUN_EVENT,
            resource_type=resource_type,
            resource_id=resource_id,
            resource=resource,
        ),
    )


def _is_run_marker(item: ConversationItem | None, run_id: str) -> bool:
    data = item.data if item is not None else None
    return (
        isinstance(data, ResourceEventData)
        and data.event_type == ZOF_TEST_RUN_EVENT
        and data.resource_type == "zof_test_run"
        and data.resource_id == run_id
        and (data.resource or {}).get("run_id") == run_id
    )


class RoomRuns:
    """Starts runs for room members and posts their receipts; one per server process."""

    def __init__(self, store: ConversationStore, permissions: PermissionStore | None) -> None:
        self._store = store
        self._permissions = permissions
        self._collecting: dict[str, asyncio.Task[None]] = {}

    def _can_edit(self, user_id: str, session_id: str) -> bool:
        if self._permissions is None:
            return True  # A single-user server: the person owns every room.
        return check_session_access(
            user_id, session_id, LEVEL_EDIT, self._permissions, self._store
        )

    def _level(self, user_id: str, session_id: str) -> Literal["none", "read", "edit"]:
        if self._can_edit(user_id, session_id):
            return "edit"
        assert self._permissions is not None  # _can_edit is True without a permission store.
        readable = check_session_access(
            user_id, session_id, LEVEL_READ, self._permissions, self._store
        )
        return "read" if readable else "none"

    async def access(self, user_id: str, session_id: str) -> Literal["none", "read", "edit"]:
        """What *user_id* may do with *session_id*'s runs: nothing, see them, or start them."""
        return await asyncio.to_thread(self._level, user_id, session_id)

    async def _append(self, session_id: str, item: NewConversationItem) -> ConversationItem:
        (saved,) = await asyncio.to_thread(self._store.append, session_id, [item])
        if not saved.deduplicated:
            event = OutputItemDoneEvent(type="response.output_item.done", item=saved.to_api_dict())
            session_stream.publish(session_id, event.model_dump())
        return saved

    async def started_in(self, session_id: str, run_id: str) -> bool:
        """Whether *run_id* was started in *session_id*: the live view shows only those."""
        if not zof_runs.valid_run_id(run_id):
            return False
        item = await asyncio.to_thread(
            self._store.get_item, session_id, run_key(session_id, run_id)
        )
        return _is_run_marker(item, run_id)

    async def start(
        self, session_id: str, user_id: str, request: zof_runs.RunRequest, *, source: str
    ) -> zof_runs.RunAnswer:
        """Start *request* as *user_id* from *session_id* and post what happened there."""
        answer, items = await self.prepare(session_id, user_id, request, source=source)
        for item in items:
            await self._append(session_id, item)
        return answer

    async def prepare(
        self, session_id: str, user_id: str, request: zof_runs.RunRequest, *, source: str
    ) -> tuple[zof_runs.RunAnswer, list[NewConversationItem]]:
        """Start *request* as *user_id*; return the answer and the room items to post with it.

        *source* is the asking message's id, or ``"card"``; one answer per source is kept. A
        chat turn posts the items after its own reply, so they read in order.
        """
        if not await asyncio.to_thread(self._can_edit, user_id, session_id):
            return VIEW_ONLY, []
        answer = await zof_runs.start(request, user_id)
        workspace = str(current_workspace_id())
        asked = request.model_dump(
            mode="json",
            exclude_none=True,
            exclude_defaults=True,
            exclude={"confirmation"},
        )
        if answer.outcome == "started" and answer.run_id is not None:
            resource = {
                "run_id": answer.run_id,
                "run_kind": answer.run_kind,
                "label": answer.label,
                "watch_url": answer.watch_url,
                "asked_by": user_id,
                "state": "running",
            }
            if request.confirmation is not None:
                resource["request"] = asked  # So the card that showed the plan stops asking.
            self.collect(session_id, answer.run_id, answer.run_kind or "routine", user_id)
            key = run_key(session_id, answer.run_id)
            return answer, [_marker(key, "zof_test_run", answer.run_id, resource)]
        asks = ("needs_choice", "needs_confirmation", "needs_approval", "refused")
        if answer.outcome in asks and source != "card":
            # The asker's message gets one card: a choice, a plan, the approval link, or why not.
            shown = answer
            if answer.outcome == "needs_confirmation":
                # Members may have no Zof access: the asker's page asks Zof for the plan itself.
                shown = zof_runs.RunAnswer(outcome=answer.outcome, message=PLAN_WAITING)
            resource = {
                **shown.model_dump(mode="json", exclude_none=True, exclude_defaults=True),
                "asked_by": user_id,
                "request": asked,
            }
            key = _key(workspace, session_id, "ask", source)
            return answer, [_marker(key, "zof_test_request", source, resource)]
        return answer, []

    def collect(
        self, session_id: str, run_id: str, run_kind: Literal["routine", "mobile"], user_id: str
    ) -> None:
        """Watch the run until it finishes, then post its Result; at most one watcher per run."""
        key = run_key(session_id, run_id)
        if key in self._collecting or len(self._collecting) >= _MAX_COLLECTORS:
            return
        # create_task copies this request's workspace ContextVar, so the receipt lands in it.
        task = asyncio.create_task(
            self._collect(session_id, run_id, run_kind, user_id), name=f"zof-test-run-{key}"
        )
        self._collecting[key] = task

        def finished(done: asyncio.Task[None]) -> None:
            self._collecting.pop(key, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)

    async def _collect(
        self, session_id: str, run_id: str, run_kind: Literal["routine", "mobile"], user_id: str
    ) -> None:
        result_key = _key(str(current_workspace_id()), session_id, "result", run_id)
        pauses = 0
        try:
            async with asyncio.timeout(_COLLECTION_WINDOW_SECONDS):
                while pauses < _MAX_PAUSES:
                    if await asyncio.to_thread(self._store.get_item, session_id, result_key):
                        return
                    answer = await zof_runs.read(run_id, run_kind, user_id, wait_s=_WAIT_SECONDS)
                    if isinstance(answer, zof_runs.RunAnswer):
                        if answer.outcome != "paused":
                            return  # Unlinked or disconnected: a later read resumes.
                        pauses += 1
                        await asyncio.sleep(
                            retry_delay(pauses, base_seconds=2.0, max_seconds=30.0)
                        )
                        continue
                    pauses = 0
                    if answer.state == "running":
                        continue
                    resource = {"run_id": run_id, **answer.model_dump(mode="json")}
                    await self._append(
                        session_id, _marker(result_key, "zof_test_result", run_id, resource)
                    )
                    return
        except TimeoutError:
            return

    async def stop(self) -> None:
        tasks = list(self._collecting.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
