"""Bringing a person's own Claude Code or Codex session into a room as a new room agent."""

import asyncio
from types import SimpleNamespace

import pytest

from tests.server.test_neutral_room_chat_switch import _service
from tests.server.test_neutral_room_handoff import _app
from tests.server.test_neutral_room_main_switch import ACCEPT_EDITS, _room
from tests.server.test_neutral_rooms import OTHER_HOST, ROOM_HOST, _host
from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server import neutral_room_bring
from zof_neutral.server.neutral_room_bring import (
    OTHER_REPO,
    LocalSession,
    bring_in_preview,
    start_bring_in,
)
from zof_neutral.server.neutral_room_folder import RetryLater
from zof_neutral.server.neutral_room_handoff import HandoffTarget
from zof_neutral.server.neutral_room_mode import member_start
from zof_neutral.server.neutral_rooms import SNAPSHOT_LABEL, Turn, member_label, room_members
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

COPY = "e" * 40
FOLDER = "/work/shop-mine"
ROOM_FOLDER = "/work/shop"
BRIEF = "Brought-in work\nCarry on with the retry change."
TREE = "f" * 40
CHECKED = {
    "same_repo": True,
    "branch": "retry-change",
    "files": [{"path": "api/retry.py", "added": 12, "removed": 3}],
    "withheld": [".env", "deploy/server.pem"],
    "tree": TREE,
}


def _say(role, text, **extra):
    kind = "input_text" if role == "user" else "output_text"
    data = {"role": role, "content": [{"type": kind, "text": text}], **extra}
    if role == "assistant":
        data.setdefault("agent", "claude-native-ui")
    return {"type": "message", "response_id": "r1", "data": data}


CLAUDE_ITEMS = (
    _say("user", "Add retries to the checkout call."),
    _say("assistant", "Added a retry loop with backoff."),
    {"type": "function_call", "response_id": "r1", "data": {"name": "Bash"}},
    _say("user", "Keep the old error text."),
    _say("assistant", "Kept it. Open: the retry count is still hard-coded."),
)


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'bring-in.db'}")


@pytest.fixture
def read(monkeypatch):
    """The person's local session, as their computer reports it; each read is counted."""
    found = {"session": LocalSession("claude", "s-1", ROOM_HOST, FOLDER, CLAUDE_ITEMS)}
    asked: list[tuple[str, str, str]] = []

    async def read_local_session(app, host_id, source, session_id):
        asked.append((host_id, source, session_id))
        return found["session"]

    monkeypatch.setattr(neutral_room_bring, "read_local_session", read_local_session)
    return SimpleNamespace(found=found, asked=asked)


def _bring_service(store, monkeypatch, answers=None):
    folder = {
        "room_folder": {"folder": ROOM_FOLDER},
        "import_folder": _imported,
        "drop_import": _dropped,
    }
    return _service(store, monkeypatch, {**folder, **(answers or {})})


def _copies(service):
    return [(step, payload) for _, step, payload in service.calls if step == "import_folder"]


def _imported(payload):
    if payload["ref"] is None:
        return CHECKED
    return {**CHECKED, "commit": COPY, "head": "a" * 40}


def _dropped(payload):
    return {"dropped": True}


def _conv(store, launch_args=ACCEPT_EDITS):
    conv, _, _, _ = _room(store, lane=False, launch_args=launch_args)
    store.set_background_work_running(conv.id, False)
    return store.get_conversation(conv.id)


def _preview(service, store, conv, viewer="theo", host=ROOM_HOST, app=None):
    app = app or _app(store, [])
    return asyncio.run(bring_in_preview(service, app, conv, viewer, host, "claude", "s-1"))


def _start(
    service, store, conv, *, viewer="theo", brief_only=False, target=None, created=None, tree=TREE
):
    made = [] if created is None else created
    app = _app(store, made)

    async def scenario():
        agent = await start_bring_in(
            service,
            SimpleNamespace(app=app),
            conv,
            viewer,
            (ROOM_HOST, "claude", "s-1"),
            target or HandoffTarget("claude-native"),
            BRIEF,
            tree=tree,
            brief_only=brief_only,
        )
        await asyncio.gather(*list(service._tasks))
        return agent

    return asyncio.run(scenario())


