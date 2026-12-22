"""Room receipts for Zof test runs: Started records the run's room, then the Result follows."""

import asyncio
import json

import pytest

from tests._helpers.polling import poll_until_async
from zof_neutral.db.utils import generate_agent_id
from zof_neutral.runtime import session_stream
from zof_neutral.server import zof_room_runs, zof_runs
from zof_neutral.server.auth import LEVEL_EDIT, LEVEL_READ
from zof_neutral.server.routes._sessions.helpers import _build_new_item
from zof_neutral.server.schemas import SessionEventInput
from zof_neutral.server.zof_room_runs import VIEW_ONLY, RoomRuns, run_key
from zof_neutral.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.stores.entities.conversation import ZOF_TEST_RUN_EVENT, ResourceEventData
from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

STARTED = zof_runs.RunAnswer(
    outcome="started", message="Started Run Checkout.", run_id="jrun_1", run_kind="routine",
    label="Run Checkout",
)  # fmt: skip
EDITOR, VIEWER = "editor@example.test", "viewer@example.test"


@pytest.fixture
def room(db_uri: str) -> tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, str]:
    store = SqlAlchemyConversationStore(db_uri)
    grants = SqlAlchemyPermissionStore(db_uri)
    agent_id = generate_agent_id()
    SqlAlchemyAgentStore(db_uri).create(agent_id, name="helper", bundle_location="test:///bundle")
    session = store.create_conversation(agent_id=agent_id)
    for user, level in [(EDITOR, LEVEL_EDIT), (VIEWER, LEVEL_READ)]:
        grants.ensure_user(user)
        grants.grant(user, session.id, level)
    return store, grants, session.id


