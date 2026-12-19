"""Every agent's own session in a room starts in the room's mode, never a looser one."""

import asyncio
from types import SimpleNamespace

import pytest

from tests.server.test_neutral_rooms import (
    _FOLDER,
    ROOM_HOST,
    _folder_app,
    _folder_room,
    _FolderRoom,
    _host,
)
from zof_neutral.harness_plugins import (
    CLAUDE_NATIVE_CODING_AGENT,
    CODEX_NATIVE_CODING_AGENT,
    OPENCODE_NATIVE_CODING_AGENT,
)
from zof_neutral.native.permission_modes import OPENCODE_NATIVE_MODE_LABEL_KEY
from zof_neutral.server.neutral_room_mode import member_start
from zof_neutral.server.neutral_rooms import RoomAgent, encode_member, member_label
from zof_neutral.server.routes._sessions.common import (
    _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY as CLAUDE_MODE,
)
from zof_neutral.server.routes._sessions.common import (
    _CODEX_NATIVE_APPROVAL_MODE_LABEL_KEY as CODEX_MODE,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

CLAUDE_ASKS = ["--permission-mode", "default"]
# Codex's one mode that asks before every edit: Manual everywhere.
CODEX_ASKS = [
    "--sandbox",
    "read-only",
    "--ask-for-approval",
    "on-request",
    "-c",
    'approvals_reviewer="user"',
]
CODEX_EDITS = [
    "--sandbox",
    "workspace-write",
    "--ask-for-approval",
    "on-request",
    "-c",
    'approvals_reviewer="user"',
]


@pytest.fixture
def store(tmp_path):
    return SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}")


def _room(store, labels=None, args=None, agent=CLAUDE_NATIVE_CODING_AGENT):
    conv = store.create_conversation(title="Shop", terminal_launch_args=args)
    store.set_labels(conv.id, {**agent.presentation_labels, **(labels or {})})
    return store.get_conversation(conv.id)


@pytest.mark.parametrize(
    ("labels", "args", "target", "started"),
    [
        # Manual in the room is manual for every agent, each in its own words.
        ({}, CLAUDE_ASKS, "claude-native", (CLAUDE_ASKS, {CLAUDE_MODE: "default"})),
        ({}, CLAUDE_ASKS, "codex-native", (CODEX_ASKS, {CODEX_MODE: "read-only"})),
        (
            {},
            CLAUDE_ASKS,
            "opencode-native",
            ([], {OPENCODE_NATIVE_MODE_LABEL_KEY: "default"}),
        ),
        # A label never loosens the mode the room was set to.
        (
            {CLAUDE_MODE: "acceptEdits"},
            CLAUDE_ASKS,
            "claude-native",
            (CLAUDE_ASKS, {CLAUDE_MODE: "default"}),
        ),
        # A mode that skips asking is never passed on: the agent runs on another account.
        (
            {},
            ["--permission-mode", "bypassPermissions"],
            "claude-native",
            (CLAUDE_ASKS, {CLAUDE_MODE: "default"}),
        ),
        # Unknown: the strictest mode, never the agent's own config.
        ({}, None, "claude-native", (["--permission-mode", "plan"], {CLAUDE_MODE: "plan"})),
        (
            {},
            None,
            "codex-native",
            (
                CODEX_ASKS,
                {CODEX_MODE: "read-only"},
            ),
        ),
    ],
)
def test_member_starts_in_the_rooms_mode(store, labels, args, target, started):
    launch_args, mode_labels = member_start(_room(store, labels, args), target)
    assert (launch_args, mode_labels) == started


def test_a_codex_room_in_its_flag_free_default_never_leaves_codex_to_its_own_config(store):
    room = _room(store, {CODEX_MODE: "default"}, agent=CODEX_NATIVE_CODING_AGENT)
    assert member_start(room, "codex-native") == (CODEX_ASKS, {CODEX_MODE: "read-only"})