def test_bring_in_preview_builds_the_brief_from_claude_items(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    draft = _preview(service, store, conv)

    brief = draft["brief"]
    assert brief.startswith("Brought-in work\n")
    assert "> theo: Add retries to the checkout call." in brief
    assert "> theo: Keep the old error text." in brief
    assert "> Kept it. Open: the retry count is still hard-coded." in brief
    assert "- api/retry.py +12 -3" in brief
    assert draft["chars"] == len(brief) and draft["tokens"] == (len(brief) + 3) // 4
    assert (draft["workspace"], draft["same_repo"], draft["brief_only_reason"]) == (
        FOLDER,
        True,
        None,
    )


def test_bring_in_brief_from_codex_items_leaves_progress_notes_out(store, monkeypatch, read):
    read.found["session"] = LocalSession(
        "codex",
        "s-1",
        ROOM_HOST,
        FOLDER,
        (
            _say("user", "Fix the flaky test."),
            _say("assistant", "Looking at the test runner now.", phase="commentary"),
            _say("assistant", "Pinned the clock; the test is stable.", phase="final_answer"),
        ),
    )
    conv = _conv(store)

    brief = _preview(_bring_service(store, monkeypatch), store, conv)["brief"]

    assert "Pinned the clock" in brief
    assert "Looking at the test runner" not in brief


def test_bring_in_preview_stores_nothing(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    _preview(service, store, conv)

    assert room_members(store.get_conversation(conv.id).labels) == []
    assert store.list_items(conv.id).data == []
    assert _copies(service) == [
        (
            "import_folder",
            {
                "folder": FOLDER,
                "room_folder": ROOM_FOLDER,
                "ref": None,
                "branch": None,
                "tree": None,
            },
        )
    ]
    assert (service.posted, service.joined, service.runs) == ([], [], [])


def test_bring_in_brief_masks_secrets_from_the_transcript(store, monkeypatch, read):
    secret = "sk-proj-" + "A1b2C3d4" * 4
    read.found["session"] = LocalSession(
        "claude", "s-1", ROOM_HOST, FOLDER, (_say("user", f"Use the key {secret} for now."),)
    )
    conv = _conv(store)

    brief = _preview(_bring_service(store, monkeypatch), store, conv)["brief"]

    assert secret not in brief


def test_bring_in_only_from_callers_own_host(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)
    app = _app(store, [], hosts=[_host(ROOM_HOST, "theo"), _host(OTHER_HOST, "mina")])

    with pytest.raises(ZofNeutralError) as refused:
        _preview(service, store, conv, host=OTHER_HOST, app=app)

    assert refused.value.code == ErrorCode.NOT_FOUND
    assert (read.asked, service.calls) == ([], [])


def test_bring_in_other_repo_flagged(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch, {"import_folder": {"same_repo": False}})

    draft = _preview(service, store, conv)

    assert (draft["same_repo"], draft["brief_only_reason"]) == (False, OTHER_REPO)
    # Only the brief can come, so it lists no files and doesn't send the agent to a copy.
    assert "## Files changed" not in draft["brief"]
    assert "Read files in your copy" not in draft["brief"]


def test_a_brief_only_preview_matches_what_is_sent(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    draft = asyncio.run(
        bring_in_preview(
            service, _app(store, []), conv, "theo", ROOM_HOST, "claude", "s-1", brief_only=True
        )
    )

    brief = draft["brief"]
    assert "api/retry.py" not in brief and "## Files changed" not in brief
    assert "Read files in your copy" not in brief and "stayed on the person's computer" in brief
    assert (draft["same_repo"], draft["tree"], draft["files"]) == (False, None, [])
    # The folder isn't read for a brief alone.
    assert _copies(service) == []


def test_a_session_on_another_computer_comes_in_as_its_brief_only(store, monkeypatch, read):
    read.found["session"] = LocalSession("claude", "s-1", OTHER_HOST, FOLDER, CLAUDE_ITEMS)
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)
    app = _app(store, [], hosts=[_host(ROOM_HOST, "theo"), _host(OTHER_HOST, "theo")])

    draft = _preview(service, store, conv, host=OTHER_HOST, app=app)

    assert draft["same_repo"] is False and "another computer" in draft["brief_only_reason"]
    assert _copies(service) == []


def test_bring_in_starts_member_on_snapshot_branch(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)
    created: list = []

    agent = _start(service, store, conv, created=created)

    ((step, copy),) = _copies(service)
    assert (step, copy["folder"], copy["room_folder"]) == ("import_folder", FOLDER, ROOM_FOLDER)
    token = copy["ref"].removeprefix(f"refs/neutral/{conv.id}/import-")
    assert len(token) == 12
    branch = f"neutral/{conv.id}/claude-2-{token}"
    assert copy["branch"] == branch
    ((adder, body),) = created
    assert adder == "theo"
    assert (body.git.branch_name, body.git.existing_branch, body.git.existing_worktree) == (
        branch,
        True,
        False,
    )
    assert agent.key == "claude-2" and agent.added_by == "theo"
    assert store.get_labels(agent.session_id, (SNAPSHOT_LABEL,)) == {SNAPSHOT_LABEL: COPY}
    assert service.runs == [("theo", [Turn("agent", "claude-2", BRIEF)], ["claude-2"])]
    assert service.posted == [
        "theo brought in work from their own Claude Code session as Claude Code 2."
    ]


def test_bring_in_leaves_source_folder_untouched(store, monkeypatch, read):
    """The server only asks the room's runner to copy; the copy's own tests cover the folder."""
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    _start(service, store, conv)

    assert [step for step, _ in _copies(service)] == ["import_folder"]
    assert read.asked == [(ROOM_HOST, "claude", "s-1")]


@pytest.mark.parametrize(
    "launch_args",
    [ACCEPT_EDITS, ["--permission-mode", "bypassPermissions"], ["--permission-mode", "plan"]],
)
def test_brought_in_agent_never_runs_looser_than_the_room(store, monkeypatch, read, launch_args):
    conv = _conv(store, launch_args)
    created: list = []

    _start(_bring_service(store, monkeypatch), store, conv, created=created)

    ((_, body),) = created
    assert body.terminal_launch_args == member_start(conv, "claude-native")[0]


def test_bring_in_other_repo_needs_brief_only(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch, {"import_folder": {"same_repo": False}})
    created: list = []

    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, created=created)

    assert refused.value.code == ErrorCode.CONFLICT and refused.value.message == OTHER_REPO
    assert (service.joined, created, service.posted) == ([], [], [])
    assert room_members(store.get_conversation(conv.id).labels) == []


def test_brief_only_starts_the_agent_on_its_own_new_branch(store, monkeypatch, read):
    read.found["session"] = LocalSession("claude", "s-1", ROOM_HOST, None, CLAUDE_ITEMS)
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)
    created: list = []

    agent = _start(service, store, conv, brief_only=True, created=created)

    assert _copies(service) == []
    ((_, body),) = created
    assert body.git.existing_branch is False
    assert store.get_labels(agent.session_id, (SNAPSHOT_LABEL,)) == {}
    assert service.posted == [
        "theo brought in the brief of their own Claude Code session as Claude Code 2; "
        "its files stayed on their computer."
    ]


