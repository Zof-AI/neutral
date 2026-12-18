"""Session authorization, revision binding and durable Zof replies."""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from unittest.mock import AsyncMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from tests._helpers.polling import poll_until_async
from tests.server import test_zof_verification as evidence
from zof_neutral.db.db_models import current_workspace_id, workspace_scope
from zof_neutral.db.utils import generate_agent_id
from zof_neutral.errors import ZofNeutralError
from zof_neutral.runtime import session_stream
from zof_neutral.server import zof_policy_verdict, zof_repository_binding
from zof_neutral.server.auth import LEVEL_OWNER, LEVEL_READ
from zof_neutral.server.routes._sessions.helpers import (
    _build_new_item,
    _parse_external_conversation_item,
)
from zof_neutral.server.routes.imports import ImportItemInput
from zof_neutral.server.routes.sessions import routes_zof_check
from zof_neutral.server.routes.sessions.routes_zof_check import _posted_commit
from zof_neutral.server.schemas import SessionEventInput
from zof_neutral.server.zof_verification import (
    LedgerEntry,
    VerificationReceipt,
    ZofVerificationClient,
    ZofVerificationError,
)
from zof_neutral.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from zof_neutral.stores.entities import ConversationItem, MessageData, NewConversationItem
from zof_neutral.stores.entities.conversation import ZOF_VERIFICATION_EVENT, ResourceEventData
from zof_neutral.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore

_REPO = "example/checkout"
_COMMIT = "ab" * 20
_LINK = f"https://github.com/{_REPO}/commit/{_COMMIT}"
_RUN = "arun_" + "A" * 26


@pytest.mark.parametrize(
    "text",
    [
        _LINK[:-1],
        _LINK + "0",
        _LINK + "?target=other",
        _LINK + "#target",
        _LINK + "/",
        _LINK.replace("github.com", "example.test"),
        _LINK + " " + _LINK.replace(_COMMIT, "0" * 40),
        _LINK.replace("github.com/", "example.test/?ref=https://github.com/"),
    ],
)
def test_ambiguous_or_unpinned_post(text: str) -> None:
    item = ConversationItem(
        id="item",
        type="message",
        status="completed",
        response_id="turn",
        created_at=1,
        data=MessageData(
            role="assistant", agent="helper", content=[{"type": "output_text", "text": text}]
        ),
    )
    with pytest.raises(ZofNeutralError, match="one full GitHub commit link"):
        _posted_commit(item)


def test_the_commits_repository_comes_from_its_posted_link() -> None:
    text = f"See [the fix](https://github.com/Other/Ledger/commit/{_COMMIT.upper()})."
    item = ConversationItem(
        id="item",
        type="message",
        status="completed",
        response_id="turn",
        created_at=1,
        data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
    )
    assert _posted_commit(item) == ("other/ledger", _COMMIT)


def test_transcript_ingress_preserves_verification_events_as_references() -> None:
    marker = {
        "event_type": ZOF_VERIFICATION_EVENT,
        "resource_type": "zof_check",
        "resource_id": "original",
        "resource": {"status": "running"},
    }
    copies = (
        _build_new_item(SessionEventInput(type="resource_event", data=marker), "turn"),
        _parse_external_conversation_item(
            SessionEventInput(
                type="external_conversation_item",
                data={"item_type": "resource_event", "item_data": marker},
            )
        ),
        ImportItemInput(type="resource_event", response_id="turn", data=marker).to_item(),
    )
    for copy in copies:
        assert isinstance(copy.data, ResourceEventData)
        assert copy.data.event_type == "zof.verification.reference"
        assert copy.data.resource_id == "original" and copy.data.resource == marker["resource"]


def test_historical_terminal_marker_identifies_its_original_companion() -> None:
    key = "a" * 32
    result_id = routes_zof_check._item_key(key, "result")
    posted = routes_zof_check.PostedCheck(
        source_item_id="source", repo=_REPO, commit=_COMMIT, run_id=_RUN, status="passed"
    )
    old_marker = routes_zof_check._marker(result_id, posted)
    item = ConversationItem(
        id=result_id,
        type=old_marker.type,
        response_id=old_marker.response_id,
        status="completed",
        data=old_marker.data,
        created_at=1,
    )
    receipt = routes_zof_check._read_marker(item, key, "source", _REPO, _COMMIT)
    assert receipt.result_item_id == result_id
    assert receipt.legacy_answer_item_id == routes_zof_check._item_key(key, "answer")
    with pytest.raises(ZofNeutralError, match="saved record"):
        routes_zof_check._read_marker(item, "b" * 32, "source", _REPO, _COMMIT)


def test_a_saved_marker_never_carries_a_policy_verdict() -> None:
    key = "a" * 32
    verdict = {"verdict": "pass", "source": "control_plane", "decided_at": "2026-12-11T12:00:00Z"}
    posted = routes_zof_check.PostedCheck(
        source_item_id="source", repo=_REPO, commit=_COMMIT, run_id=_RUN, status="running"
    )
    marker = routes_zof_check._marker(key, posted.model_copy(update={"policy_verdict": verdict}))
    assert isinstance(marker.data, ResourceEventData)
    assert "policy_verdict" not in marker.data.resource
    # A row that somehow holds one is read without it: verdicts are read per request.
    tampered = ResourceEventData(
        **{
            **marker.data.model_dump(),
            "resource": {**marker.data.resource, "policy_verdict": verdict},
        }
    )
    item = ConversationItem(
        id=key, type=marker.type, response_id=key, status="completed", data=tampered, created_at=1
    )
    assert (
        routes_zof_check._read_marker(item, key, "source", _REPO, _COMMIT).policy_verdict is None
    )