def test_the_rooms_own_agent_keeps_the_rooms_exact_mode_in_its_own_copy(store):
    room = _room(store, {}, ["--permission-mode", "bypassPermissions"])
    assert member_start(room, "claude-native", exact=True) == (
        ["--permission-mode", "bypassPermissions"],
        {CLAUDE_MODE: "bypassPermissions"},
    )


def test_an_opencode_room_that_asks_starts_claude_asking(store):
    room = _room(
        store, {OPENCODE_NATIVE_MODE_LABEL_KEY: "default"}, agent=OPENCODE_NATIVE_CODING_AGENT
    )
    assert member_start(room, "claude-native") == (CLAUDE_ASKS, {CLAUDE_MODE: "default"})


def _started(store, room_labels, harness="claude-native", args=None):
    conv = _folder_room(store)
    store.set_labels(conv.id, room_labels)
    if room_labels or args:
        store.update_conversation(conv.id, terminal_launch_args=args or CODEX_ASKS)
    conv = store.get_conversation(conv.id)
    service = _FolderRoom(store, [_FOLDER])
    made: list = []
    app = _folder_app(store, [_host(ROOM_HOST, "leila")], made)
    agent = RoomAgent("claude", harness, "leila", None, added_at=1)
    store.set_labels(conv.id, {member_label("claude"): encode_member(agent)})
    created = asyncio.run(service._create_member(SimpleNamespace(app=app), conv, agent))
    return made[0], store.get_conversation(created.session_id)


def test_an_added_agent_starts_in_the_rooms_manual_mode(store):
    # The folder room runs Codex; its composer shows Manual.
    body, session = _started(store, {CODEX_MODE: "read-only"})
    assert body.terminal_launch_args == CLAUDE_ASKS
    assert session.labels[CLAUDE_MODE] == "default"


def test_an_added_agent_never_starts_in_its_own_config_when_the_mode_is_unknown(store):
    # Flags that name no Codex mode: what the room runs in can't be told.
    body, session = _started(store, {}, args=["--yolo"])
    assert body.terminal_launch_args == ["--permission-mode", "plan"]
    assert session.labels[CLAUDE_MODE] == "plan"


def test_a_label_never_loosens_the_mode_the_room_was_set_to(store):
    # The room was set to ask; a label reported later says approve-for-me.
    room = _room(store, {CODEX_MODE: "approve-for-me"}, CODEX_ASKS, CODEX_NATIVE_CODING_AGENT)
    assert member_start(room, "codex-native", exact=True) == (
        CODEX_ASKS,
        {CODEX_MODE: "read-only"},
    )
    assert member_start(room, "claude-native") == (CLAUDE_ASKS, {CLAUDE_MODE: "default"})


def test_a_stricter_label_is_kept(store):
    room = _room(store, {CLAUDE_MODE: "plan"}, CLAUDE_ASKS)
    assert member_start(room, "claude-native")[0] == ["--permission-mode", "plan"]


@pytest.mark.parametrize("harness", ["cursor-native", "antigravity-native", "kiro-native"])
def test_an_agent_whose_mode_cant_be_set_is_refused(store, harness):
    from zof_neutral.errors import ZofNeutralError

    with pytest.raises(ZofNeutralError, match="can't join this room"):
        member_start(_room(store, {}, CLAUDE_ASKS), harness)


def test_a_member_follows_the_rooms_new_mode_at_its_next_turn(store):
    conv = _folder_room(store)
    store.update_conversation(conv.id, terminal_launch_args=CODEX_ASKS)
    conv = store.get_conversation(conv.id)
    member = store.create_conversation(
        title="Claude", terminal_launch_args=["--permission-mode", "acceptEdits"]
    )
    store.set_labels(member.id, {CLAUDE_MODE: "acceptEdits"})
    agent = RoomAgent("claude", "claude-native", "leila", member.id, added_at=1)
    service = _FolderRoom(store, [])
    stopped: list = []

    async def stop(app, stopping):
        stopped.append(stopping.key)
        return True

    async def no_runner(session):
        return None

    service._stop = stop
    service._runner = no_runner
    assert asyncio.run(service.follow_room_mode(None, conv.id, agent)) is None
    after = store.get_conversation(member.id)
    assert after.terminal_launch_args == CLAUDE_ASKS
    assert after.labels[CLAUDE_MODE] == "default"


