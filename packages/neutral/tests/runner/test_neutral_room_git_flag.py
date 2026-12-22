"""The room collaboration steps answer only while ``room_collaboration`` is on."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import (
    COLLABORATION_OFF,
    COLLABORATION_STEPS,
    ROOMS_ON_HEADER,
    register_neutral_room_routes,
)
from zof_neutral.server.feature_flags import FEATURES_ENV_VAR, Feature, FeatureFlags

GATED = [
    "land",
    "checkpoint",
    "push_branch",
    "fetch_branch",
    "branch_from",
    "rebase_onto",
    "restore",
    "ask_tree",
    "drop_tree",
    "trial_merge_local",
    "combine_local",
    "file_at",
    "rooms_ready",
    "room_work",
    "undo_work",
    "carry_edits",
    "import_folder",
    "drop_import",
    "take_work",
]
# combine and push_combined serve the server's Land, which checks the switch itself.
UNGATED = [
    "snapshot",
    "diff",
    "paths",
    "publish",
    "trial_merge",
    "combine",
    "push_combined",
    "room_folder",
]


def _client(features: FeatureFlags | None, asked: list[str]) -> TestClient:
    app = FastAPI()

    async def workspace_for(session_id: str) -> str | None:
        asked.append(session_id)
        return None

    register_neutral_room_routes(app, workspace_for, features=features)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def no_git(monkeypatch):
    ran: list[object] = []

    def refuse(*args, **kwargs):
        ran.append(args)
        raise AssertionError("git ran while room collaboration was off")

    monkeypatch.setattr(neutral_room_git, "_run_git", refuse)
    monkeypatch.setattr(neutral_room_git.subprocess, "run", refuse)
    return ran


def test_the_gated_steps_are_exactly_the_collaboration_steps():
    assert set(GATED) == COLLABORATION_STEPS


def test_every_room_step_is_listed_as_gated_or_not():
    app = FastAPI()
    register_neutral_room_routes(app, lambda _: None, features=FeatureFlags())
    prefix = "/v1/sessions/{session_id}/neutral/"
    steps = {r.path.removeprefix(prefix) for r in app.routes if r.path.startswith(prefix)}

    assert steps == set(GATED) | set(UNGATED)
    assert not set(GATED) & set(UNGATED)


@pytest.mark.parametrize("features", [None, FeatureFlags()])
@pytest.mark.parametrize("step", GATED)
def test_off_refuses_each_collaboration_step_before_any_git(monkeypatch, no_git, features, step):
    monkeypatch.setenv(FEATURES_ENV_VAR, "-room_collaboration")
    asked: list[str] = []

    answer = _client(features, asked).post(f"/v1/sessions/s1/neutral/{step}", json={})

    assert answer.status_code == 409
    assert answer.json() == {"error": "room_git", "detail": COLLABORATION_OFF}
    assert asked == [] and no_git == []


@pytest.mark.parametrize("step", UNGATED)
def test_off_leaves_the_older_steps_alone(step):
    asked: list[str] = []

    answer = _client(FeatureFlags(), asked).post(
        f"/v1/sessions/s1/neutral/{step}",
        json={
            "keys": ["a"],
            "commits": [],
            "slug": "a",
            "ref": "refs/neutral/room/a",
            "commit": "a" * 40,
            "branch": "main",
        },
    )

    # Each still runs far enough to ask for the agent's workspace, which isn't known here.
    assert answer.status_code == 409
    assert answer.json()["detail"] != COLLABORATION_OFF
    assert asked == ["s1"]


@pytest.mark.parametrize("step", [step for step in GATED if step != "rooms_ready"])
def test_on_reaches_each_collaboration_step(step):
    asked: list[str] = []
    features = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))

    answer = _client(features, asked).post(
        f"/v1/sessions/s1/neutral/{step}",
        json={
            "commit": "0" * 40,
            "commits": {},
            "branch": "neutral/room/a",
            "onto": "main",
            "ref": "refs/neutral/room/a",
            "folder": "/nowhere",
            "expected_head": "0" * 40,
            "path": "/nowhere",
            "paths": ["a.txt"],
            "keys": ["a"],
            "room": "room",
        },
    )

    # The step ran far enough to ask for the agent's workspace, which isn't known here.
    assert answer.status_code == 409
    assert answer.json()["detail"] != COLLABORATION_OFF
    assert asked == ["s1"]


def test_the_runner_reads_the_flag_from_its_environment(monkeypatch):
    monkeypatch.setenv(FEATURES_ENV_VAR, "room_collaboration")
    asked: list[str] = []

    answer = _client(None, asked).post("/v1/sessions/s1/neutral/checkpoint", json={})

    assert answer.json()["detail"] != COLLABORATION_OFF


@pytest.mark.parametrize("step", GATED)
def test_the_servers_word_turns_each_step_on_without_a_setting_here(monkeypatch, step):
    monkeypatch.setenv(FEATURES_ENV_VAR, "-room_collaboration")

    answer = _client(None, []).post(
        f"/v1/sessions/s1/neutral/{step}", json={}, headers={ROOMS_ON_HEADER: "on"}
    )

    assert COLLABORATION_OFF not in answer.text


def test_the_computer_says_it_is_ready_only_while_the_server_has_rooms_on(monkeypatch):
    monkeypatch.setenv(FEATURES_ENV_VAR, "-room_collaboration")
    client, url = _client(None, []), "/v1/sessions/s1/neutral/rooms_ready"

    assert client.post(url, json={}, headers={ROOMS_ON_HEADER: "on"}).json() == {"ready": True}
    assert client.post(url, json={}).status_code == 409
    assert client.post(url, json={}, headers={ROOMS_ON_HEADER: "off"}).status_code == 409
