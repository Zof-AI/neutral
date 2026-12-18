"""A room whose agents have real git worktrees, served by the real runner git routes."""

import subprocess
from pathlib import Path

import httpx
from fastapi import FastAPI

from zof_neutral.runner.neutral_room_git import register_neutral_room_routes
from zof_neutral.server.feature_flags import Feature, FeatureFlags
from zof_neutral.server.neutral_room_folder import FOLDER_LABEL
from zof_neutral.server.neutral_rooms import (
    MAIN_LABEL,
    MEMBER_KEY_LABEL,
    MEMBER_ROOM_LABEL,
    RoomAgent,
    RoomService,
    encode_member,
    member_label,
)

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class CopiesRoom(RoomService):
    """Claude Code (the room's own, added by Leila) and Codex (added by Theo)."""

    def __init__(self, store, tmp_path, permissions=None):
        super().__init__(store, permissions, features=ROOM_ON)
        self.folder = tmp_path / "room"
        self.folder.mkdir()
        git(self.folder, "init", "-b", "main")
        git(self.folder, "config", "user.email", "dev@example.com")
        git(self.folder, "config", "user.name", "Dev")
        (self.folder / "pay.py").write_text("one\n")
        (self.folder / "old.py").write_text("old\n")
        git(self.folder, "add", ".")
        git(self.folder, "commit", "-m", "start")
        self.room = store.create_conversation(title="Checkout").id
        self.asleep: set[str] = set()
        self.workspaces = {self.room: self.folder}
        self.sessions = {}
        for key in ("claude", "codex"):
            copy = tmp_path / key
            git(self.folder, "worktree", "add", "-b", f"neutral/{key}", str(copy))
            session = store.create_conversation(title=key).id
            store.set_labels(session, {MEMBER_ROOM_LABEL: self.room, MEMBER_KEY_LABEL: key})
            self.workspaces[session] = copy
            self.sessions[key] = session
        codex = RoomAgent("codex", "codex-native", "theo", self.sessions["codex"], added_at=1)
        store.set_labels(
            self.room,
            {
                FOLDER_LABEL: str(self.folder),
                MAIN_LABEL: self.sessions["claude"],
                member_label("codex"): encode_member(codex),
            },
        )
        app = FastAPI()

        async def workspace_for(session):
            return str(self.workspaces[session])

        register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://runner"
        )

    def owner(self, room):
        return "leila"

    def room_agents(self, conv):
        # No agent registry in this store, so the room's own agent is named here.
        lane = conv.labels.get(MAIN_LABEL) or conv.id
        main = RoomAgent(
            "claude", "claude-native", "leila", lane, default=True, main_lane=lane != conv.id
        )
        return [main, *super().room_agents(conv)]

    async def _runner(self, session):
        return None if session in self.asleep else self.client

    def copy(self, key: str) -> Path:
        return self.workspaces[self.sessions[key]]

    def conversation(self):
        return self.store.get_conversation(self.room)