def test_a_session_without_a_folder_needs_brief_only(store, monkeypatch, read):
    read.found["session"] = LocalSession("claude", "s-1", ROOM_HOST, None, CLAUDE_ITEMS)
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    with pytest.raises(ZofNeutralError, match="Send the brief alone instead"):
        _start(service, store, conv)

    assert (_copies(service), service.joined) == ([], [])


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            {"error": "The agent's computer couldn't do this.", "missing_step": True},
            "Update Neutral",
        ),
        ({"error": "Zof couldn't read that folder's work.", "refused": True}, "nothing came in"),
    ],
    ids=["older-runner", "refused"],
)
def test_a_failed_copy_adds_no_agent(store, monkeypatch, read, answer, said):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch, {"import_folder": answer})

    with pytest.raises(ZofNeutralError, match=said):
        _start(service, store, conv)

    assert service.joined == [] and service.posted == []


def test_a_sleeping_room_computer_is_woken_and_the_person_retries(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch, {"import_folder": None})

    async def waking(app, room):
        return True

    monkeypatch.setattr(service, "_runner_call", _no_answer(service, service._runner_call))
    monkeypatch.setattr(service, "_start_wake", waking)

    with pytest.raises(RetryLater):
        _start(service, store, conv)
    assert service.joined == []


def _no_answer(service, answered):
    async def call(session, step, payload):
        if step != "import_folder":
            return await answered(session, step, payload)
        service.calls.append((session, step, payload))
        return None

    return call