def test_the_own_copy_of_a_room_whose_mode_cant_be_told_takes_the_rooms_own_flags(store):
    # Never None: that would let the agent's own spec choose its mode.
    room = _room(store, {}, ["--yolo"], CODEX_NATIVE_CODING_AGENT)
    assert member_start(room, "codex-native", exact=True) == (["--yolo"], {})


def test_a_codex_room_created_in_its_default_mode_lets_agents_work_asking_first(store):
    # The room's picker sends no flags for Codex's Default; agents still edit, after asking.
    room = _room(store, {}, [], CODEX_NATIVE_CODING_AGENT)
    assert member_start(room, "codex-native") == (CODEX_ASKS, {CODEX_MODE: "read-only"})
    assert member_start(room, "claude-native") == (CLAUDE_ASKS, {CLAUDE_MODE: "default"})
    assert member_start(room, "codex-native", exact=True) == ([], {CODEX_MODE: "default"})


def test_a_codex_room_set_to_bypass_never_passes_it_on(store):
    from zof_neutral.stores.conversation_store import CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY

    room = _room(
        store, {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}, [], CODEX_NATIVE_CODING_AGENT
    )
    assert member_start(room, "codex-native") == (CODEX_ASKS, {CODEX_MODE: "read-only"})


def test_an_opencode_label_never_looser_than_the_rooms_mode(store):
    # A stale "skip" label on a room that was set to ask.
    room = _room(store, {OPENCODE_NATIVE_MODE_LABEL_KEY: "skip"}, [], OPENCODE_NATIVE_CODING_AGENT)
    assert member_start(room, "opencode-native", exact=True) == (
        [],
        {OPENCODE_NATIVE_MODE_LABEL_KEY: "default"},
    )


def test_a_stricter_codex_label_on_a_default_room_is_kept(store):
    # Without sign-in a picker switch only sets the label.
    room = _room(store, {CODEX_MODE: "read-only"}, [], CODEX_NATIVE_CODING_AGENT)
    assert member_start(room, "codex-native")[1] == {CODEX_MODE: "read-only"}
    # Codex read-only asks before every edit, so Claude Code joins in Manual.
    assert member_start(room, "claude-native")[1] == {CLAUDE_MODE: "default"}


def test_a_codex_room_on_ask_for_approval_starts_claude_editing_but_asking_for_commands(store):
    room = _room(store, {}, CODEX_EDITS, CODEX_NATIVE_CODING_AGENT)
    assert member_start(room, "claude-native") == (
        ["--permission-mode", "acceptEdits"],
        {CLAUDE_MODE: "acceptEdits"},
    )


def test_adding_codex_to_a_manual_room_says_what_it_asks(store):
    from tests.server.test_neutral_rooms import _registered

    conv = _room(store, {}, CLAUDE_ASKS)
    service = _FolderRoom(store, [])
    members = service.members(
        conv, "leila", agent_store=_registered("claude-native", "codex-native")
    )
    notes = {choice["harness"]: choice.get("note") for choice in members["addable"]}
    assert notes["codex-native"] == (
        "Codex asks before every edit; read-only commands like listing files run without asking."
    )
    assert notes["claude-native"] is None


class _Store:
    def __init__(self, rows, fail=False):
        self.rows = rows
        self.fail = fail

    def get_conversation(self, session_id, *, label_keys=None):
        if self.fail:
            raise RuntimeError("database is gone")
        labels = self.rows.get(session_id)
        return None if labels is None else SimpleNamespace(id=session_id, labels=labels)