async def test_a_started_run_is_recorded_in_its_room_and_its_result_follows(
    room: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, grants, session_id = room
    reads: list[str] = []

    async def fake_start(request: zof_runs.RunRequest, user_id: str) -> zof_runs.RunAnswer:
        assert user_id == EDITOR
        return STARTED

    async def fake_read(run_id: str, run_kind: str, user_id: str, *, wait_s: int = 1) -> object:
        reads.append(user_id)
        if len(reads) == 1:
            return zof_runs.RunResult(state="running", summary="Running.")
        return zof_runs.RunResult(state="failed", summary="1 step failed.", failures=["Pay"])

    monkeypatch.setattr(zof_runs, "start", fake_start)
    monkeypatch.setattr(zof_runs, "read", fake_read)
    runs = RoomRuns(store, grants)
    answer = await runs.start(session_id, EDITOR, zof_runs.RunRequest(kind="routine"), source="m1")
    assert answer is STARTED
    assert await runs.started_in(session_id, "jrun_1")
    assert not await runs.started_in(session_id, "jrun_2")
    started = store.get_item(session_id, run_key(session_id, "jrun_1"))
    assert isinstance(started.data, ResourceEventData)
    assert started.data.resource["asked_by"] == EDITOR

    def result_posted() -> bool:
        items = store.list_items(session_id, type="resource_event", limit=10).data
        return any(i.data.resource_type == "zof_test_result" for i in items)  # type: ignore[union-attr]

    await poll_until_async(result_posted, timeout_s=5)
    assert reads == [EDITOR, EDITOR]
    await runs.stop()


async def test_a_view_only_member_starts_nothing(
    room: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, grants, session_id = room

    async def never(*_args: object) -> zof_runs.RunAnswer:
        raise AssertionError("no console call for a view-only member")

    monkeypatch.setattr(zof_runs, "start", never)
    answer = await RoomRuns(store, grants).start(
        session_id, VIEWER, zof_runs.RunRequest(kind="routine"), source="m1"
    )
    assert answer is VIEW_ONLY


async def test_a_choice_is_posted_once_for_the_asking_message(
    room: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, grants, session_id = room
    choice = zof_runs.RunAnswer(
        outcome="needs_choice", message="Which routine?", choice_field="routine_id",
        choices=[zof_runs.Choice(value="jrn_a", label="Checkout")],
    )  # fmt: skip

    async def fake_start(*_args: object) -> zof_runs.RunAnswer:
        return choice

    monkeypatch.setattr(zof_runs, "start", fake_start)
    runs = RoomRuns(store, grants)
    for _ in range(2):
        await runs.start(session_id, EDITOR, zof_runs.RunRequest(kind="routine"), source="m1")
    cards = [
        i
        for i in store.list_items(session_id, type="resource_event", limit=10).data
        if i.data.resource_type == "zof_test_request"  # type: ignore[union-attr]
    ]
    assert len(cards) == 1
    assert cards[0].data.resource["choices"][0]["value"] == "jrn_a"  # type: ignore[union-attr]


async def test_a_waiting_plan_reaches_the_room_without_the_plan_or_its_approval(
    room: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, grants, session_id = room
    asked: list[tuple[str, str | None]] = []
    published: list[object] = []

    async def fake_start(request: zof_runs.RunRequest, user_id: str) -> zof_runs.RunAnswer:
        asked.append((user_id, request.confirmation))
        if request.confirmation:
            return STARTED
        return zof_runs.RunAnswer(
            outcome="needs_confirmation", message="Check the plan.", label="Record Secret name",
            plan=[zof_runs.PlanFact(label="Site", value="shop.example.test")],
            plan_url="https://console.example.test/routines/jrn_x", confirmation="tok-secret",
        )  # fmt: skip

    async def unlinked(*_args: object, **_kwargs: object) -> zof_runs.RunAnswer:
        return zof_runs.NOT_LINKED

    monkeypatch.setattr(zof_runs, "start", fake_start)
    monkeypatch.setattr(zof_runs, "read", unlinked)
    monkeypatch.setattr(session_stream, "publish", lambda _room, event: published.append(event))
    runs = RoomRuns(store, grants)
    request = zof_runs.RunRequest(kind="routine", name="checkout")
    answer = await runs.start(session_id, EDITOR, request, source="m1")
    assert answer.confirmation == "tok-secret"  # The asker's own answer has it all.

    # What every member gets: the live event, and the stored item after a reload.
    (saved,) = store.list_items(session_id, type="resource_event", limit=10).data
    (event,) = published
    for raw in (json.dumps(event), json.dumps(saved.to_api_dict())):
        for hidden in ("tok-secret", "shop.example.test", "Secret name", "jrn_x"):
            assert hidden not in raw
    assert isinstance(saved.data, ResourceEventData)
    assert saved.data.resource == {
        "outcome": "needs_confirmation",
        "message": "A plan is waiting for the person who asked to confirm it.",
        "asked_by": EDITOR,
        "request": {"kind": "routine", "name": "checkout"},
    }

    confirmed = request.model_copy(update={"confirmation": "tok-secret"})
    assert await runs.start(session_id, VIEWER, confirmed, source="card") is VIEW_ONLY
    assert asked == [(EDITOR, None)]
    # The run names the request it answers, so the waiting card can settle; never the approval.
    await runs.start(session_id, EDITOR, confirmed, source="card")
    run = store.get_item(session_id, run_key(session_id, "jrun_1"))
    assert run is not None
    assert "tok-secret" not in json.dumps([run.to_api_dict(), published])
    assert isinstance(run.data, ResourceEventData)
    assert run.data.resource["request"] == {"kind": "routine", "name": "checkout"}
    await runs.stop()


def test_a_client_copy_of_a_run_receipt_is_only_a_reference() -> None:
    marker = {
        "event_type": ZOF_TEST_RUN_EVENT,
        "resource_type": "zof_test_run",
        "resource_id": "jrun_1",
        "resource": {"run_id": "jrun_1"},
    }
    copy = _build_new_item(SessionEventInput(type="resource_event", data=marker), "turn")
    assert isinstance(copy.data, ResourceEventData)
    assert copy.data.event_type == "zof.test_run.reference"
    assert not zof_room_runs._is_run_marker(
        type("Item", (), {"data": copy.data})(),
        "jrun_1",  # type: ignore[arg-type]
    )


async def test_started_in_refuses_a_bad_run_id(
    room: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, str],
) -> None:
    store, grants, session_id = room
    assert not await RoomRuns(store, grants).started_in(session_id, "a/b")
    await asyncio.sleep(0)


async def test_access_reads_the_rooms_grants(
    room: tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore, str],
) -> None:
    store, grants, session_id = room
    grants.ensure_user("stranger@example.test")
    runs = RoomRuns(store, grants)
    assert await runs.access(EDITOR, session_id) == "edit"
    assert await runs.access(VIEWER, session_id) == "read"
    assert await runs.access("stranger@example.test", session_id) == "none"