def test_a_failed_start_takes_the_new_agent_back(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    async def broken(*args, **kwargs):
        raise ZofNeutralError("Agents can't be started here.", code=ErrorCode.CONFLICT)

    monkeypatch.setattr(service, "_create_member", broken)

    with pytest.raises(ZofNeutralError):
        _start(service, store, conv)

    assert service.removed == [("theo", "claude-2")]
    assert member_label("claude-2") not in store.get_conversation(conv.id).labels
    assert service.runs == []
    ((_, copy),) = _copies(service)
    drops = [payload for _, step, payload in service.calls if step == "drop_import"]
    assert drops == [
        {
            "room_folder": ROOM_FOLDER,
            "ref": copy["ref"],
            "branch": copy["branch"],
            "commit": COPY,
        }
    ]


def test_a_failed_join_takes_back_the_copy(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    async def refused(*args, **kwargs):
        raise ZofNeutralError("Pick another name.", code=ErrorCode.INVALID_INPUT)

    monkeypatch.setattr(service, "add", refused)

    with pytest.raises(ZofNeutralError):
        _start(service, store, conv)

    assert [step for _, step, _ in service.calls if step == "drop_import"] == ["drop_import"]


def test_the_preview_lists_files_that_stay_because_they_look_like_secrets(
    store, monkeypatch, read
):
    conv = _conv(store)

    draft = _preview(_bring_service(store, monkeypatch), store, conv)

    assert draft["withheld"] == [".env", "deploy/server.pem"]
    assert draft["tree"] == TREE
    assert draft["files"] == [{"path": "api/retry.py", "added": 12, "removed": 3}]


def test_start_copies_exactly_the_reviewed_tree(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    _start(service, store, conv)

    ((_, copy),) = _copies(service)
    assert copy["tree"] == TREE


def test_a_folder_that_changed_since_the_preview_is_refused(store, monkeypatch, read):
    conv = _conv(store)
    changed = {**CHECKED, "tree": "1" * 40, "changed": True}
    service = _bring_service(store, monkeypatch, {"import_folder": changed})

    with pytest.raises(ZofNeutralError, match="changed since you reviewed it") as refused:
        _start(service, store, conv)

    # Its own code, so a client fetches and shows the new listing instead of only refusing.
    assert refused.value.code == ErrorCode.FOLDER_CHANGED
    assert (service.joined, service.posted) == ([], [])


def test_start_without_a_reviewed_tree_is_refused(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    with pytest.raises(ZofNeutralError, match="Review") as refused:
        _start(service, store, conv, tree=None)

    assert refused.value.code == ErrorCode.INVALID_INPUT
    assert _copies(service) == []


@pytest.mark.parametrize(
    ("secret", "leak"),
    [
        ("AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
        (
            "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA7\n-----END RSA PRIVATE KEY-----",
            "MIIEowIBAAKCAQEA7",
        ),
        (
            "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n"
            "-----END OPENSSH PRIVATE KEY-----",
            "b3BlbnNzaC1rZXk",
        ),
        ("Zx9Qw2Er7Ty4Ui1Op8As5Df3Gh6Jk0LzXc", "Zx9Qw2Er7Ty4Ui1Op8As5Df3Gh6Jk0LzXc"),
    ],
    ids=["aws", "pem", "openssh", "high-entropy"],
)
def test_the_brief_masks_keys_and_tokens(store, monkeypatch, read, secret, leak):
    read.found["session"] = LocalSession(
        "claude", "s-1", ROOM_HOST, FOLDER, (_say("user", f"Use this:\n{secret}\nthanks"),)
    )
    conv = _conv(store)

    brief = _preview(_bring_service(store, monkeypatch), store, conv)["brief"]

    assert leak not in brief
    assert "thanks" in brief


def test_the_brief_keeps_commit_ids_and_plain_words(store, monkeypatch, read):
    text = (
        "Rebased onto 9f8a7b6c5d4e3f2a1b0c9d8e7f6a5b4c3d2e1f0a in checkout_retry_handler, "
        "see web/src/components/RoomHandoffDialog2/index.tsx."
    )
    read.found["session"] = LocalSession("claude", "s-1", ROOM_HOST, FOLDER, (_say("user", text),))
    conv = _conv(store)

    brief = _preview(_bring_service(store, monkeypatch), store, conv)["brief"]

    assert text in brief


def test_an_unknown_agent_kind_is_refused_before_anything_is_copied(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    with pytest.raises(ZofNeutralError) as refused:
        _start(service, store, conv, target=HandoffTarget("nobody-native"))

    assert refused.value.code == ErrorCode.INVALID_INPUT
    assert (service.calls, read.asked) == ([], [])


def test_brought_in_work_runs_on_the_rooms_computer(store, monkeypatch, read):
    conv = _conv(store)
    service = _bring_service(store, monkeypatch)

    with pytest.raises(ZofNeutralError, match="room's computer"):
        _start(service, store, conv, target=HandoffTarget("claude-native", host_id=OTHER_HOST))
    assert _copies(service) == []