async def test_authorized_check_is_recoverable_from_the_original_session(
    auth_app: FastAPI,
    auth_client: httpx.AsyncClient,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    grants = SqlAlchemyPermissionStore(db_uri)
    agent_id = generate_agent_id()
    SqlAlchemyAgentStore(db_uri).create(agent_id, name="helper", bundle_location="test:///bundle")
    session = store.create_conversation(agent_id=agent_id)
    other = store.create_conversation(agent_id=agent_id)
    owner, reader = "owner@example.test", "reader@example.test"
    for user, level in [(owner, LEVEL_OWNER), (reader, LEVEL_READ)]:
        grants.ensure_user(user)
        grants.grant(user, session.id, level)
    grants.grant(owner, other.id, LEVEL_OWNER)
    posted = store.append(
        session.id,
        [
            NewConversationItem(
                type="message",
                response_id=session.id,
                data=MessageData(
                    role="assistant",
                    agent="helper",
                    content=[{"type": "output_text", "text": f"[Change]({_LINK}). Also {_LINK}."}],
                ),
            )
        ],
    )[0]
    url = f"/v1/sessions/{session.id}/items/{posted.id}/zof-check"
    editor = {"X-Forwarded-Email": owner}
    viewer = {"X-Forwarded-Email": reader}
    monkeypatch.delenv("ZOF_VERIFICATION_URL", raising=False)
    assert (await auth_client.post(url, headers=editor)).status_code == 404
    unconfigured = (await auth_client.get(f"/v1/sessions/{session.id}", headers=viewer)).json()
    assert unconfigured["zof_verification_enabled"] is False
    assert "zof_verification_repository" not in unconfigured
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "test-only")
    monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", _REPO)
    starter = AsyncMock(return_value=_RUN)
    status = AsyncMock(return_value=VerificationReceipt(_RUN, "running", _REPO, _COMMIT))
    monkeypatch.setattr(ZofVerificationClient, "start", starter)
    monkeypatch.setattr(ZofVerificationClient, "status", status)
    configured = (await auth_client.get(f"/v1/sessions/{session.id}", headers=viewer)).json()
    assert configured["zof_verification_enabled"] is True
    assert "zof_verification_repository" not in configured
    assert (await auth_client.post(url, headers=viewer)).status_code == 403
    assert (await auth_client.get(url, headers=viewer)).status_code == 404
    assert (
        await auth_client.post(url.replace(session.id, other.id), headers=editor)
    ).status_code == 404
    starter.assert_not_called()
    # A lost start acknowledgement may hide a successfully opened upstream run.
    starter.side_effect = ZofVerificationError("upstream details")
    lost = await auth_client.post(url, headers=editor)
    assert lost.status_code == 503 and "upstream details" not in lost.text
    starter.side_effect = None
    async with aclosing(
        session_stream.subscribe(session.id, ready_event={"type": "ready"})
    ) as live:
        await anext(live)
        starts = await asyncio.gather(*(auth_client.post(url, headers=editor) for _ in range(2)))
        pending_event = await asyncio.wait_for(anext(live), timeout=2)
    assert all(r.status_code == 200 and r.json()["status"] == "running" for r in starts)
    started = starts[0]
    assert started.json()["result_item_id"] is None
    sent = starter.await_count
    assert sent >= 2
    assert len({call.kwargs["idempotency_key"] for call in starter.await_args_list}) == 1
    # An alternate supported spelling of the room id still finds the same run.
    replay = await auth_client.post(url.replace(session.id, str(UUID(session.id))), headers=editor)
    assert replay.json() == started.json()
    assert starter.await_count == sent
    assert starter.await_args is not None and starter.await_args.args == (_REPO, _COMMIT)
    assert (
        await auth_client.get(url, headers={"X-Forwarded-Email": "outsider@example.test"})
    ).status_code == 404
    status.return_value = VerificationReceipt(
        _RUN,
        "failed",
        _REPO,
        _COMMIT,
        "vr_test",
        "/private/bundle",
        "d" * 64,
        2,
        1,
        order_id="order-1",
        ledger_entries=(LedgerEntry("charge-1", 107, "USD"), LedgerEntry("charge-2", 107, "USD")),
    )
    # Shut down the original route collectors. A fresh application reading the same
    # database recovers the run using GET, without issuing a second start.
    await auth_app.router._shutdown()
    async with aclosing(
        session_stream.subscribe(session.id, ready_event={"type": "ready"})
    ) as live:
        await anext(live)
        fresh_app = await client.get(url)
        event = await asyncio.wait_for(anext(live), timeout=2)
    assert fresh_app.status_code == 200 and fresh_app.json()["status"] == "failed"
    assert starter.await_count == sent
    responses = await asyncio.gather(*(auth_client.get(url, headers=viewer) for _ in range(2)))
    assert all(r.status_code == 200 and r.json()["status"] == "failed" for r in responses)
    receipt = responses[0].json()
    assert "evidence_url" not in receipt
    assert receipt["order_id"] == "order-1"
    assert receipt["ledger_entries"] == [
        {"charge_id": charge, "amount_cents": 107, "currency": "USD"}
        for charge in ("charge-1", "charge-2")
    ]
    observed = status.await_count
    assert (await auth_client.get(url, headers=viewer)).json() == responses[0].json()
    assert status.await_count == observed
    ordinary = ResourceEventData(
        event_type="session.resource.created",
        resource_type="file",
        resource_id="file-1",
        resource={"name": "notes.txt"},
    )
    store.append(
        session.id,
        [NewConversationItem(type="resource_event", response_id=session.id, data=ordinary)],
    )
    monkeypatch.delenv("ZOF_VERIFICATION_URL")
    history = (await auth_client.get(f"/v1/sessions/{session.id}/items", headers=viewer)).json()[
        "data"
    ]
    _, pending, terminal, file_event = history
    assert file_event["resource"] == {"name": "notes.txt"}
    snapshot = await auth_client.get(f"/v1/sessions/{session.id}", headers=viewer)
    assert snapshot.status_code == 200
    nested = {item["id"]: item["data"] for item in snapshot.json()["items"]}
    assert pending_event["type"] == event["type"] == "response.output_item.done"
    assert pending_event["item"] == pending and event["item"] == terminal
    for marker, done in [(pending, False), (terminal, True)]:
        assert nested[marker["id"]]["resource"] == {"terminal": done}
        assert marker == {
            "id": marker["id"],
            "response_id": marker["id"],
            "created_at": marker["created_at"],
            "type": "resource_event",
            "status": "completed",
            "event_type": ZOF_VERIFICATION_EVENT,
            "resource_type": "zof_check",
            "resource_id": posted.id,
            "resource": {"terminal": done},
        }
    assert terminal["id"] == receipt["result_item_id"] == terminal["response_id"]
    assert receipt["legacy_answer_item_id"] is None
    assert "evidence_validation" not in receipt
    saved = store.get_item(session.id, terminal["id"])
    assert saved is not None and isinstance(saved.data, ResourceEventData)
    assert saved.data.resource == {
        **{key: value for key, value in receipt.items() if value is not None},
        "evidence_validation": "sealed-payment-retry/2",
    }
    assert "/private/bundle" not in str(terminal)
    assert store.list_items(other.id).data == []