def _conv(labels=None, root="root", parent="parent"):
    return SimpleNamespace(
        id="child", labels=labels or {}, root_conversation_id=root, parent_conversation_id=parent
    )


@pytest.mark.parametrize(
    ("rows", "fail", "expected"),
    [
        ({"child": {}, "root": {}, "parent": {}}, False, False),
        # A room whose folder fell back to its workspace has members but no folder label.
        ({"child": {}, "root": {member_label("codex"): "{}"}, "parent": {}}, False, True),
        ({"child": {"neutral.room.main": "s"}, "root": {}, "parent": {}}, False, True),
        ({"child": {}, "root": {}, "parent": {"neutral.room": "r"}}, False, True),
        ({"child": {}, "root": {}, "parent": {"neutral.room.sub_agent": "r"}}, False, True),
        # A parent that can't be read, or a store that fails, counts as a room.
        ({"child": {}, "root": {}}, False, True),
        ({}, True, True),
    ],
)
def test_in_room_reads_every_room_label_of_the_session_its_parent_and_root(rows, fail, expected):
    from zof_neutral.server.neutral_room_mode import in_room

    assert in_room(_Store(rows, fail), _conv()) is expected


def test_in_room_rereads_a_session_loaded_without_its_labels():
    from zof_neutral.server.neutral_room_mode import in_room

    rows = {"child": {member_label("claude"): "{}"}, "root": {}, "parent": {}}
    assert in_room(_Store(rows), _conv(labels={})) is True


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ({"child": {"neutral.room": "r"}}, True),
        ({"child": {"neutral.room.sub_agent": "r"}}, True),
        ({"child": {}, "root": {"neutral.room": "r"}, "parent": {}}, True),
        # The room itself keeps its mode control.
        ({"child": {member_label("claude"): "{}"}, "root": {}, "parent": {}}, False),
        ({"child": {}, "root": {}, "parent": {}}, False),
        ({"child": {}}, True),
    ],
)
def test_follows_room_mode_is_a_room_agent_or_its_child(rows, expected):
    from zof_neutral.server.neutral_room_mode import follows_room_mode

    assert follows_room_mode(_Store(rows), _conv()) is expected


@pytest.mark.parametrize("reported", [None, "plan", "auto", "bypassPermissions"])
def test_a_member_reported_in_a_looser_mode_is_restarted_in_the_rooms(store, reported):
    from zof_neutral.stores.conversation_store import CLAUDE_NATIVE_REPORTED_MODE_LABEL_KEY

    conv = _folder_room(store)
    store.update_conversation(conv.id, terminal_launch_args=CLAUDE_ASKS)
    args, labels = member_start(store.get_conversation(conv.id), "claude-native")
    member = store.create_conversation(title="Claude", terminal_launch_args=args)
    # Shift+Tab in its terminal: the args and mode label still say the room's mode.
    if reported is not None:
        labels = {**labels, CLAUDE_NATIVE_REPORTED_MODE_LABEL_KEY: reported}
    store.set_labels(member.id, labels)
    agent = RoomAgent("claude", "claude-native", "leila", member.id, added_at=1)
    service = _FolderRoom(store, [])
    stopped: list = []
    runner = [object()]

    async def stop(app, stopping):
        stopped.append(stopping.key)
        runner.clear()
        return True

    async def runner_of(session):
        return runner[0] if runner else None

    service._stop = stop
    service._runner = runner_of
    service._agent_busy = lambda session: None
    assert asyncio.run(service.follow_room_mode(None, conv.id, agent)) is None
    looser = reported in ("auto", "bypassPermissions")
    assert stopped == (["claude"] if looser else [])
    after = store.get_conversation(member.id)
    assert (CLAUDE_NATIVE_REPORTED_MODE_LABEL_KEY in after.labels) is (
        reported is not None and not looser
    )
    assert after.terminal_launch_args == args