@pytest.mark.parametrize(
    "case", ["sealed", "unqualified", "unavailable", "changed-bundle", "changed-engine", "revoked"]
)
async def test_historical_receipt_uses_current_evidence_for_its_original_run(
    case: str, auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    items, bundle = evidence.records(1 if case == "unqualified" else 2)
    if case == "unqualified":
        items[-1]["output"]["requests"][0]["attempts"][-1]["result"] = 503
        bundle["manifest"][0]["sha256"] = evidence.hashed(evidence.encoded(items))
    bundle["bundle_sha256"] = evidence.hashed(evidence.encoded(bundle))

    def read(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        if case == "unavailable":
            assert request.url.path == evidence.PATH
            return httpx.Response(404)
        if case == "revoked" and request.url.path == evidence.PATH + "/artifacts/" + evidence.LOG:
            assert grants.revoke(reader, room.id)
        return {
            evidence.PATH: httpx.Response(
                200, json=evidence.run_view("passed" if case == "unqualified" else "failed")
            ),
            evidence.PATH + "/evidence-bundle": evidence.sealed(evidence.encoded(bundle)),
            evidence.PATH + "/artifacts/" + evidence.ART: evidence.sealed(evidence.encoded(items)),
            evidence.PATH + "/artifacts/" + evidence.LOG: evidence.sealed(
                evidence.encoded(evidence.recorded_log())
            ),
        }[request.url.path]

    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "test-only")
    monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", evidence.REPO)
    monkeypatch.setattr(ZofVerificationClient, "from_env", lambda repo: evidence.client(read))
    store = SqlAlchemyConversationStore(db_uri)
    room = store.create_conversation()
    grants = SqlAlchemyPermissionStore(db_uri)
    reader = "reader@example.test"
    grants.ensure_user(reader)
    grants.grant(reader, room.id, LEVEL_READ)
    message = MessageData(
        role="user",
        content=[
            {
                "type": "input_text",
                "text": f"https://github.com/{evidence.REPO}/commit/{evidence.SHA}",
            }
        ],
    )
    (posted,) = store.append(
        room.id, [NewConversationItem(type="message", response_id=room.id, data=message)]
    )
    key = routes_zof_check._item_key(
        "zof-check-v1",
        str(current_workspace_id()),
        room.id,
        posted.id,
        evidence.REPO,
        evidence.SHA,
    )
    result_id = routes_zof_check._item_key(key, "result")
    answer_id = routes_zof_check._item_key(key, "answer")
    old = routes_zof_check.PostedCheck(
        source_item_id=posted.id,
        repo=evidence.REPO,
        commit=evidence.SHA,
        run_id=evidence.RUN,
        status="passed",
        verification_run_id="vr_" + "C" * 26 if case == "changed-engine" else evidence.ENGINE,
        bundle_sha256="0" * 64 if case == "changed-bundle" else bundle["bundle_sha256"],
        order_id="historical-order",
        ledger_charges=1,
        ledger_entries=(LedgerEntry("historical-charge", 500, "USD"),),
    )
    store.append(
        room.id,
        [
            routes_zof_check._marker(result_id, old),
            NewConversationItem(
                stable_id=answer_id,
                response_id=result_id,
                type="message",
                data=MessageData(
                    role="assistant",
                    agent="helper",
                    content=[{"type": "output_text", "text": "Previous result"}],
                ),
            ),
        ],
    )
    before = store.list_items(room.id).data
    response = await auth_client.get(
        f"/v1/sessions/{room.id}/items/{posted.id}/zof-check",
        headers={"X-Forwarded-Email": reader},
    )
    assert store.list_items(room.id).data == before
    assert "historical-order" not in response.text and "historical-charge" not in response.text
    if case == "revoked":
        assert response.status_code == 404 and "charge-0" not in response.text
        return
    assert response.status_code == 200
    receipt = response.json()
    assert (
        receipt["source_item_id"],
        receipt["run_id"],
        receipt["result_item_id"],
        receipt["legacy_answer_item_id"],
    ) == (posted.id, evidence.RUN, result_id, answer_id)
    if case == "sealed":
        assert receipt["status"] == "failed" and receipt["duplicate_charges"] == 1
        assert [entry["charge_id"] for entry in receipt["ledger_entries"]] == [
            "charge-0",
            "charge-1",
        ]
    else:
        assert receipt["status"] == "inconclusive" and receipt["reason"]
        assert receipt["order_id"] is None and receipt["ledger_entries"] == []
        assert receipt["ledger_charges"] is None and receipt["duplicate_charges"] is None


@pytest.mark.parametrize(
    "case",
    [
        "generated",
        "human",
        "other-agent",
        "different-answer-id",
        "different-result-id",
        "quoted-header",
        "edited-footer",
        "extra-block",
    ],
)
async def test_history_projects_only_the_original_payment_reply(
    case: str, client: httpx.AsyncClient, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    with workspace_scope(17):
        agent_id = generate_agent_id()
        SqlAlchemyAgentStore(db_uri).create(
            agent_id, name="helper", bundle_location="test:///bundle"
        )
        parent = store.create_conversation(agent_id=agent_id)
        room = store.create_conversation(
            agent_id=agent_id, kind="sub_agent", parent_conversation_id=parent.id
        )
        (source,) = store.append(
            room.id,
            [
                NewConversationItem(
                    type="message",
                    response_id=room.id,
                    data=MessageData(role="user", content=[{"type": "input_text", "text": _LINK}]),
                )
            ],
        )
        key = routes_zof_check._item_key("zof-check-v1", "17", room.id, source.id, _REPO, _COMMIT)
        answer_id = routes_zof_check._item_key(key, "answer")
        result_id = routes_zof_check._item_key(key, "result")
        footer = f"[View verification receipt](#zof-receipt-{source.id})"
        text = (
            f"Zof · Failed — payment retry after a lost response\n\n`{_REPO}` at `{_COMMIT}`"
            f"\n\nRun `{_RUN}`\n\nOrder `order-1`\n\nLedger charges: 2. Duplicate charges: 1."
            "\n\nTotal charged: USD 2.14\n\n- Charge `charge-1` · USD 1.07"
            f"\n- Charge `charge-2` · USD 1.07\n\n{footer}"
        )
        if case == "quoted-header":
            text = "> " + text
        if case == "edited-footer":
            text += " (for discussion)"
        content = [{"type": "output_text", "text": text}]
        if case == "extra-block":
            content.append({"type": "output_text", "text": "My own notes."})
        reply = NewConversationItem(
            type="message",
            stable_id=None if case == "different-answer-id" else answer_id,
            response_id=room.id if case == "different-result-id" else result_id,
            data=MessageData(
                role="user" if case == "human" else "assistant",
                agent={"human": None, "other-agent": "helper"}.get(case, "Zof"),
                content=content,
            ),
        )
        (answer,) = store.append(room.id, [reply])
        expected = [{"type": "output_text", "text": footer}] if case == "generated" else content
        # A one-item page carries no companion marker from which to infer provenance.
        page = await client.get(
            f"/v1/sessions/{room.id}/items", params={"after": source.id, "limit": 1}
        )
        assert page.status_code == 200
        (visible,) = page.json()["data"]
        assert visible["id"] == answer.id and visible["content"] == expected
        snapshot = await client.get(f"/v1/sessions/{room.id}")
        assert snapshot.status_code == 200
        assert (
            next(
                item["data"]["content"]
                for item in snapshot.json()["items"]
                if item["id"] == answer.id
            )
            == expected
        )
        saved = store.get_item(room.id, answer.id)
        assert saved is not None and saved.to_api_dict()["content"] == expected
        assert isinstance(saved.data, MessageData) and saved.data.content == content
        children = await client.get(f"/v1/sessions/{parent.id}/child_sessions")
        assert children.status_code == 200
        preview = children.json()["data"][0]["last_message_preview"]
        if case == "generated":
            assert preview == footer
        else:
            assert preview.startswith(text.splitlines()[0])


@pytest.mark.parametrize("cached", [False, True], ids=["awaited", "cached"])
async def test_receipt_requires_read_access_at_disclosure(
    cached: bool, auth_client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "test-only")
    monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", _REPO)
    store = SqlAlchemyConversationStore(db_uri)
    grants = SqlAlchemyPermissionStore(db_uri)
    room = store.create_conversation()
    actor = "editor@example.test"
    grants.ensure_user(actor)
    grants.grant(actor, room.id, LEVEL_OWNER)
    (source,) = store.append(
        room.id,
        [
            NewConversationItem(
                type="message",
                response_id=room.id,
                data=MessageData(role="user", content=[{"type": "input_text", "text": _LINK}]),
            )
        ],
    )
    path = f"/v1/sessions/{room.id}/items/{source.id}/zof-check"
    headers = {"X-Forwarded-Email": actor}
    monkeypatch.setattr(ZofVerificationClient, "start", AsyncMock(return_value=_RUN))

    async def finish(
        self: ZofVerificationClient, repo: str, commit: str, run_id: str
    ) -> VerificationReceipt:
        if not cached:
            assert grants.revoke(actor, room.id)
        return VerificationReceipt(
            run_id,
            "passed",
            repo,
            commit,
            order_id="saved-order",
            ledger_entries=(LedgerEntry("saved-charge", 107, "USD"),),
        )

    monkeypatch.setattr(ZofVerificationClient, "status", finish)
    if cached:
        saved = await auth_client.post(path, headers=headers)
        assert saved.status_code == 200
        result_id = saved.json()["result_item_id"]
        get_item = SqlAlchemyConversationStore.get_item

        def read_then_revoke(
            self: SqlAlchemyConversationStore, conversation_id: str, item_id: str
        ) -> ConversationItem | None:
            item = get_item(self, conversation_id, item_id)
            if conversation_id == room.id and item_id == result_id:
                assert grants.revoke(actor, room.id)
            return item

        with monkeypatch.context() as patch:
            patch.setattr(SqlAlchemyConversationStore, "get_item", read_then_revoke)
            response = await auth_client.get(path, headers=headers)
    else:
        response = await auth_client.post(path, headers=headers)

    assert response.status_code == 404
    assert "saved-order" not in response.text and "saved-charge" not in response.text
    grants.grant(actor, room.id, LEVEL_READ)
    restored = await auth_client.get(path, headers=headers)
    assert restored.status_code == 200
    assert restored.json()["order_id"] == "saved-order"
    assert restored.json()["ledger_entries"] == [
        {"charge_id": "saved-charge", "amount_cents": 107, "currency": "USD"}
    ]


@pytest.mark.parametrize(
    ("current_repo", "expected_status"),
    [(None, 409), ("example/another", 409), (_REPO.upper(), 200)],
    ids=["disabled", "changed", "same-repository"],
)
async def test_pending_receipt_requires_current_repository_at_disclosure(
    current_repo: str | None,
    expected_status: int,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "test-only")
    monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", _REPO)
    store = SqlAlchemyConversationStore(db_uri)
    room = store.create_conversation()
    message = MessageData(role="user", content=[{"type": "input_text", "text": _LINK}])
    (source,) = store.append(
        room.id, [NewConversationItem(type="message", response_id=room.id, data=message)]
    )
    path = f"/v1/sessions/{room.id}/items/{source.id}/zof-check"
    monkeypatch.setattr(ZofVerificationClient, "start", AsyncMock(return_value=_RUN))
    status = AsyncMock(return_value=VerificationReceipt(_RUN, "running", _REPO, _COMMIT))
    monkeypatch.setattr(ZofVerificationClient, "status", status)
    assert (await client.post(path)).json()["status"] == "running"

    def finish(repo: str, commit: str, run_id: str) -> VerificationReceipt:
        if current_repo is None:
            monkeypatch.delenv("ZOF_DEV_ONLY_VERIFICATION_REPO")
        else:
            monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", current_repo)
        return VerificationReceipt(
            run_id,
            "passed",
            repo,
            commit,
            order_id="recorded-order",
            ledger_entries=(LedgerEntry("recorded-charge", 107, "USD"),),
        )

    status.side_effect = finish
    response = await client.get(path)
    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.json()["order_id"] == "recorded-order"
    else:
        assert "recorded-order" not in response.text and "recorded-charge" not in response.text
    monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", _REPO)
    restored = await client.get(path)
    assert restored.status_code == 200 and restored.json()["ledger_entries"] == [
        {"charge_id": "recorded-charge", "amount_cents": 107, "currency": "USD"}
    ]
    assert status.await_count == 2


async def test_posts_after_viewers_leave_in_original_workspace(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Workspace 17 is multi-tenant: the Control Plane says which repositories it may check.
    _control_plane(monkeypatch, lambda workspace, repo: _connected(workspace, repo, "c"))
    monkeypatch.setattr(routes_zof_check, "_POLL_INTERVAL_SECONDS", 0.02)
    monkeypatch.setattr(routes_zof_check, "_MAX_COLLECTORS", 1)
    start = AsyncMock(return_value=_RUN)
    monkeypatch.setattr(ZofVerificationClient, "start", start)
    disconnected = asyncio.Event()
    room_workspace = 17
    workspace_ids = []
    disconnected_attempts = 0

    async def status(
        self: ZofVerificationClient, repo: str, commit: str, run_id: str
    ) -> VerificationReceipt:
        nonlocal disconnected_attempts
        workspace_ids.append(current_workspace_id())
        if not disconnected.is_set():
            return VerificationReceipt(run_id, "running", repo, commit)
        disconnected_attempts += 1
        if disconnected_attempts == 1:
            raise ZofVerificationError("temporary outage")
        return VerificationReceipt(
            run_id,
            "passed",
            repo,
            commit,
            ledger_charges=1,
            duplicate_charges=0,
            order_id="order-1",
            ledger_entries=(LedgerEntry("charge-1", 4900, "USD"),),
        )

    monkeypatch.setattr(ZofVerificationClient, "status", status)
    store = SqlAlchemyConversationStore(db_uri)
    with workspace_scope(room_workspace):
        room = store.create_conversation()
        message = NewConversationItem(
            type="message",
            response_id=room.id,
            data=MessageData(role="user", content=[{"type": "input_text", "text": _LINK}]),
        )
        posted, another = store.append(room.id, [message, message])
        path = f"/v1/sessions/{room.id}/items/{posted.id}/zof-check"
        assert (await client.post(path)).json()["status"] == "running"
        assert (await client.post(path.replace(posted.id, another.id))).status_code == 503
    disconnected.set()

    def persisted_answer() -> bool:
        with workspace_scope(room_workspace):
            items = store.list_items(room.id).data
            terminal = [
                item.data.resource
                for item in items
                if isinstance(item.data, ResourceEventData)
                and item.data.resource
                and item.data.resource.get("status") == "passed"
            ]
            return len(terminal) == 1 and terminal[0]["ledger_entries"] == [
                {"charge_id": "charge-1", "amount_cents": 4900, "currency": "USD"}
            ]

    # Inspect persistence directly: nobody polls the API or reconnects to a stream.
    await poll_until_async(persisted_answer, timeout_s=4)
    assert disconnected_attempts == 2 and set(workspace_ids) == {room_workspace}
    assert not store.list_items(room.id).data
    start.assert_awaited_once()


def _connected(workspace: str, repo: str, company: str) -> httpx.Response:
    body = {
        "schema_version": 1,
        "workspace_id": workspace,
        "company_id": company,
        "repository": repo,
    }
    return httpx.Response(200, json=body)


def _control_plane(monkeypatch: pytest.MonkeyPatch, answer) -> list[tuple[str, str]]:
    """A Control Plane that answers `answer(workspace_id, owner/name)` for each repository."""
    asked: list[tuple[str, str]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer test-only"
        _, _, _, _, workspace, kind, owner, name = request.url.path.split("/")
        assert kind == "repositories"
        assert workspace == str(current_workspace_id())
        asked.append((workspace, f"{owner}/{name}"))
        return answer(workspace, f"{owner}/{name}")

    async def lookup() -> zof_repository_binding.ControlPlaneRepositories:
        return zof_repository_binding.ControlPlaneRepositories(
            "https://control-plane.example.test",
            "test-only",
            transport=httpx.MockTransport(handle),
        )

    zof_repository_binding.clear_cache()
    monkeypatch.setenv("ZOF_VERIFICATION_URL", "https://verification.example.test")
    monkeypatch.setenv("ZOF_VERIFICATION_TOKEN", "test-only")
    monkeypatch.setenv("ZOF_DEV_ONLY_VERIFICATION_REPO", "example/dev-only")
    monkeypatch.setenv("ZOF_CONTROL_PLANE_URL", "https://control-plane.example.test")
    monkeypatch.setattr(zof_repository_binding, "lookup_from_env", lookup)
    return asked


def _agent(db_uri: str) -> str:
    agent_id = generate_agent_id()
    SqlAlchemyAgentStore(db_uri).create(agent_id, name="helper", bundle_location="test:///bundle")
    return agent_id


def _post_link(store: SqlAlchemyConversationStore, room_id: str, repo: str) -> str:
    text = f"https://github.com/{repo}/commit/{_COMMIT}"
    (source,) = store.append(
        room_id,
        [
            NewConversationItem(
                type="message",
                response_id=room_id,
                data=MessageData(role="user", content=[{"type": "input_text", "text": text}]),
            )
        ],
    )
    return source.id


async def test_workspaces_of_two_companies_check_only_their_connected_repositories(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = _agent(db_uri)
    connected = {"17": ("company-a", "company-a/checkout"), "18": ("company-b", "b/store")}

    def answer(workspace: str, repo: str) -> httpx.Response:
        company, own = connected[workspace]
        if repo.lower() != own:
            return httpx.Response(404, json={"code": "repository_not_connected"})
        return _connected(workspace, own, company)

    asked = _control_plane(monkeypatch, answer)
    starter = AsyncMock(return_value=_RUN)
    monkeypatch.setattr(ZofVerificationClient, "start", starter)
    monkeypatch.setattr(
        ZofVerificationClient,
        "status",
        AsyncMock(return_value=VerificationReceipt(_RUN, "running", _REPO, _COMMIT)),
    )
    for workspace, (_, repo) in connected.items():
        with workspace_scope(int(workspace)):
            room = store.create_conversation(agent_id=agent_id)
            side_chat = store.fork_conversation(room.id, side_chat_parent_id=room.id)
            for session in (room, side_chat):
                snapshot = (await client.get(f"/v1/sessions/{session.id}")).json()
                assert snapshot["zof_verification_enabled"] is True
                assert "zof_verification_repository" not in snapshot
                assert snapshot.get("zof_verification_unavailable") is None
            other_repo = next(r for key, (_, r) in connected.items() if key != workspace)
            # A commit from the other company's repository is not this workspace's to check.
            refused = await client.post(
                f"/v1/sessions/{room.id}/items/{_post_link(store, room.id, other_repo)}/zof-check"
            )
            assert refused.status_code == 409
            assert f"{other_repo} isn't connected to Zof for this workspace." in refused.text
            # The same repository is checkable from any room, with no room setup.
            for session in (room, side_chat):
                started = await client.post(
                    f"/v1/sessions/{session.id}/items/"
                    f"{_post_link(store, session.id, repo.upper())}/zof-check"
                )
                assert started.status_code == 200 and started.json()["repo"] == repo
                assert starter.await_args is not None
                assert starter.await_args.args == (repo, _COMMIT)
    assert set(asked) == {
        ("17", "b/store"),
        ("17", "company-a/checkout"),
        ("18", "company-a/checkout"),
        ("18", "b/store"),
    }
    assert "example/dev-only" not in str(starter.await_args_list)


async def test_disconnected_repository_discloses_nothing_from_its_receipt(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    room = store.create_conversation(agent_id=_agent(db_uri))
    current = {"connected": True}

    def answer(workspace: str, repo: str) -> httpx.Response:
        if current["connected"]:
            return _connected(workspace, repo, "c")
        return httpx.Response(404, json={"code": "repository_not_connected"})

    _control_plane(monkeypatch, answer)
    monkeypatch.setattr(ZofVerificationClient, "start", AsyncMock(return_value=_RUN))
    status = AsyncMock(return_value=VerificationReceipt(_RUN, "running", _REPO, _COMMIT))
    monkeypatch.setattr(ZofVerificationClient, "status", status)
    path = f"/v1/sessions/{room.id}/items/{_post_link(store, room.id, _REPO)}/zof-check"
    assert (await client.post(path)).json()["status"] == "running"

    def disconnect(repo: str, commit: str, run_id: str) -> VerificationReceipt:
        current["connected"] = False  # disconnected inside the 30 s cache window
        return VerificationReceipt(run_id, "passed", repo, commit, order_id="old-order")

    status.side_effect = disconnect
    response = await client.get(path)
    assert response.status_code == 409 and "old-order" not in response.text
    assert f"{_REPO} isn't connected to Zof for this workspace." in response.text


_COULDNT_CHECK = (
    f"Zof couldn't check whether {_REPO} is connected right now, so Zof is waiting. "
    "Try again in a minute."
)


def _refused(status: int, code: str, headers: dict[str, str] | None = None):
    return lambda ws, repo: httpx.Response(
        status, json={"code": code, "detail": "x"}, headers=headers
    )


@pytest.mark.parametrize(
    ("answer", "expected_status", "message"),
    [
        (
            _refused(404, "workspace_not_bound"),
            409,
            "This workspace isn't connected to Zof yet. "
            "A workspace admin can connect it in the Zof Console.",
        ),
        (
            _refused(404, "repository_not_connected"),
            409,
            f"{_REPO} isn't connected to Zof for this workspace.",
        ),
        # Every other answer is "couldn't check": 503, never allowed and never not connected.
        (
            _refused(422, "invalid_request"),
            503,
            f"Zof couldn't check {_REPO}: it isn't a repository name Zof accepts.",
        ),
        (
            _refused(404, "invalid_request"),
            503,
            f"Zof couldn't check {_REPO}: it isn't a repository name Zof accepts.",
        ),
        (_refused(401, "unauthorized"), 503, _COULDNT_CHECK),
        (_refused(403, "forbidden"), 503, _COULDNT_CHECK),
        (
            _refused(429, "rate_limited", {"Retry-After": "5"}),
            503,
            f"Zof couldn't check whether {_REPO} is connected right now, so Zof is waiting. "
            "Try again in 5 seconds.",
        ),
        (_refused(503, "unavailable"), 503, _COULDNT_CHECK),
        (_refused(404, "room_not_bound"), 503, _COULDNT_CHECK),
        (lambda ws, repo: httpx.Response(500, text="oops"), 503, _COULDNT_CHECK),
        (lambda ws, repo: httpx.Response(200, json={"repository": repo}), 503, _COULDNT_CHECK),
        (lambda ws, repo: httpx.Response(200, content=b"<html>"), 503, _COULDNT_CHECK),
        (lambda ws, repo: _connected("another-workspace", repo, "c"), 503, _COULDNT_CHECK),
    ],
    ids=[
        "workspace-not-bound",
        "repository-not-connected",
        "invalid-request-422",
        "invalid-request-404",
        "unauthorized",
        "forbidden",
        "rate-limited",
        "control-plane-unavailable",
        "old-room-route",
        "unexpected-status",
        "malformed-answer",
        "not-json",
        "another-workspace",
    ],
)
async def test_commit_from_a_repository_not_known_to_be_connected_is_never_checked(
    answer,
    expected_status: int,
    message: str,
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _control_plane(monkeypatch, answer)
    starter = AsyncMock(return_value=_RUN)
    status = AsyncMock(return_value=VerificationReceipt(_RUN, "passed", _REPO, _COMMIT))
    monkeypatch.setattr(ZofVerificationClient, "start", starter)
    monkeypatch.setattr(ZofVerificationClient, "status", status)
    store = SqlAlchemyConversationStore(db_uri)
    room = store.create_conversation(agent_id=_agent(db_uri))
    snapshot = (await client.get(f"/v1/sessions/{room.id}")).json()
    assert "zof_verification_repository" not in snapshot
    path = f"/v1/sessions/{room.id}/items/{_post_link(store, room.id, _REPO)}/zof-check"
    for response in (await client.post(path), await client.get(path)):
        assert response.status_code == expected_status
        assert message in response.text and "passed" not in response.text
        if message.endswith("5 seconds."):
            assert response.headers["Retry-After"] == "5"
    starter.assert_not_called()
    status.assert_not_called()


async def test_policy_verdict_is_null_until_a_control_plane_decision_fills_it(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    room = store.create_conversation(agent_id=_agent(db_uri))

    def answer(workspace: str, repo: str) -> httpx.Response:
        return _connected(workspace, repo, "c")

    _control_plane(monkeypatch, answer)
    monkeypatch.setattr(ZofVerificationClient, "start", AsyncMock(return_value=_RUN))
    receipt = VerificationReceipt(_RUN, "failed", _REPO, _COMMIT, reason="no evidence")
    monkeypatch.setattr(ZofVerificationClient, "status", AsyncMock(return_value=receipt))
    path = f"/v1/sessions/{room.id}/items/{_post_link(store, room.id, _REPO)}/zof-check"

    # No decision source configured: the field is present and null.
    started = await client.post(path)
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "failed"
    assert started.json()["policy_verdict"] is None

    asked: list[zof_policy_verdict.CheckSubject] = []

    class Decisions:
        def __init__(self, status: int, body: object) -> None:
            self.status, self.body = status, body

        async def lookup(
            self, subject: zof_policy_verdict.CheckSubject
        ) -> zof_policy_verdict.VerdictAnswer:
            asked.append(subject)
            return zof_policy_verdict.parse_verdict(self.status, self.body, subject)

    decision = {
        "schema_version": 1,
        "run_id": _RUN,
        "commit": _COMMIT,
        "verdict": "hold",
        "decided_at": "2026-12-11T12:00:00Z",
        "decision_id": "dec_1",
    }
    monkeypatch.setattr(zof_policy_verdict, "lookup_from_env", lambda: Decisions(200, decision))
    filled = (await client.get(path)).json()
    # The verdict sits beside the verifier's own result, which is unchanged.
    assert filled["status"] == "failed" and filled["reason"] == "no evidence"
    assert filled["policy_verdict"] == {
        "verdict": "hold",
        "source": "control_plane",
        "decided_at": "2026-12-11T12:00:00Z",
        "decision_id": "dec_1",
    }
    (subject,) = asked
    assert (subject.room_id, subject.repo, subject.commit, subject.run_id, subject.status) == (
        room.id,
        _REPO,
        _COMMIT,
        _RUN,
        "failed",
    )
    assert subject.workspace_id == current_workspace_id()
    # The verdict is read per request, never saved with the check.
    saved = store.get_item(room.id, filled["result_item_id"])
    assert saved is not None and isinstance(saved.data, ResourceEventData)
    assert "policy_verdict" not in saved.data.resource

    # A decision on another run, a malformed answer or no decision: unknown, so null.
    for status, body in [
        (200, {**decision, "run_id": "arun_" + "B" * 26}),
        (200, {**decision, "verdict": "approve"}),
        (200, {**decision, "decided_at": "2026-12-11T12:00:00"}),
        (404, {"code": "no_decision"}),
        (503, {"code": "unavailable"}),
    ]:
        monkeypatch.setattr(
            zof_policy_verdict, "lookup_from_env", lambda s=status, b=body: Decisions(s, b)
        )
        response = await client.get(path)
        assert response.status_code == 200 and response.json()["policy_verdict"] is None, body

    class Broken:
        async def lookup(
            self, subject: zof_policy_verdict.CheckSubject
        ) -> zof_policy_verdict.VerdictAnswer:
            raise httpx.ConnectError("control plane down")

    monkeypatch.setattr(zof_policy_verdict, "lookup_from_env", Broken)
    response = await client.get(path)
    assert response.status_code == 200 and response.json()["status"] == "failed"
    assert response.json()["policy_verdict"] is None
